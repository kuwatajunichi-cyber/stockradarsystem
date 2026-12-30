"""正本確定後のミラー配布、再送、削除。

python -m stockradar.ops.dist resend | cleanup [--apply] [--today YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import importlib
import sys
from collections.abc import Callable, Iterable, Mapping
from datetime import date
from typing import Any

from stockradar.core import calendar as cal, interrupt
from stockradar.core.codec import gunz
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.ops.common import (as_date, emit, env_of, log, open_default_store, outcome_from_error, safe_error,
                                   setup_cli)
from stockradar.ops.mirror import (TARGETS, CleanupResult, Mirror, clean_mirror, content_type, cutoff_month,
                                   enabled_targets, load_distribution, logical_dir, roots, validate_name)
from stockradar.store.api import Store, StoredObject

Loader = Callable[[Store, StoredObject], dict[str, bytes]]


def open_mirror(target: str, cfg: Mapping[str, Any], env: Mapping[str, str]) -> Mirror:
    if target == "r2":
        from stockradar.ops.r2mirror import R2Mirror
        return R2Mirror.open(cfg, env)
    if target == "dropbox":
        from stockradar.ops.dropbox import DropboxMirror
        return DropboxMirror.from_env(env, cfg)
    if target == "drive":
        from stockradar.ops.drive import DriveMirror
        return DriveMirror.from_env(env, cfg)
    raise PipelineError("invalid_request", f"unknown target: {target}")


class _Mirrors:
    """配布先を必要になったときに 1 回だけ開く。開けなかった失敗も覚えておく。"""

    def __init__(self, cfg: Mapping[str, Any], mirrors: Mapping[str, Mirror] | None,
                 env: Mapping[str, str] | None):
        self.cfg, self.given, self.env = cfg, mirrors, env_of(env)
        self.opened: dict[str, Mirror | Exception] = {}

    def get(self, target: str) -> Mirror:
        if target not in self.opened:
            try:
                self.opened[target] = self.given[target] if self.given is not None else open_mirror(
                    target, self.cfg, self.env)
            except Exception as exc:
                self.opened[target] = exc
        m = self.opened[target]
        if isinstance(m, Exception):
            raise m
        return m


def object_day(obj: StoredObject) -> date:
    try:
        return as_date(obj.slot + "-01" if obj.kind == "monthly" else obj.slot)
    except ValueError:
        raise PipelineError("invalid_request", f"invalid slot {obj.slot!r} for {obj.kind}") from None


def _kind(cfg: Mapping[str, Any], kind: str) -> Mapping[str, Any]:
    if kind not in cfg["kinds"]:
        raise PipelineError("invalid_request", f"{kind} is not distributable")
    return cfg["kinds"][kind]


def default_filename(kind: str, day: date, *, meta: Mapping[str, Any] | None = None,
                     cfg: Mapping[str, Any] | None = None) -> str:
    """published_csv / published_xlsx の配布ファイル名。"""
    spec = _kind(cfg or load_distribution(), kind)
    if "filename" not in spec:
        raise PipelineError("invalid_request", f"{kind} has no single filename")
    name = (meta or {}).get("filename") or spec["filename"].format(date=day.isoformat(), yyyymmdd=f"{day:%Y%m%d}")
    return validate_name(str(name))


def files_for(store: Store, obj: StoredObject, *, cfg: Mapping[str, Any] | None = None) -> dict[str, bytes]:
    """正本から配布ファイルを組み立てる。"""
    cfg = cfg or load_distribution()
    spec = _kind(cfg, obj.kind)
    if "files" in spec:
        files = importlib.import_module("stockradar.selection.api").monthly_files(store, obj)
        return {n: files[n] for n in spec["files"] if n in files}
    data = store.read(obj)
    return {default_filename(obj.kind, object_day(obj), meta=obj.meta, cfg=cfg):
            gunz(data) if obj.kind == "published_csv" else data}


def _plan(obj: StoredObject, files: Mapping[str, bytes], day: date,
          cfg: Mapping[str, Any]) -> list[tuple[str, str, bytes]]:
    spec = _kind(cfg, obj.kind)
    if obj.status != "committed":
        raise PipelineError("invalid_request", f"object {obj.id} is {obj.status}; commit before distributing")
    if not files:
        raise PipelineError("invalid_request", "no files to distribute")
    if "files" in spec and (set(files) - set(spec["files"]) or spec["files"][0] not in files):
        raise PipelineError("invalid_request", f"{obj.kind} accepts only {sorted(spec['files'])}")
    if "filename" in spec and len(files) != 1:
        raise PipelineError("invalid_request", f"{obj.kind} takes exactly one file")
    if day != object_day(obj):
        raise PipelineError("invalid_request", f"day {day} does not match slot {obj.slot}")
    plan = []
    for name in sorted(files):
        data = files[name]
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise PipelineError("invalid_request", f"empty or non-bytes content: {name}")
        plan.append((logical_dir(name, day, cfg), name, bytes(data)))
    return plan


def _select(targets: Iterable[str] | str | None, cfg: Mapping[str, Any]) -> list[str]:
    if targets is None:
        return enabled_targets(cfg)
    names = [t.strip() for t in (targets.split(",") if isinstance(targets, str) else targets) if t.strip()]
    unknown = set(names) - set(TARGETS)
    if unknown:
        raise PipelineError("invalid_request", f"unknown targets: {sorted(unknown)}")
    return list(dict.fromkeys(names))


def judge_mirrors(results: Mapping[str, bool]) -> list[str]:
    """配布先ごとの成否から理由コードを決める。"""
    failed = [f"mirror_{t}_failed" for t, ok in results.items() if not ok]
    if failed and len(failed) == len(results):
        return ["mirrors_all_failed", *failed]
    return failed


def _deliver(store: Store, obj: StoredObject, target: str, plan: list[tuple[str, str, bytes]],
             mirrors: _Mirrors) -> tuple[bool, str]:
    with interrupt.commit():  # 送信と記録の間では中断しない
        return _send(store, obj, target, plan, mirrors)


def _send(store: Store, obj: StoredObject, target: str, plan: list[tuple[str, str, bytes]],
          mirrors: _Mirrors) -> tuple[bool, str]:
    try:
        m = mirrors.get(target)
        for directory, name, data in plan:
            m.put(directory, name, data, content_type(name))
        ok, detail = True, ",".join(d + n for d, n, _ in plan)
    except Exception as exc:
        ok, detail = False, safe_error(exc)
        log.warning("mirror %s failed for %s %s: %s", target, obj.kind, obj.slot, detail)
    store.record_mirror(obj.id, target, ok, detail)
    return ok, detail


def distribute(store: Store, obj: StoredObject, files: dict[str, bytes], day: date, *,
               targets: Iterable[str] | str | None = None, mirrors: Mapping[str, Mirror] | None = None,
               force: bool = False, env: Mapping[str, str] | None = None,
               config: Mapping[str, Any] | None = None) -> Outcome:
    """確定済みの正本をミラーへ配る。

    この正本について成功済みの配布先は飛ばす（force=True で再送）。置換後の正本は別 ID なので全配布先で上書きする。
    判定は有効な全配布先（targets 指定時はその集合と成功済みの配布先）で行う。
    入力不正は PipelineError("invalid_request")。
    """
    cfg = config or load_distribution()
    plan = _plan(obj, files, as_date(day), cfg)
    chosen = _select(targets, cfg)
    if not chosen:
        return Outcome.of(["check_skipped"], mirrors={}, skipped="no enabled targets")
    prior = store.mirrors(obj.id)
    pool = _Mirrors(cfg, mirrors, env)
    results: dict[str, bool] = {}
    report: dict[str, Any] = {}
    for t in chosen:
        if prior.get(t) and not force:
            results[t], report[t] = True, {"ok": True, "skipped": True}
            continue
        ok, detail = _deliver(store, obj, t, plan, pool)
        results[t], report[t] = ok, {"ok": ok, "detail": detail}
    if targets is not None:
        results.update({t: True for t, ok in prior.items() if ok and t not in results})
    return Outcome.of(judge_mirrors(results), mirrors=report)


def resend_failed(store: Store, *, mirrors: Mapping[str, Mirror] | None = None, loader: Loader | None = None,
                  today: date | None = None, env: Mapping[str, str] | None = None,
                  config: Mapping[str, Any] | None = None) -> Outcome:
    """失敗したミラーを正本から再送する。残った失敗は配布先ごとの degraded。"""
    cfg = config or load_distribution()
    enabled = set(enabled_targets(cfg))
    cutoff = cutoff_month(today or cal.today_jst(), int(cfg["retention"]["months"]))
    limit = int((cfg.get("resend") or {}).get("max_objects", 50))
    load = loader or (lambda s, o: files_for(s, o, cfg=cfg))
    pool = _Mirrors(cfg, mirrors, env)

    grouped: dict[str, list[str]] = {}
    rows: list[dict[str, Any]] = store.failed_mirrors()
    for row in rows:
        grouped.setdefault(str(row["object_id"]), []).append(str(row["target"]))

    codes: list[str] = []
    resent: list[str] = []
    failed: list[dict[str, str]] = []
    skipped: list[str] = []
    handled = 0
    for oid, ts in grouped.items():
        obj = store.get_by_id(oid)
        label = f"{obj.kind}:{obj.slot}"
        active = [t for t in ts if t in enabled]
        skipped += [f"{label}:{t}" for t in ts if t not in enabled]
        if not active:
            continue
        day = object_day(obj)
        if f"{day:%Y-%m}" < cutoff:
            skipped += [f"{label}:{t}" for t in active]
            continue
        if handled >= limit:
            codes += [f"mirror_{t}_failed" for t in active]
            failed += [{"object": label, "target": t, "error": "deferred"} for t in active]
            continue
        handled += 1
        try:
            plan = _plan(obj, load(store, obj), day, cfg)
        except Exception as exc:
            err = safe_error(exc)
            log.error("cannot load %s for resend: %s", label, err)
            for t in active:
                store.record_mirror(oid, t, False, err)
                codes.append(f"mirror_{t}_failed")
                failed.append({"object": label, "target": t, "error": err})
            continue
        for t in active:
            ok, detail = _deliver(store, obj, t, plan, pool)
            if ok:
                resent.append(f"{label}:{t}")
            else:
                codes.append(f"mirror_{t}_failed")
                failed.append({"object": label, "target": t, "error": detail})
    return Outcome.of(codes, resent=resent, resend_failed=failed, resend_skipped=skipped)


def cleanup_mirrors(today: date, dry_run: bool, *, targets: Iterable[str] | str | None = None,
                    mirrors: Mapping[str, Mirror] | None = None, env: Mapping[str, str] | None = None,
                    config: Mapping[str, Any] | None = None) -> Outcome:
    """保持期間を過ぎた月フォルダを削除する。1 件でも失敗すれば failed。"""
    if not isinstance(dry_run, bool):
        raise PipelineError("invalid_request", "dry_run must be a bool")
    cfg = config or load_distribution()
    cutoff = cutoff_month(as_date(today), int(cfg["retention"]["months"]))
    limit = int(cfg["retention"]["max_months_per_run"])
    pool = _Mirrors(cfg, mirrors, env)
    per: dict[str, CleanupResult] = {}
    for t in _select(targets, cfg):
        try:
            per[t] = clean_mirror(pool.get(t), roots(cfg), cutoff, dry_run=dry_run, max_months=limit)
        except Exception as exc:
            per[t] = CleanupResult(failed={"*": safe_error(exc)})
        for item, err in per[t].failed.items():
            log.error("mirror cleanup %s %s: %s", t, item, err)
    total = {k: sum(len(getattr(r, k)) for r in per.values()) for k in ("targeted", "deleted", "failed")}
    codes = []
    if total["failed"]:
        codes.append("gc_limit_exceeded" if any("limit" in r.failed for r in per.values())
                     else "maintenance_task_failed")
    return Outcome.of(codes, cutoff=cutoff, dry_run=dry_run, **total,
                      targets={t: r.to_dict() for t, r in per.items()})


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m stockradar.ops.dist")
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("resend")
    c = sub.add_parser("cleanup")
    c.add_argument("--apply", action="store_true", help="実際に削除する（既定は dry-run）")
    c.add_argument("--today")
    c.add_argument("--targets")
    args = ap.parse_args(argv)
    setup_cli()
    try:
        if args.command == "resend":
            out = resend_failed(open_default_store())
        else:
            out = cleanup_mirrors(as_date(args.today) if args.today else cal.today_jst(), not args.apply,
                                  targets=args.targets)
    except ValueError as exc:
        out = Outcome.of(["invalid_request"], error=str(exc))
    except Exception as exc:
        out = outcome_from_error(exc)
    return emit(out)


if __name__ == "__main__":
    sys.exit(main())
