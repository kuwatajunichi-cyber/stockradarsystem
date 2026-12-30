"""隔離の遷移、取得状態、除外判定、分割遅延の特例（F07, F08, F09, F11, X7）。"""
from __future__ import annotations

from datetime import date

import pytest

from stockradar.core import calendar as cal
from stockradar.core.outcome import PipelineError
from stockradar.prices import api
from stockradar.prices.config import load_settings, to_day
from stockradar.prices.policy import decide, parse_approval
from tests.fixtures.adr006.prices import synth as s

pytestmark = pytest.mark.unit
D = s.DAYS
CFG = load_settings()


def _one(k):
    df = s.jump(s.bars(60), 30, k)
    p = s.provider({"1000": df})
    return df, p, s.build(["1000"], p, D[29]).store


def test_x7_moderate_auto_release():
    _, p, st = _one(0.7)
    r = s.update(st, ["1000"], D[30], p)
    assert r.excluded == {"1000": "quarantined"}
    r = s.update(r.store, ["1000"], D[39], p)
    assert r.excluded == {"1000": "quarantined"}
    r = s.update(r.store, ["1000"], D[40], p)
    assert not r.excluded and "price_quarantine_released" in r.outcome.reasons
    assert r.report["notices"][0]["type"] == "quarantine_auto_released"
    assert r.store.flags()["1000"][0]["kind"] == "quarantine_auto_released"
    r = s.update(r.store, ["1000"], D[41], p, config=s.cfg(ingest={"rotation_days": 1}))
    assert not r.excluded and r.outcome.reasons == ("ok",)


def test_moderate_change_restarts_clock():
    df, p, st = _one(0.7)
    r = s.update(st, ["1000"], D[30], p)
    p.set("1000", s.jump(df, 30, 1.3 / 0.7))
    r = s.update(r.store, ["1000"], D[35], p)
    assert s.update(r.store, ["1000"], D[40], p).excluded == {"1000": "quarantined"}
    assert not s.update(r.store, ["1000"], D[45], p).excluded


def test_x7_large_moves_to_long_hold_with_weekly_notice():
    _, p, st = _one(0.5)
    r = s.update(st, ["1000"], D[30], p)
    r = s.update(r.store, ["1000"], D[40], p)
    assert r.excluded == {"1000": "long_hold"} and r.outcome.status == "success"
    assert r.report["decision"]["counted"] == 0
    assert [n["type"] for n in r.report["notices"]] == ["long_hold_weekly"]
    assert r.outcome.detail["notices"] == ["long_hold_weekly"]
    seen = []
    for i in range(41, 52):
        r = s.update(r.store, ["1000"], D[i], p)
        seen += [D[i].isocalendar()[:2] for n in r.report["notices"]]
    assert seen and len(seen) == len(set(seen)) and D[40].isocalendar()[:2] not in seen


@pytest.mark.parametrize("n,status", [(5, "success"), (6, "degraded")])
def test_long_hold_threshold(n, status):
    raw = {str(1000 + i): s.jump(s.bars(50), 30, 0.5) for i in range(n)}
    raw["2000"] = s.bars(50)
    p = s.provider(raw)
    st = s.build(raw, p, D[29]).store
    r = s.update(st, raw, D[30], p)
    r = s.update(r.store, raw, D[40], p)
    assert len(r.report["long_hold"]) == n and r.outcome.status == status


@pytest.mark.parametrize("ov,state", [
    ({"type": "accept", "date": D[30]}, "accepted"),
    ({"type": "set_split", "date": D[30], "value": 2}, "released"),
    ({"type": "hold", "date": D[30]}, "long_hold"),
])
def test_operator_decisions(ov, state):
    _, p, st = _one(0.5)
    r = s.update(st, ["1000"], D[30], p)
    entry = {"code": "1000", "note": "確認済み", **ov}
    r2 = s.update(r.store, ["1000"], D[31], p, overrides=[entry])
    assert r2.store.quarantines()[0]["state"] == state
    if state == "long_hold":
        assert r2.excluded == {"1000": "long_hold"}
        r3 = s.update(r2.store, ["1000"], D[32], p)
        assert r3.excluded == {"1000": "quarantined"}
    else:
        assert not r2.excluded and "1000" in r2.store.load_series(["1000"], D[31])
    bad = s.update(r.store, ["1000"], D[31], p, overrides=[{**entry, "note": ""}])
    assert bad.outcome.reasons == ("preflight_failed",)


def _universe(n=12, bars=40):
    raw = {str(1000 + i): s.bars(bars) for i in range(n)}
    p = s.provider(raw)
    return raw, p, s.build(raw, p, D[30]).store


def _drop(raw, codes, i):
    return {c: (df.drop(df.index[i]) if c in codes else df) for c, df in raw.items()}


def _cut(raw, codes):
    return {c: (df.iloc[:-1] if c in codes else df) for c, df in raw.items()}


