"""1 回の実行の開始（枠の確保・記録・事前検査）と終了（記録・通知）。"""
from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from stockradar.core import interrupt
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.ops import notify, slots
from stockradar.ops.schedule import load_schedule
from stockradar.pipeline.context import error_outcome, jsonable

log = logging.getLogger("stockradar.pipeline")


@dataclass(frozen=True)
class RunEnv:
    workflow: str
    github_run_id: int
    attempt: int = 1
    ref: str = "refs/heads/main"

    @property
    def key(self) -> str:
        return f"{self.workflow.removesuffix('.yml')}-{self.github_run_id}-{self.attempt}"

    @classmethod
    def from_env(cls, workflow: str, env: Mapping[str, str] | None = None) -> "RunEnv":
        e = os.environ if env is None else env
        try:
            rid, att = int(e.get("GITHUB_RUN_ID", "")), int(e.get("GITHUB_RUN_ATTEMPT", "1"))
        except ValueError:
            raise PipelineError("invalid_request", "GITHUB_RUN_ID is required") from None
        return cls(workflow, rid, att, e.get("GITHUB_REF", ""))


@dataclass
class RunState:
    job: str
    day: str
    mode: str
    slot_id: str | None = None
    run_id: str | None = None
    claimed: bool = False
    proceed: bool = False
    price_attempt: str | None = None
    outcome: dict[str, Any] | None = None  # 開始時点で決まった結果
    silent: bool = False  # 重複実行。記録も通知もしない
    adhoc: bool = False  # 枠に属さない手動実行。記録だけ残し、通知しない

    @property
    def date(self) -> date:
        return date.fromisoformat(self.day)


def _brief(o: Outcome) -> dict[str, Any]:
    return {"status": o.status, "reasons": list(o.reasons),
            "detail": {k: v for k, v in jsonable(o.detail).items() if k in ("error", "claim", "message", "slot_id")}}


def initial(env: RunEnv, *, slot_id: str | None, run_date: str | None, mode: str | None,
            adhoc: bool = False) -> RunState:
    job = load_schedule().job_for_workflow(env.workflow).id
    return RunState(job, run_date or "", mode or "normal", slot_id or None, adhoc=adhoc)


