from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone

import pytest

from stockradar.core.outcome import Outcome, PipelineError
from stockradar.ops import slots as L
from stockradar.core.settings import load_config
from stockradar.ops.schedule import parse_schedule
from stockradar.store.api import ConflictError, StorageError
from stockradar.store.fake import FakeStore

pytestmark = pytest.mark.unit

SID = "daily:2027-01-13"
T0 = datetime(2027, 1, 13, 6, 46, tzinfo=timezone.utc)
FAIL = Outcome.of(["internal_error"])


@pytest.fixture(autouse=True)
def fixed_cutover(monkeypatch):
    """切替日の設定に依存させない。"""
    raw = copy.deepcopy(load_config("schedule.yaml"))
    raw["enabled_from"] = "2027-01-01"
    for j in raw["jobs"].values():
        j.pop("enabled_from", None)
    s = parse_schedule(raw)
    monkeypatch.setattr(L, "load_schedule", lambda: s)
    monkeypatch.setattr(L, "flag", lambda n: "2027-01-04")
    return s



def claim(store, run=1, now=T0, sid=SID, **kw):
    args = {"workflow": "daily.yml", "github_run_id": run, "attempt": 1, "ref": "refs/heads/main", **kw}
    return L.claim(store, sid, now=now, **args)


@pytest.fixture
def store():
    return L.MemorySlotStore()


def test_claim_and_duplicate(store):
    c = claim(store)
    assert (c.claimed, c.job, c.target_date, c.attempt_no, c.wait_for_run) == (True, "daily", date(2027, 1, 13), 1, None)
    assert claim(store).attempt_no == 1  # 同じ実行の再送
    d = claim(store, run=2)
    assert not d.claimed and d.wait_for_run == 1 and d.reason == "held"
    L.finish_slot(store, SID, Outcome.of(), github_run_id=1, now=T0)
    e = claim(store, run=3)
    assert e.reason == "already_complete" and e.outcome().reasons == ("slot_not_claimed",)


@pytest.mark.parametrize("kw,reason", [
    ({"ref": "refs/heads/dev"}, "ref_not_allowed"),
    ({"attempt": 2}, "rerun_rejected"),
    ({"now": T0 - timedelta(hours=1)}, "not_due"),
    ({"now": T0 + timedelta(days=5), "mode": "normal"}, "expired"),
    ({"now": T0 + timedelta(days=200), "mode": "recover"}, "recover_out_of_range"),
])
def test_rejections_have_no_side_effects(store, kw, reason):
    c = claim(store, **kw)
    assert c.reason == reason and c.rejected and c.outcome().failed and c.message
    assert store.calls == []


def test_monthly_recoverable_in_cutover_month(store):
    assert claim(store, sid="daily:2027-01-01", mode="recover").reason == "recover_out_of_range"
    assert claim(store, sid="monthly:2026-12-01", workflow="monthly.yml", mode="recover").reason \
        == "recover_out_of_range"
    assert claim(store, sid="monthly:2027-01-01", workflow="monthly.yml", mode="recover").claimed


def test_replay_never_writes(store):
    c = claim(store, mode="replay")
    assert not c.claimed and not c.rejected and store.calls == []


@pytest.mark.parametrize("kw", [{"workflow": "monthly.yml"}, {"run_date": "2027-01-12"}, {"mode": "x"},
                                {"run": 0}, {"sid": "bogus"}])
def test_invalid(store, kw):
    with pytest.raises(PipelineError):
        claim(store, **kw)


def test_retry_increments_attempt(store):
    claim(store)
    L.finish_slot(store, SID, FAIL, github_run_id=1, now=T0)
    assert claim(store).reason == "rerun_rejected"
    assert claim(store, run=2).attempt_no == 2
    st = L.get_slot(store, SID)
    assert st.history[0]["github_run_id"] == 1 and st.history[0]["reason_codes"] == ["internal_error"]


