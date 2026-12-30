from __future__ import annotations

from datetime import datetime, timezone

import pytest

from stockradar.core.outcome import Outcome, PipelineError, judge
from stockradar.ops import healthchecks as H
from stockradar.ops import notify as N
from stockradar.ops.http import FakeHttp, Response, TransportError, json_response
from stockradar.ops.schedule import healthchecks_config, load_schedule

pytestmark = pytest.mark.unit

S = load_schedule()
SID = "daily:2027-01-13"
NOW = datetime(2027, 1, 13, 8, tzinfo=timezone.utc)
LATER = datetime(2027, 1, 14, 8, tzinfo=timezone.utc)
OK, DEG, FAIL = Outcome.of(), Outcome.of(["missing_days"]), Outcome.of(["preflight_failed"])
ENV = {"HEALTHCHECKS_DAILY_PING_URL": "https://ping.test/d", "HEALTHCHECKS_PING_KEY": "k"}


def plan(out, now=NOW, sid=SID, mode="normal", job="daily"):
    return [(p.check, p.signal) for p in N.plan_finish(S, job, sid, out, mode, now)]


def notifier(env=ENV, handler=lambda c: Response(200, b"OK")):
    return N.Notifier(env=env, http=FakeHttp(handler), sleep=lambda s: None)


def test_plan():
    assert plan(OK) == [("daily", "success"), ("daily-degraded", "success")]
    assert plan(DEG) == [("daily", "success"), ("daily-degraded", "fail")]
    assert plan(FAIL) == [("daily", "fail")]
    assert plan(Outcome.of(["market_closed"])) == [("daily", "success")]
    assert plan(OK, mode="replay") == []
    assert plan(Outcome.of(["slot_not_claimed"])) == []
    assert plan(FAIL, sid=None) == [("daily", "fail")]
    assert plan(FAIL, sid="garbage") == [("daily", "fail")]
    assert plan(OK, sid="monthly:2027-01-01", job="monthly")[0] == ("monthly", "success")


def test_late_stage_failure_and_empty_value():  # F54, F59
    assert plan(judge({"publish": True, "bundle": True},
                      {"publish": OK, "bundle": Outcome.of(["bundle_failed"])})) == [("daily", "fail")]
    assert plan(judge({"is_open": True}, {"is_open": None})) == [("daily", "fail")]


def test_recovery_does_not_touch_main_check():  # X26
    assert plan(OK, LATER, mode="recover") == [("recovery", "success")]
    assert plan(FAIL, LATER, mode="recover") == [("recovery", "fail")]
    assert N.plan_start(S, "daily", SID, "recover", LATER) == [N.Ping("recovery", "start")]


def test_delivery():
    n = notifier()
    assert N.notify_start("daily", SID, now=NOW, run_id=5, notifier=n).ok
    assert N.notify_finish("daily", SID, OK, mode="normal", now=NOW, run_id=5, notifier=n).ok
    N.notify_finish("daily", SID, None, mode="normal", now=NOW, notifier=n)
    calls = n._http.calls
    assert [c.url for c in calls] == ["https://ping.test/d/start", "https://ping.test/d",
                                      "https://hc-ping.com/k/stockradar-daily-degraded", "https://ping.test/d/fail"]
    assert calls[0].params["rid"] == calls[1].params["rid"]


def test_missing_and_errors_never_raise(caplog):
    n = notifier({"HEALTHCHECKS_DAILY_PING_URL": "https://ping.test/d"})
    r = N.notify_finish("daily", SID, DEG, mode="normal", now=NOW, notifier=n)
    assert r.ok and r.missing == [N.Ping("daily-degraded", "fail")] and "not configured" in caplog.text
    r = N.notify_finish("daily", SID, FAIL, mode="normal", now=NOW, notifier=notifier({}))
    assert not r.ok

    def boom(c):
        raise TransportError("x")

    for h in (boom, lambda c: Response(500), lambda c: Response(200, b"OK (not found)")):
        r = N.notify_finish("daily", SID, FAIL, mode="normal", now=NOW, notifier=notifier(handler=h))
        assert not r.ok and r.to_dict()["errors"] == ["daily:fail"]
    r = N.notify_check("fallback", OK, notifier=notifier(handler=lambda c: Response(404)))
    assert r.ok and r.missing


# ---- sync

class FakeApi:
    def __init__(self, checks=()):
        self.checks = [dict(c) for c in checks]
        self.writes = 0

    def __call__(self, c):
        assert c.headers["X-Api-Key"] == "api"
        if c.method == "GET":
            return json_response(200, {"checks": self.checks})
        self.writes += 1
        tail = c.url.rsplit("/", 1)[-1]
        body = {k: v for k, v in c.json.items() if k != "unique"}
        if tail:
            next(x for x in self.checks if x["uuid"] == tail).update(body)
        else:
            self.checks.append({**body, "uuid": f"u{len(self.checks)}", "status": "new"})
        return json_response(200, {})

    def api(self):
        return H.HealthchecksApi("api", "https://hc.test/api/v3", http=FakeHttp(self), sleep=lambda s: None)


def test_sync_and_drift():  # F55
    fake = FakeApi([{"uuid": "old", "name": "legacy", "slug": "legacy", "ping_url": "https://ping.test/d",
                     "timeout": 86400, "grace": 60, "channels": "c", "status": "up"}])
    api = fake.api()
    out = H.sync(api, env=ENV)
    assert out.detail["dry_run"] and fake.writes == 0 and out.reasons == ("config_drift",)
    assert H.sync(api, apply=True, env=ENV).status == "success"
    assert fake.checks[0]["slug"] == "stockradar-daily-indicators" and len(fake.checks) == 11
    assert H.check_drift(api, env=ENV).status == "success"
    fake.checks[0]["grace"] = 99999
    out = H.check_drift(api, env=ENV)
    assert out.reasons == ("config_drift",) and "grace" in out.detail["healthchecks_drift"][0]["fields"]


def test_drift_readonly_and_manual():
    desired = healthchecks_config(S)["checks"]
    actual = [{k: v for k, v in d.items() if k not in ("key", "url_env")} for d in desired]
    assert H.diff_checks(desired, actual, ENV) == []
    actual[0]["status"] = "paused"
    actual.append({"slug": "extra", "tags": "stockradar"})
    assert [c.action for c in H.diff_checks(desired, actual, ENV)] == ["drift", "unmanaged"]
    actual[1]["grace"] = 1
    fake = FakeApi(actual)
    with pytest.raises(PipelineError):
        H.sync(fake.api(), apply=True, env={})
    assert fake.writes == 0


def test_no_api_key():
    assert H.check_drift(env={}).reasons == ("check_skipped",)
    with pytest.raises(PipelineError):
        H.sync(env={})
