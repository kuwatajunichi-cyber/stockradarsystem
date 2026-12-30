"""workflow の条件式を実際に評価し、取消・時間切れ・強制終了・準備失敗を模擬する。"""
from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest

from stockradar.core.codec import gz
from stockradar.ops import slots
from stockradar.pipeline import cli, daily, jobs, maintenance, regenerate, runner
from stockradar.pipeline.context import BUNDLE, SNAPSHOT
from tests.fixtures.adr006.pipeline import workflow as sim
from tests.fixtures.adr006.pipeline import world as w

pytestmark = pytest.mark.job_integration

SLOT = f"daily:{w.D1}"
GIVEN = {"slot_id": SLOT, "run_date": str(w.D1), "mode": "normal"}


class Killed(BaseException):
    """SIGKILL の代わり。"""


def kill(*a, **k):
    raise Killed()


def hook(monkeypatch, obj, name, before=None, after=None):
    real = getattr(obj, name)

    def wrapped(*a, **k):
        if before:
            before()
        res = real(*a, **k)
        if after:
            after()
        return res

    monkeypatch.setattr(obj, name, wrapped)


class Sim:
    def __init__(self, tmp, W=None, **kw):
        self.tmp, self.W = tmp, W or w.World()
        self.c = w.Cli(self.W, tmp, **kw)
        self.results: dict[str, tuple[int, dict]] = {}
        self.pings: list[str] = []

    def cancel(self):
        self.c.ctl.request()

    def expire(self, minutes):
        self.c.timer.advance(minutes * 60)

    def go(self, name="daily.yml", given=GIVEN, *, setup="success", main=None, cancelled=False, cancel_before=None):
        """main は本処理の代わり。cancelled は本処理の最中に利用者が取り消した場合。"""
        job = sim.Job(name, given)

        def handler(sid, step, env):
            if cancel_before == sid:
                return "cancelled"
            if sid == "setup":
                return setup
            cmd = sim.command(step)
            if cmd:
                try:
                    res = main() if sid == "run" and main else self.c(*sim.argv(cmd, env))
                except Killed:
                    return "cancelled" if cancelled else "failure"
                self.results[sid] = res
                if sid == "run" and cancelled:
                    return "cancelled"
                return "success" if res[0] == 0 else "failure"
            run = step.get("run", "")
            m = re.fullmatch(r'echo "(\w+)=(\w+)" >> "\$GITHUB_ENV"', run)
            if m:
                job.env[m[1]] = m[2]
            elif "curl" in run:
                self.pings.append("fail")
            elif not step.get("uses", "").startswith("actions/checkout"):
                raise sim.Unknown(f"unknown step {sid}")
            return "success"

        return job.run(handler)

    def run_row(self):
        return list(self.W.store.runs.values())[-1]

    def journal(self):
        (f,) = self.tmp.glob("stockradar-*.json")
        return f

    def assert_closed(self, reason, slot=SLOT):
        assert self.run_row()["reasons"] == [reason]
        s = slots.get_slot(self.W.store, slot)
        assert s.status == "failed" and s.reason_codes == (reason,)
        job = slot.split(":")[0]
        assert self.c.pings.sent == [f"{job}:start", f"{job}:fail"]


# ---------------------------------------------------------------- 評価器

CTX = {"success()": False, "failure()": True, "cancelled()": False, "always()": True, "inputs.a": "x"}


@pytest.mark.parametrize("expr,want", [
    (None, False), ("inputs.a == 'x'", False), ("failure() && inputs.a == 'X'", True),
    ("${{ !cancelled() && (always() || failure()) }}", True), ("cancelled() || inputs.a != 'x'", False),
])
def test_evaluator(expr, want):
    assert sim.evaluate(expr, CTX) is want


@pytest.mark.parametrize("expr", ["contains(inputs.a, 'x')", "always() || github.ref == 'x'", "steps.nope.outcome",
                                  "always() &&", "1 < 2"])
def test_evaluator_rejects_unknown(expr):
    with pytest.raises(sim.Unknown):
        sim.evaluate(expr, CTX)


# ---------------------------------------------------------------- 取消

