"""予定枠の確保・終了・未実行記録。"""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from stockradar.core import calendar as cal
from stockradar.core.outcome import REASONS, Outcome, PipelineError
from stockradar.core.settings import flag
from stockradar.ops.common import as_date, iso, log, now_utc, shift_month, utc
from stockradar.ops.schedule import MODES, Schedule, Slot, load_schedule, normalize_workflow
from stockradar.ops.slots_memory import MemorySlotStore, attach_memory_slots
from stockradar.store.api import StorageError
from stockradar.store.transport import TransientError

__all__ = ["Claim", "MemorySlotStore", "RunRequest", "SlotState", "attach_memory_slots", "claim", "finish_slot",
           "get_slot", "list_slots", "mark_missed", "resolve_request", "sync_slots", "wait_for_holder"]

DONE = ("success", "degraded")
OPEN = ("due", "claimed", "failed")
# 実行を失敗で終えるべき拒否理由。
REJECTED = {
    "ref_not_allowed": "予定枠は main ブランチからの実行だけが確保できる",
    "rerun_rejected": "GitHub の Re-run は使えない。同じ slot_id と mode=recover で新しく workflow_dispatch する",
    "not_due": "予定時刻より前の枠は確保できない",
    "expired": "自動復旧の期限を過ぎている。mode=recover で起動する",
    "recover_out_of_range": "手動 recover の対象期間外",
    "job_disabled": "予定表で無効になっているジョブ",
}


class RpcStore(Protocol):
    def rpc(self, name: str, **params: Any) -> Any: ...


def _backend(store: Any) -> RpcStore:
    mem = getattr(store, "_ops_memory_slots", None)
    if mem is not None:
        return mem
    if callable(getattr(store, "rpc", None)):
        return store
    from stockradar.store.fake import FakeStore

    if isinstance(store, FakeStore):
        return attach_memory_slots(store)
    raise StorageError("store has no rpc()")


def _rpc(store: Any, name: str, **params: Any) -> Any:
    backend = _backend(store)
    # 報告済みにする呼出しだけは、応答を失った後の再送で報告が消えるので再試行しない。
    tries = 1 if params.get("p_ack") else 3
    for i in range(tries):
        try:
            res = backend.rpc(name, **params)
            break
        except TransientError:
            if i == tries - 1:
                raise
            log.warning("retrying %s", name)
            time.sleep(1.0 * 2 ** i)
    return json.loads(res) if isinstance(res, (str, bytes)) else res


def _opt(v: Any) -> datetime | None:
    return utc(v) if v else None


@dataclass(frozen=True)
class SlotState:
    slot_id: str
    job: str
    workflow: str
    target_date: date
    scheduled_at: datetime
    deadline_at: datetime
    status: str
    attempt_no: int
    github_run_id: int | None
    mode: str | None
    claimed_at: datetime | None
    lease_expires_at: datetime | None
    finished_at: datetime | None
    reason_codes: tuple[str, ...]
    missed_at: datetime | None
    history: tuple[dict[str, Any], ...] = field(default=(), compare=False)

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "SlotState":
        return cls(d["slot_id"], d["job"], d["workflow"], as_date(d["target_date"]), utc(d["scheduled_at"]),
                   utc(d["deadline_at"]), d["status"], int(d["attempt_no"]),
                   int(d["github_run_id"]) if d.get("github_run_id") is not None else None, d.get("mode"),
                   _opt(d.get("claimed_at")), _opt(d.get("lease_expires_at")), _opt(d.get("finished_at")),
                   tuple(d.get("reason_codes") or ()), _opt(d.get("missed_at")), tuple(d.get("history") or ()))

    def held(self, now: datetime) -> bool:
        return self.status == "claimed" and self.lease_expires_at is not None and self.lease_expires_at > now

    def outcome(self) -> Outcome:
        """記録された結果。未知の理由コードは internal_error にする。"""
        if self.status not in (*DONE, "failed", "missed"):
            return Outcome.of(["timeout"], slot_id=self.slot_id, slot_status=self.status)
        codes = [c if c in REASONS else "internal_error" for c in self.reason_codes]
        if self.status == "missed":
            codes = [c for c in codes if REASONS[c] == "failed"] or ["timeout"]
        return Outcome.of(codes, slot_id=self.slot_id, slot_status=self.status)


@dataclass(frozen=True)
class Claim:
    claimed: bool
    job: str
    target_date: date
    attempt_no: int
    wait_for_run: int | None
    slot_id: str = ""
    reason: str = ""
    mode: str = ""
    price_attempt: str = "normal"
    is_session: bool = True

    @property
    def rejected(self) -> bool:
        """実行を失敗で終えるべき拒否か。"""
        return self.reason in REJECTED

    @property
    def message(self) -> str:
        return REJECTED.get(self.reason, self.reason)

    def outcome(self) -> Outcome:
        """確保できなかったときの結果。wait_for_run がある場合は wait_for_holder を使う。"""
        if self.claimed:
            return Outcome.of(["ok"], slot_id=self.slot_id)
        code = "invalid_request" if self.rejected else "replay_only" if self.reason == "replay" else "slot_not_claimed"
        return Outcome.of([code], slot_id=self.slot_id, claim=self.reason, message=self.message)


