"""予備起動。DB 上で未完了かつ期限内の最も古い枠を 1 件起動する。

python -m stockradar.ops.fallback [--dry-run]
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from stockradar.core.outcome import Outcome
from stockradar.ops.common import emit, log, now_utc, open_default_store, outcome_from_error, setup_cli
from stockradar.ops.github import GhRun, GitHub, github_from_env
from stockradar.ops.notify import Notifier, notify_check
from stockradar.ops.schedule import Schedule, Slot, load_schedule
from stockradar.ops.slots import OPEN, SlotState, list_slots, sync_slots


@dataclass
class Selection:
    slot: Slot | None
    reason: str
    skipped: dict[str, str] = field(default_factory=dict)


def select_slot(sched: Schedule, states: list[SlotState], now: datetime,
                runs_for: Callable[[str], list[GhRun]]) -> Selection:
    """起動する枠を選ぶ。実行中の枠があれば順序を守るため何もしない。"""
    fb = sched.fallback
    min_delay = timedelta(minutes=int(fb["min_delay_minutes"]))
    retry_delay = timedelta(minutes=int(sched.retry["delay_minutes"]))
    by_id = {s.slot_id: s for s in states}
    candidates = [s for s in sched.open_slots(now) if s.slot_id in by_id and by_id[s.slot_id].status in OPEN]
    skipped: dict[str, str] = {}

    for s in candidates:
        if by_id[s.slot_id].held(now):
            return Selection(None, f"in_progress:{s.slot_id}", skipped)

    for s in candidates:
        st = by_id[s.slot_id]
        if now - s.scheduled_at < min_delay:
            skipped[s.slot_id] = "too_early"
            continue
        if st.attempt_no >= int(fb["max_attempts"]):
            skipped[s.slot_id] = "attempts_exhausted"
            continue
        runs = [r for r in runs_for(s.workflow) if r.branch == sched.ref and r.event == "workflow_dispatch"]
        mine = [r for r in runs if r.slot_id == s.slot_id]
        if any(r.active for r in runs):
            # 同じ workflow が動いている（確保前を含む）。
            return Selection(None, f"in_progress:{s.workflow}", skipped)
        if len([r for r in mine if r.conclusion != "cancelled"]) >= int(fb["max_attempts"]):
            # 確保前に失敗し続ける枠。
            skipped[s.slot_id] = "attempts_exhausted"
            continue
        last = max([r.updated_at for r in mine] + ([st.finished_at] if st.finished_at else []), default=None)
        wait_until = last + retry_delay if last else None
        if s.ex_rights and last and st.attempt_no >= 1:
            wait_until = max(last + timedelta(minutes=int(sched.retry["ex_rights"]["delay_minutes"])),
                             sched.morning_retry_at(s) if st.attempt_no >= 2 else last)
        if wait_until and now < wait_until:
            return Selection(None, f"waiting_retry:{s.slot_id}", skipped)
        return Selection(s, "selected", skipped)
    return Selection(None, "nothing_due", skipped)


def run_fallback(store: Any, github: GitHub, now: datetime | None = None, *, dry_run: bool = False,
                 schedule: Schedule | None = None) -> Outcome:
    sched, t = schedule or load_schedule(), now_utc(now)
    if not dry_run:
        sync_slots(store, t, schedule=sched)
    open_ = sched.open_slots(t)
    if not open_:
        return Outcome.of(dispatched=None, reason="nothing_due")
    since = min(s.scheduled_at for s in open_)
    states = list_slots(store, since=since)
    if dry_run:
        known = {s.slot_id for s in states}
        states += [SlotState(s.slot_id, s.job, s.workflow, s.target_date, s.scheduled_at, s.deadline_at, "due", 0,
                             None, None, None, None, None, (), None) for s in open_ if s.slot_id not in known]
    cache: dict[str, list[GhRun]] = {}

    def runs_for(wf: str) -> list[GhRun]:
        if wf not in cache:
            cache[wf] = github.list_runs(wf, since)
        return cache[wf]

    sel = select_slot(sched, states, t, runs_for)
    if sel.slot is None:
        log.info("fallback: %s", sel.reason)
        return Outcome.of(dispatched=None, reason=sel.reason, skipped=sel.skipped)
    inputs = sched.dispatch_inputs(sel.slot, t)
    run_id = None if dry_run else github.dispatch(sel.slot.workflow, inputs)
    log.info("fallback: %s %s", "would dispatch" if dry_run else "dispatched", sel.slot.slot_id)
    return Outcome.of(dispatched=sel.slot.slot_id, workflow=sel.slot.workflow, inputs=inputs, run_id=run_id,
                      dry_run=dry_run, reason=sel.reason, skipped=sel.skipped)


def main(argv: list[str] | None = None, *, store: Any = None, github: GitHub | None = None,
         notifier: Notifier | None = None, now: datetime | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m stockradar.ops.fallback")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    setup_cli()
    try:
        gh = github or github_from_env()
        out = run_fallback(store if store is not None else open_default_store(), gh, now, dry_run=args.dry_run)
    except Exception as exc:
        out = outcome_from_error(exc)
    if not args.dry_run:
        notify_check("fallback", out, notifier=notifier)
    return emit(out)


if __name__ == "__main__":
    sys.exit(main())
