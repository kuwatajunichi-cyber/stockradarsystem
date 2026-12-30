from __future__ import annotations

from datetime import date

import pytest

from stockradar.core import bundle_codec
from stockradar.core.codec import gunz
from stockradar.core.outcome import Outcome
from stockradar.events.fake import DisabledSource, FakeSource
from stockradar.events.model import FetchStatus
from stockradar.pipeline import daily
from stockradar.pipeline.context import BUNDLE, SNAPSHOT, aggregate, unpack_json
from stockradar.pipeline.render import render_xlsx
from tests.fixtures.adr006.pipeline import world as w

pytestmark = pytest.mark.job_integration


def complete(W, day):
    inp = W.store.get("daily_input", str(day))
    assert inp is not None
    for p in (SNAPSHOT, BUNDLE):
        assert W.gen(day, p).input_id == inp.id
    for k in ("published_csv", "published_xlsx"):
        o = W.store.get(k, str(day))
        assert o.meta["input_id"] == inp.id and all(W.store.mirrors(o.id).values())
    assert W.store.get("quality", str(day)).meta["input_sha256"] == inp.sha256
    return inp


def test_year_crossing_and_order():
    W = w.World(w.D0)
    n = len(W.shared_writes())
    assert daily.run_daily(W.deps, w.D0, "normal").reasons == ("ok",)
    inp = complete(W, w.D0)
    kinds = [x.split(":")[0] for x in W.shared_writes()[n:]]
    assert kinds.index("quality") < kinds.index("daily_input") < kinds.index(SNAPSHOT) < kinds.index("published_csv")
    assert len(W.gen(w.D0, SNAPSHOT).objects) == 2
    assert not W.store.pins
    assert W.frame(w.D0).set_index("code").loc[w.SPIKE, "event_status"] == "found"
    b = bundle_codec.unpack(W.store.read_part(W.gen(w.D0, BUNDLE), "web_asof_bundle", "topix"))
    assert b["input"]["id"] == inp.id and "event_coverage" in b and "market_context" in b
    q = unpack_json(W.store.read(W.store.get("quality", str(w.D0))))
    assert q["input_fingerprint"] == inp.meta["input_fingerprint"] and "excluded" in q
    assert daily.run_daily(W.go(w.D1), w.D1, "normal").reasons == ("ok",)
    complete(W, w.D1)


def test_rerun_is_noop():
    W = w.World()
    daily.run_daily(W.deps, w.D1, "normal")
    before = list(W.shared_writes())
    W.deps.provider.calls.clear()
    assert daily.run_daily(W.again(), w.D1, "normal").reasons == ("ok",)
    assert W.shared_writes() == before and not W.deps.provider.calls


@pytest.mark.parametrize("fault,code", [(f"gen:{SNAPSHOT}", "snapshot_failed"), (f"gen:{BUNDLE}", "bundle_failed"),
                                        ("put:published_xlsx", "publish_failed")])
def test_partial_failure_resumes(fault, code):
    W = w.World()
    W.store.fail_on.add(fault)
    out = daily.run_daily(W.deps, w.D1, "normal")
    assert out.failed and code in out.reasons
    assert W.store.pins  # 揃うまで価格ストアを保護する
    inp = W.store.get("daily_input", str(w.D1))
    kept = {p: W.gen(w.D1, p) for p in (SNAPSHOT, BUNDLE)}
    W.store.fail_on.clear()
    assert daily.run_daily(W.again(), w.D1, "recover").reasons == ("ok",)
    assert complete(W, w.D1).id == inp.id
    for p, g in kept.items():
        assert g is None or W.gen(w.D1, p).id == g.id


def test_recover_past_day():
    W = w.World(w.D2)
    daily.run_daily(W.deps, w.D2, "normal")
    later = complete(W, w.D2)
    assert not daily.run_daily(W.again(), w.D1, "recover").failed
    complete(W, w.D1)
    assert W.store.get("daily_input", str(w.D2)).id == later.id


def test_replay_writes_only_run_artifacts():
    W = w.World()
    before = list(W.shared_writes())
    out = daily.run_daily(W.deps, w.D1, "replay")
    assert "replay_only" in out.reasons and not out.failed
    assert W.shared_writes() == before and not W.store.pins
    assert W.store.get("run_artifact", "t-1/xlsx") and not any(m.files for m in W.mirrors.values())


def test_closed_day_and_orphan_outputs():
    W = w.World()
    assert daily.run_daily(W.deps, date(2027, 1, 1), "normal").reasons == ("market_closed",)
    W.store.put("legacy_input", str(w.D0), b"x")
    assert daily.run_daily(W.deps, w.D0, "recover").reasons == ("invalid_request",)