def test_success_skips_close(tmp_path):
    s = Sim(tmp_path)
    job = s.go()
    assert job.ran[1:] == ["setup", "run"]
    assert json.loads(s.journal().read_text(encoding="utf-8"))["phase"] == "closed"


@pytest.mark.parametrize("where", ["start", "prepare", "events", "finalize", "bundle"])
def test_cancel_in_each_stage(tmp_path, monkeypatch, where):
    s = Sim(tmp_path)
    d, seen = s.W.deps, []

    def stop():
        seen.append(list(s.W.store.writes))
        s.cancel()

    target = {"start": (cli.preflight, "check"), "prepare": (d.prices, "update_prices"),
              "events": (d.events, "enrich"), "finalize": (d.engine, "build_snapshot_parts"),
              "bundle": (d.engine, "build_bundle_parts")}[where]
    with monkeypatch.context() as m:
        hook(m, *target, before=stop)
        job = s.go(cancelled=True)
    code, out = s.results["run"]
    assert code == 2 and out["reasons"] == ["cancelled"]
    assert s.W.store.writes == seen[0] and not s.pings
    assert job.outcome["close"] == "success" and s.results["close"][1]["detail"] == {"closed": False}
    s.assert_closed("cancelled")
    kept = s.W.store.get("daily_input", str(w.D1))
    assert (kept is not None) == (where in ("finalize", "bundle"))
    if where == "finalize":
        assert not any(x.files for x in s.W.mirrors.values())
    s.c.next_run()
    s.go(given={**GIVEN, "mode": "recover"})
    assert s.results["run"][0] == 0
    inp = s.W.store.get("daily_input", str(w.D1))
    assert kept is None or inp.id == kept.id
    assert s.W.gen(w.D1, BUNDLE).input_id == inp.id


def test_cancel_inside_commit_finishes_that_commit(tmp_path, monkeypatch):
    s = Sim(tmp_path)
    real = s.W.store.put

    def put(kind, *a, **k):
        if kind == "daily_input":
            s.cancel()
        return real(kind, *a, **k)

    monkeypatch.setattr(s.W.store, "put", put)
    s.go(cancelled=True)
    assert s.W.store.get("daily_input", str(w.D1)) and s.W.gen(w.D1, SNAPSHOT) is None
    s.assert_closed("cancelled")


def test_cancel_while_claiming_releases_slot(tmp_path, monkeypatch):
    s = Sim(tmp_path)
    hook(monkeypatch, slots, "claim", after=s.cancel)
    s.go(cancelled=True)
    assert slots.get_slot(s.W.store, SLOT).reason_codes == ("cancelled",)
    assert s.c.pings.sent == ["daily:fail"] and not s.W.store.runs


def test_swallowed_cancel_does_not_fall_back(tmp_path, monkeypatch):
    s = Sim(tmp_path)
    real = s.W.deps.events.enrich

    def enrich(*a, **k):
        with pytest.raises(BaseException):  # noqa: B017  握りつぶすライブラリの代わり
            s.cancel()
        return real(*a, **k)

    monkeypatch.setattr(s.W.deps.events, "enrich", enrich)
    s.go(cancelled=True)
    assert s.W.store.get("daily_input", str(w.D1)) is None and s.W.store.get("event_cache", "current") is None
    s.assert_closed("cancelled")


def test_cancel_after_decision_keeps_outcome(tmp_path, monkeypatch):
    s = Sim(tmp_path)
    hook(monkeypatch, runner, "finish", before=s.cancel)
    s.go(cancelled=True)
    assert s.results["run"] == (0, s.results["run"][1]) and s.results["run"][1]["reasons"] == ["ok"]
    assert slots.get_slot(s.W.store, SLOT).status == "success" and "daily:fail" not in s.c.pings.sent


# ---------------------------------------------------------------- 期限

@pytest.mark.parametrize("where,minutes", [("prepare", 55), ("finalize", 25)])
def test_internal_timeout(tmp_path, monkeypatch, where, minutes):
    s = Sim(tmp_path)
    target = (s.W.deps.prices, "update_prices") if where == "prepare" else (s.W.deps.engine, "build_snapshot_parts")
    hook(monkeypatch, *target, before=lambda: s.expire(minutes))
    s.go()
    code, out = s.results["run"]
    assert code == 2 and out["reasons"] == ["timeout"] and out["detail"]["deadline"] == where
    s.assert_closed("timeout")


