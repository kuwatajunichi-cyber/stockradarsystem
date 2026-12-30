"""初回構築、旧データの取込、月次選定向けの取得、提供元（X2, X5, X6）。"""
from __future__ import annotations

import io
import logging
import zipfile

import numpy as np
import pandas as pd
import pytest

from stockradar.prices import api
from stockradar.prices.provider import classify_yf_error, safe_fetch
from tests.fixtures.adr006.prices import synth as s

pytestmark = pytest.mark.unit
D = s.DAYS


def test_unreviewed_blocks_build():
    p = s.provider({"1000": s.jump(s.bars(40), 20, 0.68)})
    r = s.build(["1000"], p, D[39])
    assert r.outcome.reasons == ("price_store_unreviewed",) and r.store.codes() == []
    assert r.report["unreviewed"][0]["date"] == D[20].isoformat()
    ok = [{"code": "1000", "type": "accept", "date": D[20], "expect_ratio": 0.7, "note": "x"}]
    r = s.build(["1000"], p, D[39], overrides=ok)
    assert r.outcome.status == "success" and r.report["findings"] == {"accepted": 1}
    stale = [{**ok[0], "expect_ratio": 1.3}]
    assert s.build(["1000"], p, D[39], overrides=stale).outcome.failed
    hold = [{"code": "1000", "type": "hold", "date": D[20], "note": "x"}]
    r = s.build(["1000"], p, D[39], overrides=hold)
    assert r.store.quarantines()[0]["state"] == "long_hold"


def _zip(frames):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for c, df in frames.items():
            z.writestr(f"{c}.csv", df.to_csv())
    return buf.getvalue()


def test_x2_x5_legacy_import_and_splice():
    full = s.bars(80)
    old = s.jump(full.iloc[:60], 0, 2.0)
    old["Volume"] /= 2
    new = full.iloc[30:70]
    unstable = s.jump(full.iloc[:60], 40, 1.05)
    gens = [api.read_legacy_zip(_zip({"1001": old, "1002": unstable})),
            api.read_legacy_zip(_zip({"1001": new, "1002": new, "1003": new}))]
    raw = {"1000": full, "1003": full.iloc[60:70]}
    gone = {c: D[70] for c in ("1001", "1002", "1003")}
    r = s.build(["1000", "1001", "1002", "1003"], s.provider(raw), D[79], legacy=gens, delisted=gone,
                delisted_source="jpx:test")
    assert r.report["legacy_adjusted"] == {"1001": "empty", "1002": "empty", "1003": "truncated"}
    got = r.store.load_series(["1001", "1002"], D[79])
    assert got["1001"].legacy_adjusted
    np.testing.assert_allclose(got["1001"].bars.to_numpy(), full.iloc[:70].to_numpy(), rtol=1e-4)
    assert len(got["1002"].bars) == 40 and "unstable_ratio" in r.report["legacy_notes"]["1002"][0]
    u = s.update(r.store, ["1000", "1001"], D[65], s.provider(raw), today=D[79], attempt="replay")
    assert not u.excluded and u.report["status"]["1001"]["detail"] == "legacy_adjusted"


def test_x6_fill_individual_bars():
    full = s.split(s.bars(60), 40, 2.0)
    acts = {"1000": [(D[40], "split", 2), (D[45], "dividend", 20)]}
    truth = s.build(["1000"], s.provider({"1000": full}, acts), D[59]).store
    legacy = truth.load_series(["1000"], D[59])["1000"].bars
    broken = full.drop(full.index[30])
    broken.iloc[-1, :4] *= 1e6
    p = s.provider({"1000": broken}, acts)
    r = s.build(["1000"], p, D[59], legacy=[{"1000": legacy}])
    assert r.outcome.status == "success"
    assert f"replaced_absurd:{D[59]}" in r.report["legacy_notes"]["1000"]
    np.testing.assert_allclose(s.close(r.store, "1000", D[59]), legacy["Close"], rtol=1e-4)
    # 補った足は以後の照合でも残る
    u = s.update(r.store, ["1000"], D[59], p, config=s.cfg(ingest={"rotation_days": 1}))
    assert not u.excluded and u.store.fingerprint(["1000"], D[59]) == r.store.fingerprint(["1000"], D[59])
    # 比が一定でなければ補わない
    wobbly = s.jump(legacy, 32, 1.05)
    r = s.build(["1000"], s.provider({"1000": full.drop(full.index[30])}, acts), D[59], legacy=[{"1000": wobbly}])
    assert "unstable_ratio" in r.report["legacy_notes"]["1000"][0]