@dataclass(frozen=True)
class RunRequest:
    job: str
    slot_id: str | None
    run_date: date
    mode: str


def _recover_floor(sched: Schedule, now: datetime) -> date:
    return max(as_date(flag("recover_enabled_from")), shift_month(cal.today_jst(now), -sched.manual_recover_months))


def resolve_request(workflow: str, *, slot_id: str | None = None, run_date: str | date | None = None,
                    mode: str | None = None, now: datetime | None = None,
                    schedule: Schedule | None = None) -> RunRequest:
    """workflow_dispatch の入力から枠・対象日・実行種別を決める。不正な組合せは invalid_request。"""
    sched, t = schedule or load_schedule(), now_utc(now)
    job = sched.job_for_workflow(workflow)
    mode = (mode or "").strip() or None
    if mode is not None and mode not in MODES:
        raise PipelineError("invalid_request", f"unknown mode: {mode!r}")
    try:
        day = as_date(run_date) if run_date else None
    except ValueError:
        raise PipelineError("invalid_request", f"invalid run_date: {run_date!r}") from None

    if slot_id:
        slot = sched.parse_slot(slot_id)
        if slot.job != job.id:
            raise PipelineError("invalid_request", f"{slot_id} does not belong to {job.workflow}")
        if day is not None and day != slot.target_date:
            raise PipelineError("invalid_request", f"run_date {day} does not match {slot_id}")
        mode = mode or sched.auto_mode(slot, t)
        return RunRequest(job.id, None if mode == "replay" else slot.slot_id, slot.target_date, mode)

    # 枠の指定がない手動実行。
    current = sched.latest_slot(job.id, t.date())
    if current.scheduled_at > t and job.day_of_month is not None:
        current = sched.latest_slot(job.id, current.target_date - timedelta(days=1))
    if day is None:
        day = current.target_date
    if job.day_of_month is not None:
        day = day.replace(day=job.day_of_month)
    if day > max(t.date(), cal.today_jst(t)):
        raise PipelineError("invalid_request", f"run_date {day} is in the future")
    slot = sched.slot(job.id, day)
    if mode is None:
        mode = "normal" if sched.auto_mode(slot, t) == "normal" else "replay"
    if mode == "replay":
        if day < shift_month(cal.today_jst(t), -sched.manual_recover_months):
            raise PipelineError("invalid_request", f"replay date {day} is out of range")
        return RunRequest(job.id, None, day, mode)
    return RunRequest(job.id, slot.slot_id, day, mode)


def _admission(sched: Schedule, slot: Slot, mode: str | None, now: datetime) -> str | None:
    job = sched.job(slot.job)
    if not job.enabled:
        return "job_disabled"
    if now < slot.scheduled_at:
        return "not_due"
    grace = timedelta(minutes=int(sched.dispatch["claim_grace_minutes"]))
    if slot.target_date >= job.enabled_from and now < slot.deadline_at + grace:
        return None
    if mode == "normal":
        return "expired"
    floor = _recover_floor(sched, now)
    if job.day_of_month is not None:
        floor = floor.replace(day=1)  # 月次は開始日を含む月から復旧できる
    return None if slot.target_date >= floor else "recover_out_of_range"


def claim(store: Any, slot_id: str, *, workflow: str, github_run_id: int, attempt: int, ref: str,
          mode: str | None = None, run_date: str | date | None = None, now: datetime | None = None,
          schedule: Schedule | None = None) -> Claim:
    """予定枠を原子的に確保する。

    attempt は GITHUB_RUN_ATTEMPT、ref は GITHUB_REF。不正な slot_id・workflow の不一致は PipelineError。
    mode を省略すると、期限後でも手動 recover の範囲内なら確保する。
    """
    sched, t = schedule or load_schedule(), now_utc(now)
    slot = sched.parse_slot(slot_id)
    wf = normalize_workflow(workflow)
    if wf != slot.workflow:
        raise PipelineError("invalid_request", f"{slot_id} does not belong to {wf}")
    if run_date and str(run_date) != slot.target_date.isoformat():
        raise PipelineError("invalid_request", f"run_date {run_date} does not match {slot_id}")
    mode = mode or None
    if mode is not None and mode not in MODES:
        raise PipelineError("invalid_request", f"unknown mode: {mode!r}")
    try:
        run_id, att = int(github_run_id), int(attempt)
    except (TypeError, ValueError):
        raise PipelineError("invalid_request", "github_run_id and attempt must be integers") from None
    if run_id <= 0 or att < 1:
        raise PipelineError("invalid_request", "github_run_id and attempt must be positive")

    def deny(reason: str) -> Claim:
        log.warning("slot %s not claimed: %s %s", slot_id, reason, REJECTED.get(reason, ""))
        return Claim(False, slot.job, slot.target_date, 0, None, slot_id, reason, mode or "",
                     "replay" if mode == "replay" else "normal", slot.is_session)

    if mode == "replay":
        return deny("replay")
    if ref not in ("refs/heads/main", "main"):
        return deny("ref_not_allowed")
    if att > 1:
        return deny("rerun_rejected")
    denied = _admission(sched, slot, mode, t)
    if denied:
        return deny(denied)
    effective = mode or sched.auto_mode(slot, t)
    res = _rpc(store, "ops_claim_slot", p_slot=slot.to_record(), p_workflow=wf, p_github_run_id=run_id,
               p_attempt=att, p_ref=ref, p_mode=effective,
               p_expected=[s.to_record() for s in sched.expected_slots(t)], p_now=iso(t))
    if not isinstance(res, dict) or "claimed" not in res:
        raise StorageError("unexpected response from ops_claim_slot")
    state = SlotState.from_json(res["slot"]) if res.get("slot") else None
    n = state.attempt_no if state else 0
    wait = res.get("wait_for_run")
    if not res["claimed"]:
        log.warning("slot %s not claimed: %s", slot_id, res["reason"])
    return Claim(bool(res["claimed"]), slot.job, slot.target_date, n, int(wait) if wait is not None else None,
                 slot_id, res["reason"], effective, sched.price_attempt(slot, n, t, effective), slot.is_session)


