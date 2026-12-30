"""Healthchecks Management API による同期と差分確認。

python -m stockradar.ops.healthchecks sync [--apply] | drift
"""
from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from stockradar.core.outcome import Outcome, PipelineError
from stockradar.ops.common import emit, env_get, env_of, log, outcome_from_error, setup_cli
from stockradar.ops.http import Http, HttpError, RequestsHttp, with_retry
from stockradar.ops.schedule import Schedule, healthchecks_config, load_schedule

API_KEY_ENV = "HEALTHCHECKS_API_KEY"
_FIELDS = ("name", "slug", "tags", "desc", "grace", "schedule", "tz", "timeout")


@dataclass(frozen=True)
class Change:
    action: str  # create | update | drift | unmanaged
    slug: str
    fields: dict[str, Any] = field(default_factory=dict)  # field -> [actual, expected]
    payload: dict[str, Any] = field(default_factory=dict, repr=False)
    uuid: str | None = field(default=None, repr=False)

    def public(self) -> dict[str, Any]:
        return {"action": self.action, "slug": self.slug, "fields": self.fields}


def _norm(k: str, v: Any) -> Any:
    if k == "tags":
        return " ".join(sorted(str(v or "").split()))
    if k == "schedule":
        return " ".join(str(v or "").split())
    return v


def _same_url(url: str, a: dict[str, Any]) -> bool:
    return str(a.get("ping_url") or "").rstrip("/") == url


def _same(key: str, value: Any, a: dict[str, Any]) -> bool:
    return a.get(key) == value


def diff_checks(desired: list[dict[str, Any]], actual: list[dict[str, Any]],
                env: Mapping[str, str] | None = None, tag: str = "stockradar") -> list[Change]:
    """期待設定と実設定の差分（純関数）。既存 check は ping URL、slug、name の順に照合する。"""
    env = env or {}
    remaining = list(actual)
    changes: list[Change] = []

    def take(pred: Callable[[dict[str, Any]], bool]) -> dict[str, Any] | None:
        for a in remaining:
            if pred(a):
                remaining.remove(a)
                return a
        return None

    matched: dict[str, dict[str, Any] | None] = {}
    for d in desired:
        url = env_get(env, d["url_env"]).rstrip("/") if d.get("url_env") else ""
        if url:
            matched[d["slug"]] = take(partial(_same_url, url))
    for key in ("slug", "name"):
        for d in desired:
            if not matched.get(d["slug"]):
                matched[d["slug"]] = take(partial(_same, key, d[key]))

    for d in desired:
        want = {k: d[k] for k in _FIELDS if k in d}
        cur = matched.get(d["slug"])
        if cur is None:
            changes.append(Change("create", d["slug"], {k: [None, v] for k, v in want.items()},
                                  {**want, "channels": "*", "unique": ["slug"]}))
            continue
        diff = {k: [cur.get(k), v] for k, v in want.items() if _norm(k, cur.get(k)) != _norm(k, v)}
        if diff:
            payload = {k: v[1] for k, v in diff.items()}
            if "schedule" in want and ("schedule" in payload or "tz" in payload):
                payload.update(schedule=want["schedule"], tz=want["tz"])
            changes.append(Change("update", d["slug"], diff, payload, cur.get("uuid")))
        # 自動では直さない差分。
        manual: dict[str, Any] = {}
        if cur.get("status") == "paused":
            manual["status"] = ["paused", "active"]
        if "channels" in cur and not cur["channels"]:
            manual["channels"] = ["", "assigned"]
        if cur.get("filter_http_body"):
            manual["filter_http_body"] = [True, False]
        url = env_get(env, d["url_env"]).rstrip("/") if d.get("url_env") else ""
        if url and cur.get("ping_url") and str(cur["ping_url"]).rstrip("/") != url:
            manual["ping_url"] = ["mismatch", d["url_env"]]
        if manual:
            changes.append(Change("drift", d["slug"], manual))
    for a in remaining:
        if tag in str(a.get("tags") or "").split():
            changes.append(Change("unmanaged", str(a.get("slug") or a.get("name"))))
    return changes