def _squeezed(full, i, k=1 / 700000):
    """上場廃止日に極端な株式併合だけが記録され、最終足にだけ反映された応答。"""
    f = s.provider({"1001": full.iloc[:i]}, {"1001": [(D[i], "split", k)]}).data["1001.T"].copy()
    f.iloc[:i - 1, :4] *= k
    f.iloc[:i - 1, 4] /= k
    f.iloc[i - 1, 4] = 0
    return f


def test_extreme_split_falls_back_to_legacy():
    full = s.bars(60)
    hist = full.iloc[:50]
    p = s.provider({"1000": full})
    p.set("1001", _squeezed(full, 50))
    p.set("1002", _squeezed(full, 50))
    kw = {"legacy": [{"1001": hist}], "delisted": {"1001": D[50], "1002": D[50]}, "delisted_source": "jpx"}
    r = s.build(["1000", "1001", "1002"], p, D[59], **kw)
    assert r.outcome.status == "success" and r.excluded == {"1002": "no_data"}
    assert r.store.legacy_codes()["1001"]["reason"] == "extreme_split"
    assert set(r.report["rejected_responses"]) == {"1001", "1002"}
    assert r.report["rejected_responses"]["1001"].startswith(f"extreme_split:{D[50]}:")
    np.testing.assert_allclose(r.store.load_series(["1001"], D[49])["1001"].bars.to_numpy(), hist.to_numpy())
    # 上限日より後の併合も判定する
    late = api.FakeProvider({"1000": full, "1001": _squeezed(full, 50)})
    r = api.build_initial(["1000", "1001"], late, now=s.evening(D[49]), legacy=[{"1001": hist}],
                          sleep=lambda _s: None, config=s.CFG, overrides=[])
    assert r.outcome.reasons == ("price_build_incomplete",)
    assert r.report["incomplete"][0]["reason"] == "extreme_split"


def test_extreme_split_keeps_stored_bars():
    full = s.bars(60)
    st = s.build(["1000", "1001"], s.provider({"1000": full, "1001": full.iloc[:50]}), D[49]).store
    p = s.provider({"1000": full})
    p.set("1001", _squeezed(full, 50))
    p.set("1002", _squeezed(full, 50))
    u = s.update(st, ["1000", "1001", "1002"], D[45], p, today=D[55], attempt="recover")
    assert u.excluded == {"1002": "no_data"}
    assert u.report["status"]["1001"]["detail"].startswith("extreme_split:")
    assert u.store.fingerprint(["1001"], D[45]) == st.fingerprint(["1001"], D[45])
    out = api.fetch_for_universe(["1002"], D[45], p, 10, now=s.evening(D[55]), config=s.CFG, overrides=[])
    assert out["1002"].status == "ok" and out["1002"].detail == "extreme_split"


def test_ordinary_reverse_split_is_kept():
    raw = s.split(s.bars(60, 500.0), 30, 0.01)
    r = s.build(["1000"], s.provider({"1000": raw}, {"1000": [(D[30], "split", 0.01)]}), D[59])
    assert r.outcome.status == "success" and r.report["rejected_responses"] == {}
    bad = s.build(["1000"], s.provider({"1000": raw}), D[59], config=s.cfg(ingest={"min_split_ratio": 2}))
    assert bad.outcome.reasons == ("preflight_failed",)


def test_build_error_limits():
    raw = {str(1000 + i): s.bars(30) for i in range(12)}
    r = s.build(raw, s.provider(raw, errors=["1000"]), D[29])
    assert r.excluded == {"1000": "fetch_error"} and r.outcome.reasons == ("price_fetch_error",)
    r = s.build(raw, s.provider(raw, errors=list(raw)[:10]), D[29], legacy=[raw],
                delisted={c: D[29] for c in raw}, delisted_source="jpx:test")
    assert "price_exclusions_exceeded" in r.outcome.reasons


