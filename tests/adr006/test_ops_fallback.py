from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

import pytest

from stockradar.core.outcome import Outcome
from stockradar.core.settings import load_config
from stockradar.ops import fallback as F
from stockradar.ops import slots as L
from stockradar.ops.github import FakeGitHub, GitHubClient, github_from_env
from stockradar.ops.http import FakeHttp, HttpError, Response, TransportError, json_response
from stockradar.ops.notify import Notifier
from stockradar.ops.schedule import healthchecks_config, parse_schedule, run_name

pytestmark = pytest.mark.unit


def t(s):
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


def sched(start="2026-08-25"):
    raw = copy.deepcopy(load_config("schedule.yaml"))
    raw["enabled_from"] = start
    return parse_schedule(raw)


def complete(store, s, until, skip=()):
    for i, x in enumerate(s.expected_slots(until)):
        if x.slot_id not in skip:
            L.claim(store, x.slot_id, workflow=x.workflow, github_run_id=i + 1, attempt=1, ref="main",
                    now=x.scheduled_at, schedule=s)
            L.finish_slot(store, x.slot_id, Outcome.of(), github_run_id=i + 1, now=x.scheduled_at)


def test_incident_2026_08_26_is_recovered_in_order():  # F51
    s, store, gh = sched(), L.MemorySlotStore(), FakeGitHub()
    complete(store, s, t("2026-08-26T00:00"))
    now = t("2026-08-26T13:20")
    assert F.run_fallback(store, gh, now, schedule=s).detail["dispatched"] == "patch:2026-08-26"
    L.claim(store, "patch:2026-08-26", workflow="daily_universe_patch.yml", github_run_id=900, attempt=1,
            ref="main", now=now, schedule=s)
    assert F.run_fallback(store, gh, now, schedule=s).detail["dispatched"] is None
    L.finish_slot(store, "patch:2026-08-26", Outcome.of(), github_run_id=900, now=now)
    F.run_fallback(store, gh, now, schedule=s)
    assert gh.dispatched[-1] == ("daily.yml", {"slot_id": "daily:2026-08-26", "run_date": "2026-08-26",
                                               "mode": "normal"})
    assert any(c["key"] == "daily" and c["schedule"] == "45 6 * * *" for c in healthchecks_config(s)["checks"])


@pytest.mark.parametrize("now,mode", [("2026-08-26T16:00", "normal"),  # JST の日付またぎ
                                      ("2026-08-27T09:20", "recover")])  # 20 時間遅れ F56
def test_late_fallback(now, mode):
    s, store, gh = sched(), L.MemorySlotStore(), FakeGitHub()
    complete(store, s, t(now), skip={"daily:2026-08-26"})
    out = F.run_fallback(store, gh, t(now), schedule=s)
    assert out.detail["inputs"] == {"slot_id": "daily:2026-08-26", "run_date": "2026-08-26", "mode": mode}


def test_unrelated_runs_do_not_fill_slot():  # F52
    s, store, gh = sched(), L.MemorySlotStore(), FakeGitHub()
    now = t("2026-08-26T10:00")
    complete(store, s, now, skip={"daily:2026-08-26"})
    at = t("2026-08-26T07:00")
    gh.add(1, "daily.yml", "manual run", at=at)
    gh.add(2, "daily.yml", run_name("daily:2026-08-26"), status="in_progress", at=at, branch="dev")
    gh.add(3, "daily.yml", run_name("daily:2026-08-26"), conclusion="cancelled", at=at)
    assert F.run_fallback(store, gh, now, schedule=s).detail["dispatched"] == "daily:2026-08-26"


def test_skips_and_waits():
    s, store, gh = sched(), L.MemorySlotStore(), FakeGitHub()
    sid, now = "daily:2026-08-26", t("2026-08-26T07:00")
    complete(store, s, now, skip={sid})
    assert F.run_fallback(store, gh, now, schedule=s).detail["skipped"] == {sid: "too_early"}
    gh.add(1, "daily.yml", run_name(sid), status="queued", at=now)
    assert F.run_fallback(store, gh, now + timedelta(hours=1), schedule=s).detail["reason"].startswith("in_progress")
    gh.add(1, "daily.yml", run_name(sid), conclusion="failure", at=now + timedelta(hours=1))
    out = F.run_fallback(store, gh, now + timedelta(minutes=70), schedule=s)
    assert out.detail["reason"] == f"waiting_retry:{sid}"
    for i in range(2, 5):
        gh.add(i, "daily.yml", run_name(sid), conclusion="failure", at=now)
    out = F.run_fallback(store, gh, now + timedelta(hours=3), schedule=s)
    assert out.detail["skipped"] == {sid: "attempts_exhausted"} and not gh.dispatched


def test_dry_run_writes_nothing():
    store, gh = L.MemorySlotStore(), FakeGitHub()
    out = F.run_fallback(store, gh, t("2026-08-26T10:00"), dry_run=True, schedule=sched())
    assert out.detail["dispatched"] and not gh.dispatched and store.calls == ["ops_list_slots"]


def test_cli_notifies():
    http = FakeHttp(lambda c: Response(200, b"OK"))
    n = Notifier(env={"HEALTHCHECKS_PING_KEY": "k"}, http=http)
    gh = FakeGitHub()
    now = t("2027-01-13T10:00")
    assert F.main([], store=L.MemorySlotStore(), github=gh, notifier=n, now=now) == 0
    gh.fail.add("dispatch")
    assert F.main([], store=L.MemorySlotStore(), github=gh, notifier=n, now=now) == 2
    assert [c.url.rsplit("/", 1)[-1] for c in http.calls] == ["stockradar-fallback", "fail"]


# ---- GitHub client

def run_json(i, title="daily [daily:2027-01-13]"):
    return {"id": i, "path": ".github/workflows/daily.yml", "display_title": title, "status": "queued",
            "conclusion": None, "head_branch": "main", "event": "workflow_dispatch",
            "created_at": "2027-01-13T06:45:00Z", "updated_at": "2027-01-13T06:45:00Z"}


def client(handler):
    http = FakeHttp(handler)
    return GitHubClient("o/r", "tok", http=http, sleep=lambda s: None), http


def test_client_dispatch_lost_response():
    runs = []

    def h(c):
        if c.method == "POST":
            runs.append(run_json(7))
            raise TransportError("timeout")
        return json_response(200, {"workflow_runs": runs})

    gh, http = client(h)
    assert gh.dispatch("daily.yml", {"slot_id": "daily:2027-01-13"}) == 7
    assert sum(c.method == "POST" for c in http.calls) == 1


def test_client_errors_and_pages():
    gh, http = client(lambda c: json_response(401, {}) if c.method == "POST"
                      else json_response(200, {"workflow_runs": []}))
    with pytest.raises(HttpError):
        gh.dispatch("daily.yml", {"slot_id": "x"})
    assert sum(c.method == "POST" for c in http.calls) == 1

    gh, _ = client(lambda c: json_response(200, {"workflow_runs": [run_json(i) for i in range(100)]
                                                 if c.params["page"] == 1 else [run_json(500)]}))
    assert len(gh.list_runs("daily.yml", t("2027-01-13T00:00"))) == 101

    gh, _ = client(lambda c: json_response(404, {}))
    assert gh.get_run(1) is None and gh.workflow_state("x.yml") is None

    gh, _ = client(lambda c: json_response(200, [{"number": 1}, {"number": 2, "pull_request": {}}]))
    assert gh.open_issues() == [{"number": 1}]
    with pytest.raises(Exception, match="GITHUB_TOKEN"):
        github_from_env({})