class HealthchecksApi:
    def __init__(self, api_key: str, base: str, *, http: Http | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.base, self.http, self.sleep = base.rstrip("/"), http or RequestsHttp(), sleep
        self._headers = {"X-Api-Key": api_key}

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        r = with_retry(self.http, method, self.base + path, what="healthchecks api", sleep=self.sleep,
                       headers=self._headers, json=body)
        if not r.ok:
            raise HttpError("healthchecks api", r.status)
        return r.json()

    def list_checks(self) -> list[dict[str, Any]]:
        return list(self._call("GET", "/checks/")["checks"])

    def apply(self, change: Change) -> None:
        if change.action == "create":
            self._call("POST", "/checks/", change.payload)
        elif change.action == "update":
            if not change.uuid:
                raise PipelineError("preflight_failed", "a read-write HEALTHCHECKS_API_KEY is required to apply")
            self._call("POST", f"/checks/{change.uuid}", change.payload)


def _api(env: Mapping[str, str], sched: Schedule, http: Http | None) -> HealthchecksApi | None:
    key = env_get(env, API_KEY_ENV)
    return HealthchecksApi(key, sched.monitoring["api_base"], http=http) if key else None


def _diff(api: HealthchecksApi, sched: Schedule, env: Mapping[str, str]) -> list[Change]:
    return diff_checks(healthchecks_config(sched)["checks"], api.list_checks(), env, sched.monitoring["tag"])


def check_drift(api: HealthchecksApi | None = None, *, env: Mapping[str, str] | None = None,
                http: Http | None = None, schedule: Schedule | None = None) -> Outcome:
    """実設定との差分を config_drift で報告する。API キーが無ければ check_skipped。"""
    e, sched = env_of(env), schedule or load_schedule()
    api = api or _api(e, sched, http)
    if api is None:
        log.warning("%s is not set; healthchecks drift check skipped", API_KEY_ENV)
        return Outcome.of(["check_skipped"], skipped=f"{API_KEY_ENV} not set")
    changes = _diff(api, sched, e)
    return Outcome.of(["config_drift"] if changes else [], healthchecks_drift=[c.public() for c in changes])


def sync(api: HealthchecksApi | None = None, *, apply: bool = False, env: Mapping[str, str] | None = None,
         http: Http | None = None, schedule: Schedule | None = None) -> Outcome:
    """予定表の設定を反映する。既定は dry-run。予定表にない check は削除しない。"""
    e, sched = env_of(env), schedule or load_schedule()
    api = api or _api(e, sched, http)
    if api is None:
        raise PipelineError("preflight_failed", f"{API_KEY_ENV} is not set")
    changes = _diff(api, sched, e)
    todo = [c for c in changes if c.action in ("create", "update")]
    if not apply:
        return Outcome.of(["config_drift"] if changes else [], dry_run=True,
                          healthchecks_drift=[c.public() for c in changes])
    if any(c.action == "update" and not c.uuid for c in todo):
        raise PipelineError("preflight_failed", "a read-write HEALTHCHECKS_API_KEY is required to apply")
    for c in todo:
        api.apply(c)
    rest = _diff(api, sched, e)
    return Outcome.of(["config_drift"] if rest else [], dry_run=False, applied=[c.public() for c in todo],
                      healthchecks_drift=[c.public() for c in rest])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m stockradar.ops.healthchecks")
    sub = ap.add_subparsers(dest="command", required=True)
    s = sub.add_parser("sync")
    s.add_argument("--apply", action="store_true", help="実際に反映する（既定は dry-run）")
    sub.add_parser("drift")
    args = ap.parse_args(argv)
    setup_cli()
    try:
        out = sync(apply=args.apply) if args.command == "sync" else check_drift()
    except Exception as exc:
        out = outcome_from_error(exc)
    return emit(out)


if __name__ == "__main__":
    sys.exit(main())
