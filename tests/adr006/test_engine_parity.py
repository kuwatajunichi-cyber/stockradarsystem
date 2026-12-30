"""従来の 1 日ずつの指標計算との一致。"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from stockradar.engine import api
from stockradar.indicators.date_anchor import build_anchor_context, merged_close
from stockradar.indicators.risk_adjusted import (
    compute_beta_adjusted_rs_from_merged, compute_information_ratio_from_merged,
)
from stockradar.indicators.rs import (
    compute_rs_acceleration_from_merged, compute_rs_acceleration_zscore_from_merged, compute_rs_from_merged,
)
from stockradar.indicators.sma75_rs import compute_rs_sma75_from_closes
from stockradar.indicators.zscore import (
    compute_turnover_ma_ratio_from_prepared, compute_zscore_turnover_from_prepared,
)
from stockradar.metrics.perfect_order import compute_perfect_order_days
from tests.fixtures.adr006.engine import synth as s

pytestmark = pytest.mark.unit
CAT = s.catalog()


def _f(v) -> float:
    if isinstance(v, pd.Series):
        v = v.iloc[0] if len(v) else None
    return math.nan if v is None or pd.isna(v) else float(v)


def legacy(stock: pd.DataFrame, benches: dict[str, pd.DataFrame], ts: pd.Timestamp) -> dict[str, float]:
    day = ts.date()
    df = stock[stock.index <= ts]
    ctx = build_anchor_context(df.index)
    out = {
        "turnover_yen": _f(df["Close"].iloc[-1] * df["Volume"].iloc[-1]),
        "z_turnover_60": _f(compute_zscore_turnover_from_prepared(df, 60, day, anchor_ctx=ctx)),
        "turnover_ma_ratio_60": _f(compute_turnover_ma_ratio_from_prepared(df, 60, day, anchor_ctx=ctx)),
        "price_change_pct": _f((df["Close"].iloc[-1] / df["Close"].iloc[-2] - 1) * 100) if len(df) > 1 else math.nan,
        "perfect_order_days": _f(compute_perfect_order_days(df["Close"], run_date=day)),
    }
    for name, b in benches.items():
        m = merged_close(df, b[b.index <= ts])
        c = build_anchor_context(m.index)
        rs = compute_rs_from_merged(m, [31, 63, 126, 252], day, anchor_ctx=c)
        for w in (31, 63, 126, 252):
            out[f"rs{w}_{name}"] = _f(rs.iloc[0][f"rs{w}"]) if len(rs) else math.nan
        out[f"rs_acceleration_{name}"] = _f(compute_rs_acceleration_from_merged(m, day, anchor_ctx=c))
        out[f"rs_acceleration_zscore_{name}"] = _f(
            compute_rs_acceleration_zscore_from_merged(m, day, lookback_days=60, anchor_ctx=c))
        out[f"beta_adjusted_rs_{name}"] = _f(compute_beta_adjusted_rs_from_merged(m, day, anchor_ctx=c))
        out[f"information_ratio_{name}"] = _f(compute_information_ratio_from_merged(m, day, anchor_ctx=c))
        out[f"rs_sma75_{name}"] = _f(compute_rs_sma75_from_closes(m["stock_close"], m["bench_close"], day))
    return out


def assert_parity(got: pd.Series, want: dict[str, float]) -> None:
    assert set(want) == set(CAT.metric_keys)
    for k, w in want.items():
        g = _f(got[k])
        if math.isnan(w):
            assert math.isnan(g), (k, g)
        elif k == "perfect_order_days":
            assert g == w, (k, g, w)
        else:
            assert abs(g - w) <= max(1e-9, abs(w) * 1e-8), (k, g, w)


def _benches():
    return {"topix": s.bars(900), "nikkei": s.bars(901)}


def _check(stock, benches, positions):
    hist = api.compute_history(s.plain("1300", stock), {k: s.plain(k, v) for k, v in benches.items()}, CAT)
    assert list(hist.index) == list(stock.index)
    for i in positions:
        ts = stock.index[i]
        assert_parity(hist.loc[ts], legacy(stock, benches, ts))
    return hist


def test_full_history_and_boundaries():
    stock = s.bars(11, drift=0.003)
    # 各指標が初めて値を持つ前後
    hist = _check(stock, _benches(), [0, 1, 59, 60, 62, 63, 104, 105, 218, 219, 252, 293, 294, 377, 378, 519])
    assert hist.iloc[-1].notna().all()
    assert hist["perfect_order_days"].max() > 0


def test_gaps_in_stock_and_benchmark():
    stock, benches = s.bars(12), _benches()
    drop = [100, 101, 102, 150, 200, 201, 202, 203, 300, 420, 421, 422, 480]
    stock = stock.drop(stock.index[drop])
    benches["topix"] = benches["topix"].drop(benches["topix"].index[[90, 250, 400]])
    idx = s.bars(12).index
    # 窓の先頭が欠けた足に当たる日を含める
    targets = [d + off for d in (100, 200, 420) for off in (61, 62, 376, 377)] + [399, 401, 519]
    pos = sorted({int(stock.index.searchsorted(idx[t])) for t in targets if t < 520})
    _check(stock, benches, pos)


def test_late_listing():
    stock = s.bars(13).iloc[110:]
    # 和集合の軸では 110 本目から。情報比率と beta は部分窓から値を持つ
    _check(stock, _benches(), [0, 30, 43, 44, 45, 62, 105, 300, 339, 340, 341, 409])


def test_benchmark_starts_later():
    benches = _benches()
    benches["nikkei"] = benches["nikkei"].iloc[80:]
    _check(s.bars(14), benches, [79, 80, 125, 200, 378, 420, 519])


def test_flat_and_zero_volume():
    stock = s.bars(15)
    stock.iloc[300:400, 4] = 0.0
    _check(stock, _benches(), [380, 399, 410])


def test_turnover_and_z_at_each_days_scale():
    raw = s.bars(16, price=300.0)
    raw["Volume"] = raw["Volume"] / 1000  # log1p の尺度依存を目立たせる
    splits, divs = {450: 2.0, 500: 3.0}, {430: 0.05, 480: 0.2, 510: 0.1}
    full = s.adjusted("1300", raw, splits, divs)
    benches = _benches()
    hist = api.compute_history(full, {k: s.plain(k, v) for k, v in benches.items()}, CAT)
    np.testing.assert_array_equal(hist["turnover_yen"].to_numpy(), full.turnover_at_each_day())
    np.testing.assert_allclose(hist["turnover_yen"], raw["Close"] * raw["Volume"], rtol=1e-12)
    for i in (420, 440, 470, 505, 519):
        ts = raw.index[i]
        asof = s.adjusted("1300", raw, splits, divs, upto=i + 1)
        assert_parity(hist.loc[ts], legacy(asof.bars, benches, ts))
    # 最終日の尺度のまま計算すると値が変わる条件であること
    naive = _f(compute_zscore_turnover_from_prepared(full.bars, 60, raw.index[470].date()))
    assert abs(naive - hist["z_turnover_60"].iloc[470]) > 1e-6


def test_start_limits_rows_without_changing_values():
    series, benches, _ = s.universe(1)
    full = api.compute_history(series["1300"], benches, CAT)
    start = full.index[-30].date()
    part = api.compute_history(series["1300"], benches, CAT, start=start)
    pd.testing.assert_frame_equal(part, full.iloc[-30:], rtol=1e-12, atol=1e-12)