def begin(open_store: Callable[[], Any], env: RunEnv, *, slot_id: str | None, run_date: str | None,
          mode: str | None, now: datetime, preflight: Callable[[Any, RunState], Outcome],
          notifier: Any = None, wait: Callable[..., Outcome] = slots.wait_for_holder,
          detached: bool = False, adhoc: bool = False, st: RunState | None = None,
          track: Callable[[RunState], Any] = lambda st: None) -> RunState:
    """例外を外へ出さない。結果は必ず finish が扱う。

    中断だけは外へ出す。呼び出し側は渡した st から、確保済みの枠と実行記録を知る。
    track は状態が進むたびに呼ばれる。
    detached は完了済みの枠を対象にした手動の作り直し。枠は確保せず、実行記録だけを残す。
    adhoc は枠の状態にかかわらず枠を確保せず、通知もしない。
    """
    sched = load_schedule()
    st = st or initial(env, slot_id=slot_id, run_date=run_date, mode=mode, adhoc=adhoc)
    job = st.job
    try:
        if adhoc:
            if slot_id:  # run-name に枠が入ると、起動側がその枠の実行と数える
                raise PipelineError("invalid_request", "leave slot_id empty for an ad hoc run")
            mode = mode or "normal"
            if not run_date:
                due = sched.latest_slot(job, now.date())
                if due.scheduled_at > now:
                    due = sched.latest_slot(job, due.target_date - timedelta(days=1))
                run_date = due.target_date.isoformat()
        req = slots.resolve_request(env.workflow, slot_id=slot_id or None, run_date=run_date or None,
                                    mode=mode or None, now=now)
        st.day, st.mode, st.slot_id = req.run_date.isoformat(), req.mode, req.slot_id
        track(st)
        store = open_store()
        st.price_attempt = req.mode
        if adhoc and req.slot_id:
            if env.ref not in ("refs/heads/main", "main") or env.attempt > 1:
                raise PipelineError("invalid_request", "ad hoc run needs a new dispatch on main")
            st.slot_id = None
        if detached and req.slot_id:
            if env.ref not in ("refs/heads/main", "main") or env.attempt > 1:
                raise PipelineError("invalid_request", "manual rebuild needs a new dispatch on main")
            held = slots.get_slot(store, req.slot_id)
            if held is not None and held.status in slots.DONE:
                st.slot_id = None
        if st.slot_id and req.slot_id:
            with interrupt.commit():
                c = slots.claim(store, req.slot_id, workflow=env.workflow, github_run_id=env.github_run_id,
                                attempt=env.attempt, ref=env.ref, mode=req.mode, now=now)
                if c.claimed:
                    st.claimed, st.price_attempt = True, c.price_attempt
                else:
                    st.silent = True
                    if not c.wait_for_run:
                        st.outcome = _brief(c.outcome())
                track(st)
            if not c.claimed:
                if c.wait_for_run:
                    st.outcome = _brief(wait(store, req.slot_id))
                return st
            notify.notify_start(job, req.slot_id, mode=req.mode, now=now, run_id=env.github_run_id,
                                notifier=notifier)
        with interrupt.commit():
            st.run_id = store.start_run(env.workflow, env.github_run_id, env.attempt, req.run_date, req.mode,
                                        st.slot_id)
            track(st)
    except Exception as exc:
        st.outcome = _brief(error_outcome(exc))
        return st
    try:
        out = preflight(store, st)
    except Exception as exc:
        out = error_outcome(exc, "preflight_failed")
    if out.failed:
        st.outcome = _brief(out if "preflight_failed" in out.reasons
                            else Outcome.of(["preflight_failed", *out.reasons], **out.detail))
        return st
    st.proceed = True
    return st


def compact(detail: dict[str, Any], limit: int = 16000) -> dict[str, Any]:
    """DB に残す詳細。大きすぎる場合は段ごとの状態だけにする。"""
    d = jsonable(detail)
    if len(json.dumps(d, ensure_ascii=False)) <= limit:
        return d
    stages = {k: {"status": v.get("status"), "reasons": v.get("reasons")}
              for k, v in (d.get("stages") or {}).items() if isinstance(v, dict)}
    return {"truncated": True, "stages": stages}


def decided(st: RunState, outcome: Outcome | None) -> Outcome:
    """開始時に決まった結果があればそれを使う。"""
    if st.outcome is not None:
        return Outcome.of(st.outcome["reasons"], **st.outcome.get("detail", {}))
    return outcome if outcome is not None else Outcome.of(["unexpected_skip"])


def finish(open_store: Callable[[], Any], env: RunEnv, st: RunState, outcome: Outcome | None, *,
           now: datetime, notifier: Any = None) -> Outcome:
    """記録に失敗しても通知は送る。"""
    outcome = decided(st, outcome)
    if st.silent:
        return outcome
    if st.run_id or st.claimed:
        try:
            store = open_store()
        except Exception as exc:
            store, outcome = None, outcome.merge(error_outcome(exc, "storage_error"))
        if store is not None:
            try:
                if st.run_id:
                    store.finish_run(st.run_id, Outcome.of(outcome.reasons, **compact(outcome.detail)))
            except Exception as exc:
                outcome = outcome.merge(error_outcome(exc, "storage_error"))
            try:  # 実行記録に失敗しても枠は解放する
                if st.claimed and st.slot_id:
                    slots.finish_slot(store, st.slot_id, outcome, github_run_id=env.github_run_id, now=now)
            except Exception as exc:
                outcome = outcome.merge(error_outcome(exc, "storage_error"))
    if not st.adhoc:
        notify.notify_finish(st.job, st.slot_id, outcome, mode=st.mode, now=now, run_id=env.github_run_id,
                             notifier=notifier)
    return outcome