def test_events_timeout_falls_back(tmp_path, monkeypatch):
    s = Sim(tmp_path)
    hook(monkeypatch, s.W.deps.events, "enrich", before=lambda: s.expire(25))
    s.go()
    code, out = s.results["run"]
    assert code == 0 and out["reasons"] == ["events_job_failed"]
    assert slots.get_slot(s.W.store, SLOT).status == "degraded"


# ---------------------------------------------------------------- 強制終了

@pytest.mark.parametrize("cancelled,after,reason", [(True, 5, "cancelled"), (False, 110, "timeout"),
                                                    (False, 5, "internal_error")])
def test_hard_kill(tmp_path, monkeypatch, cancelled, after, reason):
    s = Sim(tmp_path)

    def die():
        s.W.now += timedelta(minutes=after)
        kill()

    hook(monkeypatch, daily, "finalize", before=die)
    s.go(cancelled=cancelled)
    assert s.results["close"][0] == 0 and s.results["close"][1]["detail"]["closed"]
    s.assert_closed(reason)
    code, out = s.c("close", "daily", "--cancelled=true")  # 2 回目は何もしない
    assert code == 0 and not out["detail"]["closed"]
    s.assert_closed(reason)


def test_kill_after_decision_records_decided_outcome(tmp_path, monkeypatch):
    s = Sim(tmp_path)
    real, calls = runner.finish, []

    def finish(*a, **k):
        calls.append(1)
        return kill() if len(calls) == 1 else real(*a, **k)

    monkeypatch.setattr(runner, "finish", finish)
    s.go(cancelled=True)
    assert s.run_row()["reasons"] == ["ok"] and slots.get_slot(s.W.store, SLOT).status == "success"


@pytest.mark.parametrize("lose", ["delete", "corrupt"])
def test_missing_state_recovers_from_store(tmp_path, monkeypatch, lose):
    s = Sim(tmp_path)

    def die():
        s.journal().unlink() if lose == "delete" else s.journal().write_text("{")
        kill()

    hook(monkeypatch, daily, "run_daily", before=die)
    s.go(cancelled=True)
    s.assert_closed("cancelled")


def test_kill_between_claim_and_state_write(tmp_path, monkeypatch):
    s = Sim(tmp_path)
    hook(monkeypatch, slots, "claim", after=kill)
    s.go()
    assert slots.get_slot(s.W.store, SLOT).status == "failed" and s.c.pings.sent == ["daily:fail"]


def test_duplicate_is_silent(tmp_path, monkeypatch):
    s = Sim(tmp_path)
    s.go()
    s.c.pings.sent.clear()
    s.c.next_run()
    s.go(cancelled=True)
    s.c.next_run()
    s.go(main=kill, cancelled=True)  # 状態ファイルがない重複実行
    s.c.next_run()
    hook(monkeypatch, runner, "finish", before=kill)
    s.go(cancelled=True)
    assert not s.c.pings.sent and not s.pings and len(s.W.store.runs) == 1


def test_cancelled_duplicate_waiting(tmp_path, monkeypatch):
    s = Sim(tmp_path)
    slots.claim(s.W.store, SLOT, workflow="daily.yml", github_run_id=9, attempt=1, ref="main", now=s.W.now)
    monkeypatch.setitem(runner.begin.__kwdefaults__, "wait", lambda *a: s.cancel())
    s.go(cancelled=True)
    assert s.results["run"][1]["reasons"] == ["cancelled"] and not s.c.pings.sent
    assert slots.get_slot(s.W.store, SLOT).github_run_id == 9


# ---------------------------------------------------------------- 準備の失敗

@pytest.mark.parametrize("job", list(cli.WORKFLOWS))
def test_setup_failure_notifies(tmp_path, job):
    s = Sim(tmp_path)
    res = s.go(cli.WORKFLOWS[job], {}, setup="failure")
    assert s.pings == ["fail"] and "run" not in res.ran and "close" not in res.ran
    s.pings.clear()
    s.go(cli.WORKFLOWS[job], {"mode": "replay"}, setup="failure")
    assert not s.pings