def test_fetch_for_universe():
    days = s.cal.sessions(s.date(2025, 1, 6), s.date(2026, 12, 30))
    asof = days[400]
    a = s.split(s.bars(days=days), 410, 2.0)
    b = s.bars(days=days[300:])
    c = s.bars(days=days)
    c.iloc[80:120, 4] = 0  # 短い窓の先頭にかかる売買停止
    p = s.provider({"1000": a, "1001": b, "1002": c}, {"1000": [(days[410], "split", 2)]}, errors=["1003"])
    cfg = s.cfg(history={"initial_start": days[0].isoformat()})
    out = api.fetch_for_universe(["1000", "1001", "1002", "1003", "1004"], asof, p, 300, now=s.evening(days[-1]), config=cfg, overrides=[])
    assert out["1000"].status == "ok" and len(out["1000"].series.bars) >= 300
    assert out["1000"].series.bars["Close"].iloc[-1] == a["Close"].iloc[400]
    assert out["1001"].detail == "short:101"
    assert len(out["1002"].series.bars) == 401
    assert out["1003"].status == "error" and out["1003"].series is None
    assert out["1004"].status == "ok" and len(out["1004"].series.bars) == 0 and out["1004"].detail == "no_data"


def _yf_frame(syms, df):
    return pd.concat({k: df for k in syms}, axis=1)


def test_yfinance_provider_batches_and_retries():
    df = s.bars(5).assign(**{"Adj Close": 1.0, "Dividends": 0.0, "Stock Splits": 0.0})
    df.iloc[2, :5] = np.nan
    df.iloc[2, df.columns.get_loc("Dividends")] = 5.0
    calls, errs, waits = [], {}, []

    def download(syms, **kw):
        calls.append((list(syms), kw))
        errs.clear()
        ok = []
        for k in syms:
            if k == "1001.T":
                errs[k] = "possibly delisted; no timezone found"
            elif k == "1002.T" and len(calls) == 1:
                errs[k] = "OperationalError('database is locked')"
            else:
                ok.append(k)
        return _yf_frame(ok, df) if ok else pd.DataFrame()

    p = api.YFinanceProvider({"batch_size": 3, "backoff_sec": [1, 2]}, sleep=waits.append, download=download,
                             errors=lambda: errs)
    out = p.fetch(["1000", "1001.T", "1002.T", "1003.T"], D[0])
    assert [out[k].status for k in out] == ["ok", "empty", "ok", "ok"]
    assert out["1002.T"].attempts == 2 and 1 in waits
    kw = calls[0][1]
    assert kw["auto_adjust"] is False and kw["actions"] is True and kw["start"] == D[0].isoformat()
    assert "end" not in kw and len(calls[0][0]) == 3
    assert out["1000"].frame["Dividends"].iloc[2] == 5.0


def test_yfinance_provider_errors():
    waits = []

    def boom(syms, **kw):
        raise TimeoutError("t")
    p = api.YFinanceProvider({"batch_size": 1, "retries": 2, "backoff_sec": [1, 3], "batch_wait_sec": 0},
                             sleep=waits.append, download=boom)
    out = p.fetch(["1000", "1001", "1002"], D[0])
    assert waits == [1, 3, 1, 3] and {r.status for r in out.values()} == {"error"}
    assert out["1002"].detail == "provider_unavailable"

    def logged(syms, **kw):
        logging.getLogger("yfinance").error("['1000.T']: YFRateLimitError('Too Many Requests. Rate limited.')")
        return pd.DataFrame()
    p = api.YFinanceProvider({"retries": 0}, sleep=waits.append, download=logged)
    assert p.fetch(["1000"], D[0])["1000"].status == "error"
    p = api.YFinanceProvider({"retries": 0}, sleep=waits.append, download=lambda syms, **kw: pd.DataFrame())
    assert {r.status for r in p.fetch([str(1000 + i) for i in range(30)], D[0]).values()} == {"error"}
    assert classify_yf_error("possibly delisted; no price data found") == "error"
    assert safe_fetch(api.FakeProvider({}), [], D[0]) == {}