def test_stages_called_one_by_one_match_run_daily():
    a, b = w.World(w.D0), w.World(w.D0)
    daily.run_daily(a.deps, w.D0, "normal")
    prep = daily.prepare(b.deps, w.D0, "normal")
    ev = daily.run_events(b.deps, prep)
    b.deps.cache = {}
    assert daily.finalize(b.deps, prep, ev).reasons == ("ok",)
    assert complete(a, w.D0).sha256 == complete(b, w.D0).sha256


def test_events_storage_error_is_not_a_fallback():
    W = w.World(w.D0)
    W.store.fail_on.add("put:event_cache")
    out = daily.run_daily(W.deps, w.D0, "normal")
    assert out.reasons == ("storage_error",) and W.store.get("daily_input", str(w.D0)) is None


def test_events_crash_falls_back(monkeypatch):
    W = w.World(w.D0)
    monkeypatch.setattr(W.deps.events, "enrich", lambda *a, **k: 1 / 0)
    out = daily.run_daily(W.deps, w.D0, "normal")
    assert out.status == "degraded" and "events_job_failed" in out.reasons
    complete(W, w.D0)
    assert "ZeroDivisionError" in out.detail["stages"]["events"]["detail"]["events_failure"]
    assert W.frame(w.D0).set_index("code").loc[w.SPIKE, "event_status"] == "unavailable"
    # 再開しても縮退は消えない
    assert "events_job_failed" in daily.run_daily(W.again(), w.D0, "normal").reasons


@pytest.mark.parametrize("sources,status,row", [
    ([FakeSource("tdnet"), FakeSource("kabutan")], "success", "none"),
    ([FakeSource("tdnet", status="failed"), FakeSource("kabutan", status="blocked")], "degraded", "unavailable"),
    ([DisabledSource("tdnet"), DisabledSource("kabutan")], "success", "not_collected"),
])
def test_event_variants_still_publish(sources, status, row):
    W = w.World(w.D0)
    W.deps.sources = sources
    assert daily.run_daily(W.deps, w.D0, "normal").status == status
    complete(W, w.D0)
    assert W.frame(w.D0).set_index("code").loc[w.SPIKE, "event_status"] == row


def test_zero_event_targets_still_publish():
    day = w.END
    W = w.World(day)
    W.tdnet.status = FetchStatus.BLOCKED
    assert daily.run_daily(W.deps, day, "normal").status == "success"
    complete(W, day)
    assert set(W.frame(day)["event_status"]) == {"not_target"}


def test_real_xlsx_with_blocked_source():
    W = w.World(w.D0)
    W.kabutan.status = FetchStatus.BLOCKED
    W.deps.render = render_xlsx
    out = daily.run_daily(W.deps, w.D0, "normal")
    assert "events_blocked" in out.reasons and not out.failed
    inp = complete(W, w.D0)
    assert W.store.read(W.store.get("published_csv", str(w.D0))) == gunz(W.store.read(inp))


def test_mirrors():
    W = w.World()
    for m in W.mirrors.values():
        m.fail_put = True
    assert "mirrors_all_failed" in daily.run_daily(W.deps, w.D1, "normal").reasons
    assert W.gen(w.D1, BUNDLE)  # 他の成果物は作る
    for t, m in W.mirrors.items():
        m.fail_put = t == "drive"
    assert daily.run_daily(W.again(), w.D1, "normal").reasons == ("mirror_drive_failed",)


def test_price_failure_writes_nothing_shared():
    W = w.World()
    W.deps.provider = w.provider(w.D1, errors=["1475.T", "^N225"])
    before = list(W.shared_writes())
    assert daily.run_daily(W.deps, w.D1, "normal").failed
    assert W.shared_writes() == before


def test_corrupt_store_stops():
    W = w.World()
    cur = W.store.get("price_store", "current")
    W.store.put("price_store", "current", b"broken", expected=cur.sha256)
    assert daily.run_daily(W.deps, w.D1, "normal").reasons == ("price_store_corrupt",)


def test_aggregate():
    ok, idle = Outcome.of(), Outcome.of(["check_skipped"])
    assert aggregate({"a": ok, "b": idle}).reasons == ("ok",)
    assert aggregate({"a": idle}).reasons == ("check_skipped",)
    assert aggregate({"a": ok}, ("a", "b")).reasons == ("unexpected_skip",)


def test_weekly_long_hold_notice(monkeypatch):
    W = w.World()
    real = W.deps.prices.update_prices

    def upd(*a, **k):
        r = real(*a, **k)
        r.outcome = Outcome.of(r.outcome.reasons, notices=["long_hold_weekly"])
        return r

    monkeypatch.setattr(W.deps.prices, "update_prices", upd)
    assert daily.run_daily(W.deps, w.D1, "normal").reasons == ("price_long_hold_weekly",)
