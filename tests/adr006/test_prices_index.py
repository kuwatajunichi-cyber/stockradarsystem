"""ベンチマーク検査と補正表（F04, X3）。"""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from stockradar.core import calendar as cal
from stockradar.prices import api
from stockradar.prices.overrides import load_overrides
from tests.fixtures.adr006.prices import synth as s

pytestmark = pytest.mark.unit
SYMS = ["1475.T", "^N225", "1306.T", "1308.T", "1348.T"]
D = s.DAYS


def _idx(p, day, store=None, **kw):
    p.now = day
    kw.setdefault("config", s.CFG)
    kw.setdefault("overrides", [])
    return api.update_index(store, day, p, now=s.evening(day), sleep=lambda _: None, **kw)


def _raw():
    return {k: s.bars(40, 2500) for k in SYMS}


def _around(day, before=15, after=10):
    ds = cal.sessions(cal.shift(day, -before), cal.shift(day, after))
    return ds, before, s.cfg(history={"initial_start": ds[0].isoformat()})


@pytest.mark.parametrize("sym,day,bad", [("1475.T", date(2024, 8, 8), 25.23), ("1306.T", date(2026, 3, 30), 37.64)])
def test_f04_unit_error_is_corrected(sym, day, bad):
    ds, i, cfg = _around(day)
    lvl = bad * 100
    raw = {k: s.frame(ds, [lvl] * len(ds)) for k in SYMS}
    raw[sym] = s.split(raw[sym], i, 10.0)
    raw[sym].iloc[i:i + 2, :4] = bad
    raw[sym].iloc[i:i + 2, 4] *= 10
    p = s.provider(raw, {sym: [(day, "split", 10), (ds[i + 1], "dividend", 3.5)]})
    r = _idx(p, ds[-1], config=cfg, overrides=None)
    assert r.outcome.status == "success" and sym not in r.report["overrides_skipped"]
    got = r.store.load_series([sym], ds[-1])[sym].bars
    assert got["Close"].pct_change().abs().max() < 0.15
    assert got["Volume"].nunique() == 1
    again = _idx(p, ds[-1], r.store, config=cfg, overrides=None)
    assert again.store.to_bytes() == r.store.to_bytes()
    if sym == "1475.T":
        assert _idx(p, ds[-1], config=cfg).outcome.reasons == ("benchmark_invalid",)


def test_f04_known_gap_accepted_unknown_gap_fails():
    gap = date(2025, 10, 24)
    ds, i, cfg = _around(gap)
    raw = {k: s.bars(days=ds) for k in SYMS}
    raw["1475.T"] = raw["1475.T"].drop(pd.Timestamp(gap))
    p = s.provider(raw)
    r = _idx(p, ds[-1], config=cfg, overrides=None)
    assert r.outcome.status == "success" and r.report["accepted_missing"][0]["date"] == "2025-10-24"
    assert _idx(p, ds[-1], config=cfg).outcome.reasons == ("benchmark_missing",)


@pytest.mark.parametrize("k,reason", [(1.04, "ok"), (1.08, "benchmark_divergence"), (1.17, "benchmark_invalid"),
                                      (1.25, "benchmark_invalid")])
def test_divergence_thresholds(k, reason):
    raw = _raw()
    raw["1475.T"] = s.jump(raw["1475.T"], 30, k)
    r = _idx(s.provider(raw), D[30])
    assert r.outcome.reasons == (reason,)
    if reason == "benchmark_divergence":
        assert _idx(s.provider(raw), D[31], r.store).outcome.reasons == ("ok",)


def test_peers_missing_and_nikkei():
    raw = _raw()
    raw["1475.T"] = s.jump(raw["1475.T"], 30, 1.17)
    r = _idx(s.provider(raw, errors=SYMS[2:]), D[30])
    assert r.outcome.status == "success" and r.report["peers_available"] == 0
    raw["1475.T"] = s.jump(_raw()["1475.T"], 30, 1.25)
    assert _idx(s.provider(raw, errors=SYMS[2:]), D[30]).outcome.reasons == ("benchmark_invalid",)
    raw = _raw()
    raw["^N225"] = s.jump(raw["^N225"], 30, 0.75)
    assert _idx(s.provider(raw), D[30]).outcome.reasons == ("benchmark_invalid",)
    r = _idx(s.provider(_raw(), errors=["^N225"]), D[30])
    assert r.outcome.reasons == ("benchmark_missing",) and r.excluded == {"nikkei": "benchmark_missing"}