def test_expired_lease_can_be_taken(store):
    claim(store)
    later = T0 + timedelta(hours=4)
    assert claim(store, run=2, now=later).attempt_no == 2
    with pytest.raises(ConflictError):
        L.finish_slot(store, SID, Outcome.of(), github_run_id=1, now=later)


def test_finish_idempotent(store):
    claim(store)
    L.finish_slot(store, SID, FAIL, github_run_id=1, now=T0)
    assert L.finish_slot(store, SID, FAIL, github_run_id=1, now=T0).status == "failed"
    with pytest.raises(ConflictError):
        L.finish_slot(store, SID, Outcome.of(), github_run_id=1, now=T0)
    with pytest.raises(StorageError):
        L.finish_slot(store, "daily:2020-01-06", FAIL, github_run_id=1, now=T0)


def test_missed_reported_once_and_recoverable(store):
    claim(store)  # 確保時に過去の枠も missed になる
    assert L.get_slot(store, "daily:2027-01-05").status == "missed"
    out = L.mark_missed(store, T0)
    assert out.reasons == ("slot_missed",) and "daily:2027-01-05" in out.detail["missed_slots"]
    assert L.mark_missed(store, T0).status == "success"
    c = claim(store, run=5, sid="daily:2027-01-05", mode="recover")
    assert c.claimed and c.price_attempt == "recover"


def test_list_pagination(store, fixed_cutover):
    L.sync_slots(store, T0)
    full = L.list_slots(store)
    assert len(full) == len(fixed_cutover.expected_slots(T0))
    assert L.list_slots(store, page_size=7) == full
    assert [s.slot_id for s in L.list_slots(store, statuses=["claimed"])] == []


def test_wait_for_holder(store):
    claim(store)
    assert L.wait_for_holder(store, SID, timeout_s=60, sleep=lambda s: None).reasons == ("timeout",)
    L.wait_for_holder(store, SID, sleep=lambda s: L.finish_slot(store, SID, FAIL, github_run_id=1, now=T0))
    assert L.wait_for_holder(store, SID).reasons == ("internal_error",)


def test_fake_store_gets_memory_slots():
    fs = FakeStore()
    assert claim(fs).claimed and L.get_slot(fs, SID).status == "claimed"
    with pytest.raises(StorageError):
        claim(object())


def test_resolve_request():
    r = L.resolve_request("daily.yml", slot_id=SID, run_date="2027-01-13", mode="normal", now=T0)
    assert (r.slot_id, r.run_date, r.mode) == (SID, date(2027, 1, 13), "normal")
    assert L.resolve_request("daily.yml", now=T0).slot_id == SID
    past = L.resolve_request("daily.yml", run_date="2027-01-08", now=T0)
    assert (past.slot_id, past.mode) == (None, "replay")
    assert L.resolve_request("daily.yml", run_date="2027-01-08", mode="recover", now=T0).slot_id == "daily:2027-01-08"
    assert L.resolve_request("monthly.yml", run_date="2027-01-10", mode="recover", now=T0).slot_id == "monthly:2027-01-01"
    for kw in ({"slot_id": SID, "run_date": "2027-01-12"}, {"slot_id": "patch:2027-01-13"},
               {"run_date": "2027-02-01"}, {"run_date": "x"}, {"mode": "x"}):
        with pytest.raises(PipelineError):
            L.resolve_request("daily.yml", now=T0, **kw)


def test_transient_retry(monkeypatch):
    from stockradar.store.transport import TransientError

    monkeypatch.setattr(L.time, "sleep", lambda s: None)

    class Flaky(L.MemorySlotStore):
        fails = 1

        def rpc(self, name, **p):
            if self.fails:
                self.fails -= 1
                raise TransientError("x")
            return super().rpc(name, **p)

    s = Flaky()
    assert claim(s).claimed
    s.fails = 1
    with pytest.raises(TransientError):
        L.mark_missed(s, T0)