def test_f07_five_failure_modes_keep_reasons():
    days = cal.sessions(date(2025, 6, 2), date(2026, 12, 30))[:320]
    cfg = s.cfg(history={"initial_start": days[0].isoformat()})
    raw = {"1000": s.bars(days=days[60:]), "1001": s.bars(days=days[60:]), "1002": s.bars(days=days[20:]),
           "1003": s.bars(days=days[20:]), "1004": s.bars(days=days), "1005": s.bars(days=days)}
    p = s.provider(raw)
    st = s.build([c for c in raw if c != "1004"], p, days[318], config=cfg).store
    p2 = s.provider(_cut(raw, {"1000", "1002"}), errors=["1001", "1003", "1004"])
    waits = []
    r = s.update(st, raw, days[319], p2, config=cfg, sleep=waits.append)
    assert len(waits) == 2
    got = {c: (v["fetch_outcome"], v["freshness"], v["history"], v["attempts"], r.excluded.get(c))
           for c, v in r.report["status"].items()}
    assert got == {
        "1000": ("no_new_data", "missing_run_date", "short", 3, "missing_bar"),
        "1001": ("error", "missing_run_date", "short", 3, "fetch_error"),
        "1002": ("no_new_data", "missing_run_date", "sufficient", 3, "missing_bar"),
        "1003": ("error", "missing_run_date", "sufficient", 3, "fetch_error"),
        "1004": ("error", "absent", "short", 3, "fetch_error"),
        "1005": ("ok", "current", "sufficient", 1, None),
    }
    assert set(r.outcome.reasons) == {"price_exclusions", "price_fetch_error"}


def test_f08_short_history_missing_today():
    days = cal.sessions(date(2025, 6, 2), date(2026, 12, 30))[:300]
    cfg = s.cfg(history={"initial_start": days[0].isoformat()})
    raw = {"1000": s.bars(days=days[39:]), "1001": s.bars(days=days)}
    raw["1001"].iloc[-1, 4] = 0  # 出来高 0 の足は計算に含める
    p = s.provider(raw)
    st = s.build(raw, p, days[298], config=cfg).store
    r = s.update(st, raw, days[299], s.provider(_cut(raw, {"1000"})), config=cfg)
    assert r.report["status"]["1000"]["bars"] == 260
    assert r.excluded == {"1000": "missing_bar"} and r.outcome.status == "success"


def test_transient_error_recovers_on_retry():
    raw, p, st = _universe(3)
    p.errors = {"1000.T": 1}
    r = s.update(st, raw, D[31], p)
    assert not r.excluded and r.report["status"]["1000"]["attempts"] == 2


@pytest.mark.parametrize("n,status", [(2, "success"), (3, "degraded"), (9, "degraded"), (10, "failed")])
def test_f09_thresholds(n, status):
    raw, _, st = _universe()
    r = s.update(st, raw, D[31], s.provider(_drop(raw, set(list(raw)[:n]), 31)))
    assert len(r.excluded) == n and r.outcome.status == status
    if status == "failed":
        assert r.outcome.reasons == ("price_exclusions_exceeded",) and r.store is st


def test_single_fetch_error_degrades_and_provider_crash():
    raw, p, st = _universe(3)
    p.errors = {"1000.T": None}
    assert s.update(st, raw, D[31], p).outcome.reasons == ("price_fetch_error",)

    class Crash:
        def fetch(self, symbols, start):
            raise ConnectionError("down")
    r = api.update_prices(st, list(raw), D[31], Crash(), now=s.evening(D[31]), sleep=lambda _: None, config=s.CFG,
                          overrides=[])
    assert set(r.excluded.values()) == {"fetch_error"}


def test_repeated_exclusion_notice():
    raw, _, st = _universe(2)
    p = s.provider({"1000": raw["1000"].iloc[:31], "1001": raw["1001"]})
    r = s.walk(st, raw, p, 31, 34)
    assert r.outcome.reasons == ("ok",)
    r = s.update(r.store, raw, D[35], p)
    assert r.outcome.reasons == ("price_repeated_exclusion",)


def test_f11_late_classification_and_retry_skip():
    raw, _, st = _universe(3, 50)
    raw["1000"].iloc[[31, 33], 4] = 0
    full = s.provider(raw)
    r = s.update(st, raw, D[31], s.provider(_drop(raw, {"1000", "1001"}, 31)))
    r = s.update(r.store, raw, D[32], full)
    assert {(x["code"], x["kind"]) for x in r.report["late"]} == {("1000", "late_no_trade"), ("1001", "late_arrival")}
    assert {e["late"] for e in r.store.exclusions()} == {"late_no_trade", "late_arrival"}
    r = s.update(r.store, raw, D[33], s.provider(_drop(raw, {"1000"}, 33)))
    assert r.report["status"]["1000"]["attempts"] == 3
    r = s.update(r.store, raw, D[34], full)
    r = s.update(r.store, raw, D[35], s.provider(_drop(raw, {"1000", "1001"}, 35)))
    assert r.report["status"]["1000"]["retry_skipped"] and r.report["status"]["1000"]["attempts"] == 1
    assert r.report["status"]["1001"]["attempts"] == 3