def test_index_store_roundtrip():
    p = s.provider(_raw(), {"1475.T": [(D[20], "dividend", 25)]})
    r = _idx(p, D[30])
    r = _idx(p, D[31], r.store)
    st = api.IndexStore.from_bytes(r.store.to_bytes())
    b = st.load_benchmarks(D[31])
    assert set(b) == {"topix", "nikkei"} and b["topix"].code == "topix"
    assert b["topix"].bars.index[-1].date() == D[31] and b["topix"].scale[0] > 1
    assert st.fingerprint(st.codes(), D[31]) == r.store.fingerprint(r.store.codes(), D[31])


def test_override_table_contents():
    ov = load_overrides()
    fixed = {e["code"] for e in ov.entries if e.get("verified") and e.get("evidence")}
    assert {"1475", "1306", "5401", "6474", "6856", "7921", "8227", "3134"} <= fixed
    for e in ov.entries:
        assert e["note"]
        if not e.get("verified"):
            assert "未確認" in e["note"] and "evidence" not in e


@pytest.mark.parametrize("code,day,k,bad,good", [
    ("5401", date(2025, 9, 29), 5, 60, 12), ("6474", date(2026, 11, 27), 5, 110, 22),
    ("6856", date(2026, 12, 29), 5, 640, 128), ("7921", date(2026, 11, 27), 3, 105, 35)])
def test_dividend_overrides(code, day, k, bad, good):
    ds, i, cfg = _around(day, 10, 1)
    post = good * 50.0
    raw = {code: s.split(s.frame(ds, [post * k] * len(ds)), i, float(k))}
    for given in (bad, good):  # 提供元が直した後は二重に補正しない
        p = s.provider(raw, {code: [(day, "split", k), (day, "dividend", given)]})
        r = s.build([code], p, ds[-1], config=cfg, overrides=None)
        assert s.close(r.store, code, ds[-1]).iloc[0] == pytest.approx(post - good)
        assert given in [a["value"] for a in r.store.actions(code)]  # 提供元の値は残る
        assert r.report["overrides_skipped"] == ([] if given == bad else [code])


def test_8227_misaligned_split_override():
    day = date(2026, 2, 19)
    ds, i, cfg = _around(day)
    df = s.frame(ds, [33120.0] * (i - 1) + [11040.0] + [3680.0] * (len(ds) - i))
    p = s.provider({"8227": df}, {"8227": [(day, "split", 3)]})
    assert s.build(["8227"], p, ds[-1], config=cfg).outcome.reasons == ("price_store_unreviewed",)
    r = s.build(["8227"], p, ds[-1], config=cfg, overrides=None)
    np.testing.assert_allclose(s.close(r.store, "8227", ds[-1]), 3680)


def test_other_override_types():
    df = s.split(s.frame(D[:40], [2000.0] * 40), 20, 2.0)
    p = s.provider({"1000": df}, {"1000": [(D[22], "split", 2)]})
    ov = [{"code": "1000", "type": "move_split", "date": D[22], "to": D[20], "note": "x"},
          {"code": "1000", "type": "drop_bars", "start": D[5], "end": D[5], "note": "x"},
          {"code": "1000", "type": "set_spinoff", "date": D[30], "value": 1.05, "note": "x"}]
    r = s.build(["1000"], p, D[39], overrides=ov)
    out = r.store.load_series(["1000"], D[39])["1000"]
    assert len(out.bars) == 39 and out.bars["Close"].iloc[0] == pytest.approx(1000 / 1.05)
    assert out.bars["Volume"].iloc[0] == 20000
