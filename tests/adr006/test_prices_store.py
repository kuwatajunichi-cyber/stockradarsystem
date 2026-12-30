"""価格ストアの保存・調整・指紋・保持期間（F01, F06, F10, F12）。"""
from __future__ import annotations

import ast
import io
import zipfile
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from stockradar.core import calendar as cal
from stockradar.core.outcome import PipelineError
from stockradar.prices import api, gate
from stockradar.prices.adjust import derive, parse_frame, to_provider_frame
from stockradar.prices.config import index_to_days, load_settings, to_day
from stockradar.prices.update import target_start
from tests.fixtures.adr006.prices import synth as s

pytestmark = pytest.mark.unit
D = s.DAYS


def _raw(df):
    return index_to_days(df.index), df.to_numpy(dtype=float)


@pytest.mark.parametrize("k,div", [(2.0, 0), (0.1, 0), (1.1, 0), (1.0, 40), (3.0, 20)])
def test_derive_matches_expected(k, div):
    df = s.frame(D[:6], [3000.0] * 6)
    acts = {}
    if k != 1:
        df = s.split(df, 3, k)
        acts[(to_day(D[3]), "split")] = k
    if div:
        acts[(to_day(D[3]), "dividend")] = float(div)
    days, v = _raw(df)
    p = parse_frame(to_provider_frame(days, v, acts))
    np.testing.assert_allclose(p.values, v, atol=0.01)
    out = derive("1000", days, v, acts, to_day(D[5]))
    post = 3000 / k
    assert out.bars["Close"].iloc[0] == pytest.approx(post - div)
    assert out.bars["Volume"].iloc[0] == pytest.approx(10000 * k)
    assert out.scale[-1] == 1 and out.split_scale[0] == pytest.approx(k)
    only = derive("1000", days, v, acts, to_day(D[5]), "split_only")
    assert only.bars["Close"].iloc[0] == pytest.approx(post)
    # asof より後のイベントは効かず、当日の売買代金は未調整と一致する
    before = derive("1000", days, v, acts, to_day(D[2]))
    assert before.bars["Close"].iloc[-1] == 3000
    np.testing.assert_allclose(out.turnover_at_each_day(), v[:, 3] * v[:, 4])


def test_action_on_day_without_bar():
    days, v = _raw(s.split(s.frame(D[:6], [3000.0] * 6), 3, 2.0))
    keep = np.arange(6) != 3
    acts = {(to_day(D[3]), "split"): 2.0, (to_day(D[3]), "dividend"): 30.0, (to_day(D[7]), "split"): 5.0}
    p = parse_frame(to_provider_frame(days[keep], v[keep], acts))
    assert p.actions == acts and not p.invalid
    np.testing.assert_allclose(p.values, v[keep])
    out = derive("1000", p.days, p.values, p.actions, to_day(D[7]))
    assert out.bars["Close"].iloc[0] == pytest.approx(1470)
    assert out.bars["Close"].iloc[-1] == 1500  # 最終足より後のイベントは適用しない


def test_f01_known_78_splits_have_no_step():
    rows = s.splits78()
    assert len(rows) == 78
    cfg = load_settings()
    for r in rows:
        ex = date.fromisoformat(r["ex_date"])
        ds = [cal.shift(ex, i) for i in range(-8, len(r["adj_returns_from_t-2"]) - 2)]
        rets = [0.0] * 6 + r["adj_returns_from_t-2"]
        path = np.cumprod(1 + np.array(rets))
        path = path / path[7] * r["approx_prev_close"]
        k = r["split"]
        df = s.split(s.frame(ds, path), 8, k)
        days, v = _raw(df)
        acts = {(to_day(ex), "split"): k}
        if r["dividend_yield"]:
            acts[(to_day(ex), "dividend")] = r["dividend_yield"] * path[7] / k
        p = parse_frame(to_provider_frame(days, v, acts))
        assert not [h for h in gate.scan(p.days, p.values, p.actions, cfg) if h.quarantine], r
        # 旧キャッシュ相当（未調整）なら検出される
        assert [h.i for h in gate.scan(p.days, p.values, {}, cfg) if h.quarantine] == [8], r
        c = derive(r["code"], p.days, p.values, p.actions, int(days[-1]), "split_only").bars["Close"].to_numpy()
        np.testing.assert_allclose(c[1:] / c[:-1] - 1, rets[1:], atol=1e-3)
        assert abs(1 / k - 1) > 0.4 and (r["legacy_step"] < 0.7 or r["legacy_step"] > 5)


def test_f01_incremental_equals_batch_and_rerun_is_noop():
    raw = {"1000": s.split(s.bars(40), 30, 3.0), "1001": s.bars(40), "1002": s.split(s.bars(40, 400), 33, 0.2)}
    acts = {"1000": [(D[30], "split", 3), (D[30], "dividend", 10)], "1001": [(D[31], "dividend", 50)],
            "1002": [(D[33], "split", 0.2)]}
    p = s.provider(raw, acts)
    st = s.build(raw, p, D[28]).store
    before = st._state().series["1000"].values.copy()
    r = s.walk(st, raw, p, 29, 35)
    assert r.outcome.status == "success" and not r.excluded
    np.testing.assert_array_equal(r.store._state().series["1000"].values[:29], before)
    batch = s.build(raw, p, D[35]).store
    assert r.store.fingerprint(raw, D[35]) == batch.fingerprint(raw, D[35])
    pd.testing.assert_frame_equal(r.store.load_series(["1000"], D[35])["1000"].bars,
                                  batch.load_series(["1000"], D[35])["1000"].bars)
    led = r.store.actions("1000")
    assert {a["kind"] for a in led} == {"split", "dividend"}
    assert all(a["first_seen"] == D[30].isoformat() and a["revision"] == 0 for a in led)
    again = s.update(r.store, raw, D[35], p)
    assert again.store.to_bytes() == r.store.to_bytes()