EX = date(2026, 9, 29)


def _decide(n_big, n_other=0, core=1000, attempt="normal", day=EX, run=None, today=None, approval=None):
    big = {f"b{i}": to_day(day) for i in range(n_big)}
    counted = {**{c: "quarantined" for c in big}, **{f"o{i}": "missing_bar" for i in range(n_other)}}
    run = run or day
    return decide(counted, big, 0, core, to_day(run), to_day(today or run), attempt, approval, CFG)


def test_split_delay_policy():
    assert _decide(20).reasons == ["price_split_delay_suspected"]
    assert _decide(20, day=date(2026, 9, 28)).reasons == ["price_exclusions_exceeded"]
    assert _decide(20, 10).reasons == ["price_exclusions_exceeded"]
    nxt = cal.shift(EX, 1)
    for kw in ({"attempt": "retry_late"}, {"attempt": "recover"}, {"today": nxt}, {"run": nxt}):
        d = _decide(40, 9, **kw)
        assert len(d.exempt) == 40 and d.reasons == ["price_split_delay_exempted", "price_exclusions"]
    assert _decide(41, attempt="retry_late").reasons == ["price_split_delay_suspected"]
    assert _decide(20, 10, attempt="retry_late").reasons == ["price_exclusions_exceeded"]
    assert _decide(20, attempt="retry_late", n_other=0).reasons == ["price_split_delay_exempted"]
    assert not _decide(9, attempt="retry_late").exempt


def test_split_delay_end_to_end():
    i = D.index(EX)
    codes = [str(1000 + j) for j in range(30)]
    raw = {c: (s.split(s.bars(i + 15), i, 2.0) if j < 10 else s.bars(i + 15)) for j, c in enumerate(codes)}
    p = s.provider(raw, {c: [(EX, "split", 2)] for c in codes[:10]})
    full = {c: s.hide(p, c, EX) for c in codes[:10]}
    cfg = s.cfg(split_delay={"max_share": 0.4})
    st = s.build(codes, p, D[i - 1]).store
    r = s.update(st, codes, EX, p, config=cfg)
    assert r.outcome.reasons == ("price_split_delay_suspected",)
    r = s.update(st, codes, EX, p, config=cfg, attempt="retry_late")
    assert r.outcome.reasons == ("price_split_delay_exempted",) and set(r.excluded.values()) == {"exempted"}
    assert s.update(r.store, codes, EX, p, config=cfg).outcome.reasons == ("price_split_delay_exempted",)
    p.set(codes[0], full[codes[0]])
    r = s.update(r.store, codes, D[i + 1], p, config=cfg)
    assert r.outcome.reasons == ("price_exempted",) and len(r.excluded) == 9
    r = s.update(r.store, codes, D[i + 10], p, config=cfg)
    assert set(r.excluded.values()) == {"long_hold"} and r.outcome.reasons == ("price_long_hold",)


def test_one_time_approval():
    raw, _, st = _universe()
    gap = {c: (df.iloc[:31] if c in list(raw)[:10] else df) for c, df in raw.items()}
    p = s.provider(gap)
    assert s.update(st, raw, D[31], p, approval={"date": D[31], "max_count": 9}).outcome.failed
    assert s.update(st, raw, D[31], p, approval={"date": D[30], "max_count": 10}).outcome.reasons == (
        "invalid_request",)
    ok = {"date": D[31].isoformat(), "max_count": 10}
    r = s.update(st, raw, D[31], p, approval=ok)
    assert r.outcome.reasons == ("price_exempted",) and len(r.report["exempted"]) == 10
    again = s.update(r.store, raw, D[31], p, approval=ok)
    assert again.report["decision"]["approval"] == "already_used" and not again.outcome.failed
    r2 = s.update(r.store, raw, D[32], p)
    assert r2.outcome.reasons == ("price_exempted",)
    assert set(s.update(r2.store, raw, D[39], s.provider(raw)).excluded) == set()
    with pytest.raises(PipelineError):
        parse_approval({"date": D[31]}, to_day(D[31]), set())


def test_invalid_requests_fail_without_raising():
    raw, p, st = _universe(1)
    for kw in ({"attempt": "x"}, {"today": D[30]}):
        assert s.update(st, raw, D[31], p, **kw).outcome.reasons == ("invalid_request",)
    assert s.update(st, raw, date(2026, 6, 6), p).outcome.reasons == ("invalid_request",)
    assert s.update(st, [], D[31], p).outcome.reasons == ("invalid_request",)
