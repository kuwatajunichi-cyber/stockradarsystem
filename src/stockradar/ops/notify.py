"""Healthchecks への開始・終了通知。通知の失敗で本処理を止めない。"""
from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from stockradar.core.outcome import DEGRADED, FAILED, SUCCESS, Outcome, PipelineError
from stockradar.ops.common import env_get, env_of, log, now_utc
from stockradar.ops.http import Http, RequestsHttp, TransportError, with_retry
from stockradar.ops.schedule import Schedule, healthchecks_config, load_schedule

PING_KEY_ENV = "HEALTHCHECKS_PING_KEY"
# 縮退状態を解除しない成功理由。
_KEEP_DEGRADED = {"market_closed", "already_complete", "check_skipped"}
_RID_NS = uuid.UUID("6f0c1d52-8a4e-4c1b-9d3a-2b7e5f9a0c11")


@dataclass(frozen=True)
class Ping:
    check: str  # healthchecks_config の key
    signal: str  # start | success | fail


@dataclass
class NotifyResult:
    sent: list[Ping] = field(default_factory=list)
    missing: list[Ping] = field(default_factory=list)
    errors: list[Ping] = field(default_factory=list)
    skipped: str | None = None

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        fmt = lambda ps: [f"{p.check}:{p.signal}" for p in ps]  # noqa: E731
        return {"ok": self.ok, "sent": fmt(self.sent), "missing": fmt(self.missing),
                "errors": fmt(self.errors), "skipped": self.skipped}


def _route(sched: Schedule, job: str, slot_id: str | None, now: datetime, failing: bool) -> str:
    """X26: 本体 check へ送るのは最新の枠だけ。"""
    if not slot_id:
        # 枠を決める前の失敗も知らせる。枠のない成功は本体に送らない。
        return job if failing else "recovery"
    try:
        slot = sched.parse_slot(slot_id)
    except PipelineError:
        return job if failing else "recovery"
    if slot.job != job:
        return job if failing else "recovery"
    return job if sched.is_latest(slot, now) else "recovery"


def plan_start(sched: Schedule, job: str, slot_id: str | None, mode: str | None, now: datetime) -> list[Ping]:
    if mode == "replay" or job not in sched.jobs:
        return []
    return [Ping(_route(sched, job, slot_id, now, False), "start")]


def plan_finish(sched: Schedule, job: str, slot_id: str | None, outcome: Outcome, mode: str | None,
                now: datetime) -> list[Ping]:
    if mode == "replay" or job not in sched.jobs:
        return []
    if "slot_not_claimed" in outcome.reasons or "replay_only" in outcome.reasons:
        return []
    target = _route(sched, job, slot_id, now, outcome.status == FAILED)
    if outcome.status == FAILED:
        return [Ping(target, "fail")]
    pings = [Ping(target, "success")]
    if outcome.status == DEGRADED:
        pings.append(Ping(f"{job}-degraded", "fail"))
    elif outcome.status == SUCCESS and target == job and not _KEEP_DEGRADED & set(outcome.reasons):
        # 古い枠の復旧では、現在の縮退を解除しない。
        pings.append(Ping(f"{job}-degraded", "success"))
    return pings


def rid_for(github_run_id: int | str | None) -> str | None:
    return str(uuid.uuid5(_RID_NS, str(github_run_id))) if github_run_id else None


class Notifier:
    def __init__(self, *, env: Mapping[str, str] | None = None, http: Http | None = None,
                 schedule: Schedule | None = None, sleep: Callable[[float], None] = time.sleep):
        self.env = env_of(env)
        self._http = http
        self.sched = schedule or load_schedule()
        self.sleep = sleep
        self.checks = {c["key"]: c for c in healthchecks_config(self.sched)["checks"]}

    def _url(self, key: str) -> str | None:
        c = self.checks.get(key)
        if c is None:
            return None
        if c.get("url_env") and env_get(self.env, c["url_env"]):
            return env_get(self.env, c["url_env"]).rstrip("/")
        ping_key = env_get(self.env, PING_KEY_ENV)
        return f"{self.sched.monitoring['ping_base']}/{ping_key}/{c['slug']}" if ping_key else None

    def send(self, pings: list[Ping], body: str = "", rid: str | None = None) -> NotifyResult:
        res = NotifyResult()
        for p in pings:
            url = self._url(p.check)
            if url is None:
                required = bool(self.checks.get(p.check, {}).get("url_env"))
                log.warning("healthcheck %s is not configured; %s ping skipped", p.check, p.signal)
                (res.errors if required else res.missing).append(p)
                continue
            if p.signal != "success":
                url = f"{url}/{p.signal}"
            if self._http is None:
                self._http = RequestsHttp()
            try:
                r = with_retry(self._http, "POST", url, what=f"healthcheck {p.check}", retries=2, backoff=0.5,
                               cap=5, sleep=self.sleep, data=body.encode("utf-8")[:10000],
                               params={"rid": rid} if rid else None, timeout=10)
            except TransportError as exc:
                log.error("healthcheck %s %s failed: %s", p.check, p.signal, exc)
                res.errors.append(p)
                continue
            text = r.text.lower()
            if r.status == 404 and not self.checks[p.check].get("url_env"):
                log.warning("healthcheck %s does not exist; %s ping skipped", p.check, p.signal)
                res.missing.append(p)
            elif r.ok and "not found" not in text and "rate limited" not in text:
                res.sent.append(p)
            else:
                log.error("healthcheck %s %s failed: HTTP %d", p.check, p.signal, r.status)
                res.errors.append(p)
        return res


def _deliver(build: Callable[[Notifier], list[Ping]], notifier: Notifier | None, body: str,
             run_id: int | str | None) -> NotifyResult:
    try:
        n = notifier or Notifier()
        pings = build(n)
        if not pings:
            return NotifyResult(skipped="no_ping")
        return n.send(pings, body, rid_for(run_id or env_get(n.env, "GITHUB_RUN_ID")))
    except Exception as exc:  # 通知の不具合で終了処理を止めない。
        log.error("notification failed: %s", type(exc).__name__)
        return NotifyResult(errors=[Ping("unknown", "fail")])


def notify_start(job: str, slot_id: str | None, *, mode: str | None = "normal", now: datetime | None = None,
                 run_id: int | str | None = None, notifier: Notifier | None = None) -> NotifyResult:
    """開始通知。確保に成功した実行だけが呼ぶ。"""
    t = now_utc(now)
    return _deliver(lambda n: plan_start(n.sched, job, slot_id, mode, t), notifier, f"{slot_id} {mode}", run_id)


def notify_finish(job: str, slot_id: str | None, outcome: Outcome | None, *, mode: str | None,
                  now: datetime | None, run_id: int | str | None = None,
                  notifier: Notifier | None = None) -> NotifyResult:
    """終了通知。実行の終了処理（runner.finish）だけが呼ぶ。outcome が無ければ failed として送る。"""
    t = now_utc(now)
    out = outcome if isinstance(outcome, Outcome) else Outcome.of(["unexpected_skip"])
    body = f"{slot_id or job} mode={mode} status={out.status} reasons={','.join(out.reasons)}"
    return _deliver(lambda n: plan_finish(n.sched, job, slot_id, out, mode, t), notifier, body, run_id)


def notify_check(check: str, outcome: Outcome, *, notifier: Notifier | None = None) -> NotifyResult:
    """枠を持たない check（fallback など）へ結果を送る。"""
    body = f"status={outcome.status} reasons={','.join(outcome.reasons)}"
    return _deliver(lambda n: [Ping(check, "fail" if outcome.failed else "success")], notifier, body, None)