def _store():
    raw = {"1000": s.split(s.bars(40), 30, 2.0), "1001": s.bars(40)}
    p = s.provider(raw, {"1000": [(D[30], "split", 2)]})
    return raw, p, s.build(raw, p, D[35]).store


def test_roundtrip_is_deterministic():
    _, _, st = _store()
    b = st.to_bytes()
    assert b == st.to_bytes() == api.PriceStore.from_bytes(b).to_bytes()
    names = zipfile.ZipFile(io.BytesIO(b)).namelist()
    assert {"bars.parquet", "actions.parquet", "overrides.parquet", "quarantine.parquet"} <= set(names)
    assert st.codes() == ["1000", "1001"] and st.last_date() == D[35]
    assert api.PriceStore().last_date() is None
    assert api.PriceStore.from_bytes(api.PriceStore().to_bytes()).codes() == []
    assert set(st.load_series(["1000.T", "9999"], D[35])) == {"1000.T"}
    assert st.load_series(["1000"], date(2026, 4, 1)) == {}
    with pytest.raises(PipelineError):
        st.load_series(["1000"], D[35], "raw")


def _tamper(b: bytes) -> bytes:
    src, buf = zipfile.ZipFile(io.BytesIO(b)), io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n in src.namelist():
            z.writestr(n, src.read("codes.parquet" if n == "bars.parquet" else n))
    return buf.getvalue()


def test_f10_corruption_stops():
    b = _store()[2].to_bytes()
    for bad in (b"", b"not a zip", b[: len(b) // 2], _tamper(b)):
        with pytest.raises(PipelineError) as e:
            api.PriceStore.from_bytes(bad)
        assert e.value.code == "price_store_corrupt"
    with pytest.raises(PipelineError):
        api.IndexStore.from_bytes(b)
    with pytest.raises(PipelineError) as e:
        api.read_legacy_zip(b"broken")
    assert e.value.code == "price_store_corrupt"


def test_f10_no_silent_except_and_no_direct_reads():
    root = Path(api.__file__).parent
    for f in root.glob("*.py"):
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(n, ast.ExceptHandler):
                assert n.type is not None, f
                assert not all(isinstance(x, ast.Pass) for x in n.body), f
    for pkg in ("engine", "pipeline", "selection", "events", "ops"):
        for f in (root.parent / pkg).rglob("*.py"):
            text = f.read_text(encoding="utf-8")
            assert "stockradar.prices.store" not in text and "bars.parquet" not in text, f


def test_f12_fingerprint():
    raw, p, st = _store()
    fp = st.fingerprint(["1000"], D[25])
    assert fp == api.PriceStore.from_bytes(st.to_bytes()).fingerprint(["1000"], D[25])
    # 取得日、対象外銘柄、asof より後の足は影響しない
    other = {"1000": raw["1000"], "1001": s.bars(40, 3000)}
    later = s.build(other, s.provider(other, {"1000": [(D[30], "split", 2)]}), D[38]).store
    assert later.fingerprint(["1000"], D[25]) == fp
    assert st.fingerprint(["1000", "1001"], D[25]) != fp
    assert st.fingerprint(["1001", "1000"], D[25]) == st.fingerprint(["1000", "1001"], D[25])
    changed = s.build(raw, s.provider({"1000": s.jump(raw["1000"], 10, 1.01), "1001": raw["1001"]},
                                      {"1000": [(D[30], "split", 2)]}), D[35]).store
    assert changed.fingerprint(["1000"], D[25]) != fp
    ov = [{"code": "1000", "type": "set_dividend", "date": D[20], "value": 10, "note": "x"}]
    assert s.build(raw, p, D[35], overrides=ov).store.fingerprint(["1000"], D[25]) != fp


def test_f06_warmup_and_annual_roll_forward():
    cfg = load_settings()
    first = date.fromisoformat(cfg["history"]["first_output_date"])
    init = date.fromisoformat(cfg["history"]["initial_start"])
    assert cal.sessions_between(init, first) >= 1000
    assert target_start(to_day(date(2026, 12, 30)), cfg) == to_day(init)
    assert target_start(to_day(date(2031, 7, 1)), cfg) == to_day(init)

    # カレンダーの範囲内で確かめるため保持年数を縮める
    c = s.cfg(history={"first_output_date": "2025-06-02", "retention_years": 1, "warmup_sessions": 5})
    df = s.bars(120)
    df.iloc[20:50, 4] = 0  # 繰り上げ後に先頭へ来る出来高 0 の区間
    gone = s.bars(10)
    p = s.provider({"1000": df, "1001": gone})
    st = s.build(["1000", "1001"], p, D[60], config=s.cfg()).store
    day = cal.shift(cal.shift(D[20], 5), 0)
    run = cal.on_or_before(date(day.year + 1, day.month, day.day))
    p.set("1000", pd.concat([df, s.bars(days=cal.sessions(D[120], run), price=df["Close"].iloc[-1])]))
    r = s.update(st, ["1000"], run, p, config=c)
    assert not r.outcome.failed
    new = r.store.start_date()
    assert r.report["rolled_forward"]["from"] == s.START.isoformat()
    assert r.report["rolled_forward"]["dropped_codes"] == ["1001"]
    got = r.store.load_series(["1000"], run)["1000"].bars
    assert got.index[0].date() == new and got["Volume"].iloc[0] == 0  # 再判定しない
    nxt = s.update(r.store, ["1000"], cal.shift(run, 1), p, config=c)
    assert nxt.report["rolled_forward"] is None and nxt.store.start_date() == new
