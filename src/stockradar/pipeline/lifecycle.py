"""CLI の 1 回の実行を包む。中断の制御、手元の状態ファイル、強制終了後の後始末（close）。

状態ファイルは同じジョブの RUNNER_TEMP に置く。段階は running → decided → closed。
"""
from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from stockradar.core import interrupt
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.ops import slots
from stockradar.ops.common import iso, utc
from stockradar.pipeline import guard, limits, runner
from stockradar.pipeline.context import Deps, error_outcome, outcome_from
from stockradar.pipeline.runner import RunEnv, RunState

log = logging.getLogger("stockradar.pipeline")

RUNNING, DECIDED, CLOSED = "running", "decided", "closed"
VERSION = 1
STEP_MARGIN = 60  # ステップの期限は Python の起動より前から数える


@dataclass
class Entry:
    key: str
    started_at: str
    state: RunState
    phase: str = RUNNING
    outcome: dict[str, Any] | None = None


def _record(o: Outcome) -> dict[str, Any]:
    return {"status": o.status, "reasons": list(o.reasons), "detail": runner.compact(o.detail)}


@dataclass
class Journal:
    """path が None なら何も書かない（手元の実行）。"""

    path: Path | None
    key: str
    entry: Entry | None = None

    @classmethod
    def of(cls, env: RunEnv, environ: Mapping[str, str]) -> "Journal":
        tmp = (environ.get("RUNNER_TEMP") or "").strip()
        return cls(Path(tmp) / f"stockradar-{env.key}.json" if tmp and env.github_run_id else None, env.key)

    def save(self, **changes: Any) -> None:
        assert self.entry is not None
        for k, v in changes.items():
            setattr(self.entry, k, v)
        if self.path is None:
            return
        body = json.dumps({"version": VERSION, **asdict(self.entry)}, ensure_ascii=False, default=str)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with interrupt.hold():
            tmp.write_text(body, encoding="utf-8")
            os.replace(tmp, self.path)

    def save_quietly(self, **changes: Any) -> None:
        """結果が決まった後の記録。書けなくても終了処理は続ける。"""
        try:
            self.save(**changes)
        except OSError as exc:
            log.error("cannot write run state file: %s", type(exc).__name__)

    def load(self) -> Entry | None:
        """無いか読めなければ None。"""
        if self.path is None or not self.path.exists():
            return None
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            if d.pop("version") != VERSION or d["key"] != self.key or d["phase"] not in (RUNNING, DECIDED, CLOSED):
                raise ValueError("unexpected content")
            e = Entry(**{**d, "state": RunState(**d["state"])})
            utc(e.started_at)
            if e.phase == DECIDED or e.outcome is not None:
                outcome_from(e.outcome or {})
            return e
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            log.error("cannot read run state file: %s", type(exc).__name__)
            return None


class Session:
    """中断を制御しながら 1 回の実行を進める。"""

    def __init__(self, env: RunEnv, environ: Mapping[str, str], state: RunState, now: datetime,
                 ctl: interrupt.Controller | None = None):
        self.env, self.state = env, state
        self.ctl = ctl or interrupt.Controller()
        self.journal = Journal.of(env, environ)
        self.journal.entry = Entry(env.key, iso(now), state)
        self._stack = ExitStack()

    def track(self, st: RunState | None = None) -> None:
        self.journal.save()

    def deps(self, deps: Deps) -> Deps:
        return self._stack.enter_context(guard.guarded(deps))

    @contextmanager
    def open(self, job: str | None = None) -> Iterator["Session"]:
        """この区間を出るまでシグナルを受ける。job を渡すと内部期限を掛ける。"""
        self.journal.save()
        with self.ctl, self._stack:
            self.ctl.limit(*(limits.first(job) if job else (self.state.job, None)))
            yield self

    def run(self, body: Callable[[], Outcome | None]) -> Outcome:
        """body を実行して結果を確定し、状態ファイルに残す。"""
        out: Outcome | None = None
        try:
            with self.ctl.interruptible():
                out = body()
        except interrupt.Interrupted as exc:
            out = exc.outcome()
        except Exception as exc:
            out = error_outcome(exc)
        finally:
            self._stack.close()
        st = self.state
        if st.outcome is not None:
            # 開始時に決まった結果は、後から届いた取消で変えない
            self.ctl.decided = True
            final = runner.decided(st, out)
        else:
            final = self.ctl.decide(runner.decided(st, out))
        self.journal.save_quietly(phase=DECIDED, outcome=_record(final))
        return final

    def finish(self, open_store: Callable[[], Any], outcome: Outcome, *, now: datetime,
               notifier: Any = None) -> Outcome:
        final = runner.finish(open_store, self.env, self.state, outcome, now=now, notifier=notifier)
        self.journal.save_quietly(phase=CLOSED)
        return final


def skip(env: RunEnv, environ: Mapping[str, str], state: RunState, now: datetime) -> None:
    """何も始めずに終える実行。close に後始末をさせない。"""
    j = Journal.of(env, environ)
    j.entry = Entry(env.key, iso(now), state, CLOSED)
    j.save_quietly()


# ---------------------------------------------------------------- close