def finish_slot(store: Any, slot_id: str, outcome: Outcome, *, github_run_id: int,
                now: datetime | None = None) -> SlotState:
    """確保した実行が結果を記録する。同じ結果の再送は成功、異なる結果や他の実行からは ConflictError。"""
    res = _rpc(store, "ops_finish_slot", p_slot_id=slot_id, p_github_run_id=int(github_run_id),
               p_status=outcome.status, p_reason_codes=list(outcome.reasons), p_now=iso(now_utc(now)))
    return SlotState.from_json(res)


def sync_slots(store: Any, now: datetime, *, schedule: Schedule | None = None) -> None:
    """開始時刻を過ぎた枠を登録し、期限切れを missed にする（報告は mark_missed に残す）。"""
    sched, t = schedule or load_schedule(), utc(now)
    _rpc(store, "ops_mark_missed", p_expected=[s.to_record() for s in sched.expected_slots(t)], p_now=iso(t),
         p_ack=False)


def mark_missed(store: Any, now: datetime, *, schedule: Schedule | None = None) -> Outcome:
    """期限切れの未完了枠を missed にし、未報告の分を slot_missed で返す。各枠の報告は 1 回だけ。"""
    sched, t = schedule or load_schedule(), utc(now)
    rows = _rpc(store, "ops_mark_missed", p_expected=[s.to_record() for s in sched.expected_slots(t)],
                p_now=iso(t), p_ack=True)
    missed = [SlotState.from_json(r) for r in rows or []]
    # 報告前に復旧できた枠は記録だけ残す。
    pending = [s.slot_id for s in missed if s.status not in DONE]
    recovered = [s.slot_id for s in missed if s.status in DONE]
    for sid in pending:
        log.warning("slot missed: %s", sid)
    return Outcome.of(["slot_missed"] if pending else [], missed_slots=pending, recovered_slots=recovered)


def list_slots(store: Any, *, statuses: Iterable[str] | None = None, job: str | None = None,
               since: datetime | None = None, slot_id: str | None = None, page_size: int = 500) -> list[SlotState]:
    """開始時刻順に全件返す。件数が合わなければ StorageError。"""
    out: list[SlotState] = []
    after: dict[str, str] | None = None
    st = list(statuses) if statuses is not None else None
    while True:
        res = _rpc(store, "ops_list_slots", p_statuses=st, p_job=job, p_since=iso(since) if since else None,
                   p_slot_id=slot_id, p_limit=page_size, p_after=after)
        page = res["slots"]
        out += [SlotState.from_json(r) for r in page]
        if len(page) < page_size or len(out) >= res["total"]:
            if len(out) != res["total"]:
                raise StorageError(f"slot listing incomplete: {len(out)}/{res['total']}")
            return out
        after = {"scheduled_at": page[-1]["scheduled_at"], "slot_id": page[-1]["slot_id"]}


def get_slot(store: Any, slot_id: str) -> SlotState | None:
    rows = list_slots(store, slot_id=slot_id)
    return rows[0] if rows else None


def wait_for_holder(store: Any, slot_id: str, *, timeout_s: float | None = None, poll_s: float = 30.0,
                    sleep: Callable[[float], None] = time.sleep, schedule: Schedule | None = None) -> Outcome:
    """先行する実行の終了を待ち、同じ結論を返す（重複実行用）。"""
    sched = schedule or load_schedule()
    limit = timeout_s if timeout_s is not None else sched.parse_slot(slot_id).lease_seconds
    waited = 0.0
    while True:
        state = get_slot(store, slot_id)
        if state is None:
            raise PipelineError("invalid_request", f"unknown slot {slot_id}")
        if state.status != "claimed":
            return state.outcome()
        if waited >= limit:
            return Outcome.of(["timeout"], slot_id=slot_id, waited_for=state.github_run_id)
        sleep(poll_s)
        waited += poll_s