def test_main_step_never_started(tmp_path):
    s = Sim(tmp_path)
    s.go(cancel_before="run")
    assert s.results["close"][1]["detail"]["recorded"]["reasons"] == ["cancelled"]
    assert s.c.pings.sent == ["daily:fail"]


def test_close_failure_falls_back_to_curl(tmp_path, monkeypatch):
    s = Sim(tmp_path)
    hook(monkeypatch, daily, "run_daily", before=kill)
    s.W.store.fail_on.add("finish_run")
    s.go()
    assert s.results["close"][0] == 2 and s.pings == ["fail"]
    assert slots.get_slot(s.W.store, SLOT).status == "failed"


def test_cancelled_replay_is_recorded_silently(tmp_path, monkeypatch):
    s = Sim(tmp_path)
    hook(monkeypatch, s.W.deps, "render", before=s.cancel)
    s.go(given={"run_date": str(w.D1), "mode": "replay"}, cancelled=True)
    assert s.run_row()["reasons"] == ["cancelled"] and not s.c.pings.sent
    names = [o.slot.split("/")[-1] for o in s.W.store.list("run_artifact")]
    assert "input" in names and "xlsx" not in names


# ---------------------------------------------------------------- 他のジョブ

OTHERS = [("patch", jobs, "run_patch", 13), ("monthly", jobs, "run_monthly", 135),
          ("maintenance", maintenance, "run_maintenance", 75)]


@pytest.mark.parametrize("job,mod,fn,minutes", OTHERS)
@pytest.mark.parametrize("how", ["cancel", "timeout", "kill"])
def test_other_scheduled_jobs(tmp_path, monkeypatch, job, mod, fn, minutes, how):
    s = Sim(tmp_path)
    day = w.D1.replace(day=1) if job == "monthly" else w.D1
    s.W.go(day, 18)
    act = {"cancel": s.cancel, "timeout": lambda: s.expire(minutes), "kill": kill}[how]
    monkeypatch.setattr(mod, fn, lambda *a, **k: act())
    slot = f"{job}:{day}"
    s.go(cli.WORKFLOWS[job], {"slot_id": slot, "mode": "normal"}, cancelled=how == "cancel")
    s.assert_closed({"cancel": "cancelled", "timeout": "timeout", "kill": "internal_error"}[how], slot)


def test_maintenance_cancel_stops_later_tasks(tmp_path, monkeypatch):
    W = w.World()
    W.go(w.D1, 18)
    s = Sim(tmp_path, W, **w.ops_kw(W))
    later = []
    hook(monkeypatch, slots, "mark_missed", after=s.cancel)
    monkeypatch.setattr(maintenance.checks, "record_projection_quality", lambda d: later.append(1))
    s.go("maintenance.yml", {"only": "missed_slots,history_quality"}, cancelled=True)
    assert s.run_row()["reasons"] == ["cancelled"] and not s.c.pings.sent and not later


@pytest.mark.parametrize("name,fn,given", [("regenerate.yml", "regenerate", {"apply": "true"}),
                                           ("derived_backfill.yml", "backfill", {"set_id": "x", "apply": "true"})])
@pytest.mark.parametrize("how", ["cancel", "kill"])
def test_manual_jobs(tmp_path, monkeypatch, name, fn, given, how):
    s = Sim(tmp_path)
    s.W.go(w.D1, 12)
    s.W.store.put("legacy_input", str(w.BUILT), gz(w.legacy_csv(w.BUILT)))
    monkeypatch.setattr(regenerate, "backfill_days", lambda *a: [w.BUILT])

    def body(d, *a, **k):
        (s.cancel if how == "cancel" else kill)()

    monkeypatch.setattr(regenerate, fn, body)
    s.go(name, given, cancelled=how == "cancel")
    assert s.run_row()["reasons"] == ["cancelled" if how == "cancel" else "internal_error"]
    assert not s.c.pings.sent
