"""日次保守。各タスクは独立に実行し、最後に集約する。"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any

from stockradar.core.outcome import SUCCESS, Outcome, PipelineError
from stockradar.ops import checks as ops
from stockradar.ops import dist
from stockradar.ops.schedule import load_schedule
from stockradar.pipeline import checks, preflight
from stockradar.pipeline.context import Deps
from stockradar.store import audit, gc


def tasks(deps: Deps, day: date, *, dry_run: bool, cleanup_dry_run: bool,
          env: Mapping[str, str] | None = None, github: Any = None, http: Any = None,
          mirrors: Mapping[str, Any] | None = None) -> list[ops.Task]:
    """dry_run は全体を読取だけにする。cleanup_dry_run は削除だけを試行にする。"""
    now, store = deps.now(), deps.store
    sched = load_schedule()
    prune = dry_run or cleanup_dry_run
    hooks = {wf: preflight.readonly_hook(deps, wf, env) for wf in sched.maintenance.get("readonly_checks", [])}
    base = ops.default_tasks(store, now, dry_run=dry_run, github=github, env=env, http=http,
                             readonly_hooks=hooks, mirrors=mirrors, schedule=sched)
    base = [ops.Task(t.name, lambda: dist.cleanup_mirrors(deps.today, prune, mirrors=mirrors, env=env), t.cadence)
            if t.name == "mirror_cleanup" else t for t in base]
    skip = ops.Task("history_quality", lambda: Outcome.of(["check_skipped"], skipped="dry_run"))
    return [
        *base,
        ops.Task("gaps", lambda: checks.check_gaps(deps, day)),
        skip if dry_run else ops.Task("history_quality", lambda: checks.record_projection_quality(deps)),
        # 容量の判定が短縮の要否を決め、削除がそれに従う
        ops.Task("audit", lambda: audit.run_audit(store, now, dry_run=dry_run), "weekly"),
        ops.Task("capacity", lambda: audit.check_capacity(store, now, dry_run=dry_run)),
        ops.Task("gc", lambda: gc.run_gc(store, now, dry_run=prune)),
    ]


def run_maintenance(deps: Deps, day: date, mode: str, *, slot_id: str | None = None,
                    cleanup: str | None = None, force: bool = False, only: list[str] | None = None,
                    **kw: Any) -> Outcome:
    dry = mode == "replay"
    prune = load_schedule().cleanup_dry_run(slot_id, cleanup or None)
    todo = tasks(deps, day, dry_run=dry, cleanup_dry_run=prune, **kw)
    if only:
        unknown = set(only) - {t.name for t in todo}
        if unknown:
            raise PipelineError("invalid_request", f"unknown tasks: {sorted(unknown)}")
        todo = [t for t in todo if t.name in only]
    out = ops.run_tasks(todo, day, force=force or bool(only))
    reasons = list(out.reasons)
    if out.status == SUCCESS:
        # 周期外のタスクがある日も、正常なら縮退通知を解除する
        reasons = [r for r in reasons if r not in ("check_skipped", "already_complete")]
    if dry:
        reasons.append("replay_only")
    return Outcome.of(reasons, **out.detail, dry_run=dry, cleanup_dry_run=dry or prune)
