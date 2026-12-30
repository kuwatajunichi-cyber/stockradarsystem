from __future__ import annotations

import copy
import json
import shutil
import subprocess
from datetime import date, datetime, timedelta, timezone

import pytest

from stockradar.core import calendar as cal
from stockradar.core.outcome import PipelineError
from stockradar.core.settings import load_config, repo_root
from stockradar.ops import schedule as S

pytestmark = pytest.mark.unit


def t(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


def raw() -> dict:
    return copy.deepcopy(load_config("schedule.yaml"))


def test_jobs_and_times():
    s = S.load_schedule()
    assert {j.workflow: j.cron for j in s.jobs.values()} == {
        "monthly.yml": "0 2 1 * *", "daily_universe_patch.yml": "0 3 * * *",
        "daily.yml": "45 6 * * *", "maintenance.yml": "30 17 * * *"}


def test_slot_deadlines():
    s = S.load_schedule()
    assert s.parse_slot("daily:2027-01-15").deadline_at == t("2027-01-19T06:45")
    assert s.parse_slot("maintenance:2027-01-15").deadline_at == t("2027-01-16T17:30")
    assert s.parse_slot("daily:2027-03-30").ex_rights
    assert not s.parse_slot("patch:2027-03-30").ex_rights
    for d in cal.sessions(date(2027, 1, 1), date(2027, 6, 30))[::7]:
        assert S.add_sessions(d, 2) == cal.shift(d, 2)
        assert S.add_sessions(d + timedelta(days=1), 2) == cal.shift(d + timedelta(days=1), 2)


@pytest.mark.parametrize("bad", ["", "daily", "daily:2027-13-01", "nope:2027-01-04", "monthly:2027-01-02"])
def test_invalid_slot(bad):
    with pytest.raises(PipelineError):
        S.load_schedule().parse_slot(bad)


def test_dispatch_contract():
    s = S.load_schedule()
    slot = s.parse_slot("daily:2027-01-04")
    assert s.dispatch_inputs(slot, t("2027-01-04T07:00")) == {
        "slot_id": "daily:2027-01-04", "run_date": "2027-01-04", "mode": "normal"}
    assert s.auto_mode(slot, t("2027-01-05T06:45")) == "recover"
    assert S.run_name(slot.slot_id) == "daily [daily:2027-01-04]"
    assert S.slot_id_from_title("daily [daily:2027-01-04]") == slot.slot_id
    assert S.slot_id_from_title("daily [daily:2027-01-04] (replay)") is None
    assert S.slot_id_from_title("manual") is None
    assert s.job_for_workflow("o/r/.github/workflows/daily.yml@refs/heads/main").id == "daily"


def test_is_latest_ignores_closed_days():
    s = S.load_schedule()
    fri = s.parse_slot("daily:2027-01-15")
    assert s.is_latest(fri, t("2027-01-17T12:00"))
    assert s.is_latest(fri, t("2027-01-18T06:44"))
    assert not s.is_latest(fri, t("2027-01-18T06:45"))


def test_dependency_and_price_attempt():
    s = S.parse_schedule({**raw(), "enabled_from": "2027-01-01"})
    dep = s.job("patch").depends_on[0]
    assert s.dependency_slot(s.parse_slot("patch:2027-02-01"), dep).slot_id == "monthly:2027-02-01"
    assert s.dependency_slot(s.parse_slot("patch:2027-02-10"), dep) is None
    x = s.parse_slot("daily:2027-03-30")
    assert s.morning_retry_at(x) == t("2027-03-30T23:00")
    assert s.price_attempt(x, 2, t("2027-03-30T10:00"), "normal") == "normal"
    assert s.price_attempt(x, 3, t("2027-03-30T23:00"), "normal") == "retry_late"
    assert s.price_attempt(x, 3, t("2027-03-31T10:00"), "recover") == "recover"


def test_cleanup_mode_is_explicit(monkeypatch):  # X16
    s = S.load_schedule()
    monkeypatch.setattr(S, "flag", lambda n: "apply")
    assert s.cleanup_dry_run("maintenance:2027-01-04") is False
    assert s.cleanup_dry_run("maintenance:2027-01-04", "dry_run") is True
    assert s.cleanup_dry_run(None) is True
    assert s.cleanup_dry_run(None, "apply") is False
    with pytest.raises(PipelineError):
        s.cleanup_dry_run(None, "yes")
    monkeypatch.setattr(S, "flag", lambda n: "dry_run")
    assert s.cleanup_dry_run("maintenance:2027-01-04") is True


@pytest.mark.parametrize("mutate", [
    lambda r: r["jobs"]["daily"].update(cron="45 6 * * 1-5"),
    lambda r: r["jobs"]["daily"].update(cron="47 6 * * *"),
    lambda r: r["jobs"]["daily"].update(grace_minutes=10),
    lambda r: r["jobs"]["daily"].update(deadline={}),
    lambda r: r["jobs"]["daily"].pop("timeout_minutes"),
    lambda r: r["jobs"]["monthly"].update(depends_on=[{"job": "daily", "wait_minutes": 5}]),
    lambda r: r["dispatch"].update(max_subrequests=60),
    lambda r: r["monitoring"].update(max_checks=3),
    lambda r: r.update(ref="dev"),
])
def test_invalid_schedule(mutate):
    r = raw()
    mutate(r)
    with pytest.raises(PipelineError):
        S.parse_schedule(r)


def test_generated_files_are_current(live_schedule, monkeypatch):  # F66
    s = S.parse_schedule(live_schedule)
    assert S.check(s) == []
    monkeypatch.setattr(S, "load_schedule", lambda: s)
    assert S.main(["check"]) == 0


def test_drift_in_generated_files(tmp_path):
    s = S.load_schedule()
    assert len(S.generate(s, tmp_path, date(2027, 6, 30))) == 3
    assert S.generate(s, tmp_path, date(2027, 6, 30)) == []
    assert S.check(s, tmp_path) == []
    (tmp_path / S.DOC_MD).write_text("stale", encoding="utf-8")
    assert S.check(s, tmp_path) == [S.DOC_MD]
    r = raw()
    r["jobs"]["daily"]["cron"] = "50 6 * * *"
    assert set(S.check(S.parse_schedule(r), tmp_path)) == {S.WORKER_JSON, S.HEALTHCHECKS_JSON, S.DOC_MD}


def test_healthchecks_cover_all_jobs():
    s = S.load_schedule()
    checks = {c["key"]: c for c in S.healthchecks_config(s)["checks"]}
    assert len(checks) <= 20
    for j in s.jobs.values():
        assert checks[j.id]["schedule"] == j.cron and f"{j.id}-degraded" in checks


def test_worker_matches_python(tmp_path, live_schedule):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    s = S.parse_schedule(live_schedule)
    times = [t("2027-01-01T02:00") + timedelta(hours=37 * i) for i in range(120)]
    src = (repo_root() / "workers/github-cron-dispatcher/src").as_uri()
    script = tmp_path / "cmp.mjs"
    script.write_text(f"""
import cfg from "{src}/schedule.generated.json" with {{ type: "json" }};
import {{ makeCalendar, openSlots, dependencySlot, dispatchInputs }} from "{src}/schedule.js";
const cal = makeCalendar(cfg.calendar);
const out = {json.dumps([x.timestamp() * 1000 for x in times])}.map((now) => openSlots(cfg, cal, now).map((s) => [
  s.id, s.deadline, s.exRights, dispatchInputs(cfg, s, now),
  s.job.depends_on.map((d) => dependencySlot(cfg, cal, s, d)?.id ?? null)]));
console.log(JSON.stringify(out));
""", encoding="utf-8")
    got = json.loads(subprocess.run([node, str(script)], capture_output=True, text=True, check=True).stdout)
    want = []
    for now in times:
        row = []
        for x in s.open_slots(now):
            deps = [s.dependency_slot(x, d) for d in s.job(x.job).depends_on]
            row.append([x.slot_id, x.deadline_at.timestamp() * 1000, x.ex_rights, s.dispatch_inputs(x, now),
                        [d.slot_id if d else None for d in deps]])
        want.append(row)
    assert got == want