def _mine(env: RunEnv, row: Mapping[str, Any]) -> bool:
    return (row.get("workflow") == env.workflow and int(row.get("github_run_id") or 0) == env.github_run_id
            and int(row.get("attempt") or 1) == env.attempt)


def _recover(store: Any, env: RunEnv, st: RunState, scheduled: bool) -> slots.SlotState | None:
    """DB に残る実行記録と枠から状態を補う。この実行が確保した枠を返す。"""
    row = next((r for r in store.running_runs() if _mine(env, r)), None)
    if row is not None:
        st.run_id = str(row["id"])
        st.mode = row.get("mode") or st.mode
        st.slot_id = row.get("slot_id")
        if row.get("run_date"):
            st.day = str(row["run_date"])
    if not scheduled or st.adhoc or env.attempt > 1:
        return None
    held = next((s for s in slots.list_slots(store, statuses=["claimed"], job=st.job)
                 if s.github_run_id == env.github_run_id), None)
    if held is None and st.slot_id:
        s = slots.get_slot(store, st.slot_id)
        held = s if s is not None and s.github_run_id == env.github_run_id else None
    if held is not None:
        st.slot_id, st.claimed, st.mode = held.slot_id, True, held.mode or st.mode
        st.day = held.target_date.isoformat()
    return held


def _lost(cancelled: bool, entry: Entry | None, now: datetime, step_minutes: int | None) -> Outcome:
    if cancelled:
        return Outcome.of(["cancelled"], closed_by="close")
    if entry is None:
        return Outcome.of(["preflight_failed"], error="run state is missing", closed_by="close")
    spent = (now - utc(entry.started_at)).total_seconds()
    if step_minutes and spent >= step_minutes * 60 - STEP_MARGIN:
        return Outcome.of(["timeout"], limit_seconds=step_minutes * 60, closed_by="close")
    return Outcome.of(["internal_error"], error="run step ended without a result", closed_by="close")


def _resolve(env: RunEnv, st: RunState, mode: str, now: datetime) -> None:
    """入力から枠と種別を補う。"""
    if st.adhoc:
        st.slot_id = None
        return
    try:
        req = slots.resolve_request(env.workflow, slot_id=st.slot_id, run_date=st.day or None,
                                    mode=mode or None, now=now)
    except PipelineError:
        return
    st.slot_id, st.mode, st.day = req.slot_id, req.mode, req.run_date.isoformat()


def close(open_store: Callable[[], Any], env: RunEnv, environ: Mapping[str, str], *, scheduled: bool,
          now: datetime, cancelled: bool = False, step: str = "", step_minutes: int | None = None,
          slot_id: str = "", run_date: str = "", mode: str = "", adhoc: bool = False,
          notifier: Any = None) -> Outcome:
    """本処理のステップが閉じ損ねた実行を閉じる。

    閉じられたとき、閉じる必要がないときは成功を返す。記録や解放に失敗したときだけ失敗を返す。
    """
    journal = Journal.of(env, environ)
    if journal.path is None:
        raise PipelineError("invalid_request", "close requires GitHub Actions (GITHUB_RUN_ID and RUNNER_TEMP)")
    entry = journal.load()
    if (entry is not None and entry.phase == CLOSED) or (entry is None and step == "success"):
        return Outcome.of(["already_complete"], closed=False)

    if entry is not None:
        st = entry.state
    elif scheduled:
        st = runner.initial(env, slot_id=slot_id, run_date=run_date, mode=mode, adhoc=adhoc)
        _resolve(env, st, mode, now)
    else:
        st = RunState(env.workflow.removesuffix(".yml"), "", "", adhoc=True)
    journal.entry = entry or Entry(env.key, iso(now), st)

    def done(**detail: Any) -> Outcome:
        journal.save_quietly(phase=CLOSED)
        return Outcome.of(["already_complete"], closed=False, **detail)

    if st.silent:
        return done(silent=True)

    known = entry.outcome if entry is not None else None
    out = outcome_from(known) if known else _lost(cancelled, entry, now, step_minutes)
    errors: list[Outcome] = []
    if entry is None or (entry.phase == RUNNING and not st.run_id):
        try:
            store = open_store()
            held = _recover(store, env, st, scheduled)
            if entry is None and not st.run_id:
                if held is not None and held.status != "claimed":
                    return done(slot_status=held.status)
                if held is None and st.adhoc:
                    return done()
                if held is None and st.slot_id:
                    # 開始していれば枠を確保できなかった実行（重複・Re-run・main 以外）
                    other = slots.get_slot(store, st.slot_id)
                    if env.attempt > 1 or env.ref not in ("refs/heads/main", "main") or (
                            other is not None and (other.status in slots.DONE or other.held(now))):
                        return done(silent=True)
        except Exception as exc:
            errors.append(error_outcome(exc, "storage_error"))
            out = out.merge(*errors)

    journal.save_quietly(phase=DECIDED, outcome=_record(out))
    st.outcome = None
    final = runner.finish(open_store, env, st, out, now=now, notifier=notifier)
    journal.save_quietly(phase=CLOSED)
    detail: dict[str, Any] = {"closed": True, "run_id": st.run_id, "slot_id": st.slot_id, "recorded": _record(final)}
    if errors or final.reasons != out.reasons:
        return Outcome.of(["storage_error"], **detail)
    return Outcome.of(**detail)
