"""ローソク足判定（F13, X8）。"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from stockradar.core import settings
from stockradar.utils import candle_descriptor as cd
from tests.fixtures.adr006.engine import synth as s

pytestmark = pytest.mark.unit
FIX = json.loads((s.HERE / "candle_cases.json").read_text(encoding="utf-8"))
COLS = ["Open", "High", "Low", "Close"]


def frame(rows) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=COLS, dtype=float, index=pd.bdate_range("2026-01-05", periods=len(rows)))


@pytest.mark.parametrize("case", FIX["cases"], ids=lambda c: c["name"])
def test_hand_computed(case):
    df = frame([FIX["base"]] * FIX["base_bars"] + [case["bar"]])
    prev = df["Close"].shift(1)
    f = cd.compute_candle_features(df, prev).iloc[-1]
    assert (f["TR"], f["gap"], f["br"]) == (case["tr"], case["gap"], case["br"])
    assert cd.compute_true_range(df, prev).iloc[-1] == case["tr"]
    want = (case["labels"], case["text"])
    assert cd.compute_candle_descriptors(df) == want
    assert tuple(cd.compute_candle_descriptors_batch(df).iloc[-1]) == want


def test_action_suspect_without_atr():
    # 前日までの ATR が 0 でも 30% 以上の乖離は ACTION_SUSPECT
    df = frame([[1000] * 4, [1000] * 4, [600, 610, 590, 605]])
    assert "ACTION_SUSPECT" in cd.compute_candle_descriptors(df)[0]


def test_fast_rank_matches_reference():
    rng = np.random.default_rng(0)
    x = pd.Series(np.round(rng.normal(size=400), 1))
    x[50:60] = np.nan
    want = x.rolling(252, min_periods=20).apply(lambda w: pd.Series(w).rank(pct=True).iloc[-1], raw=True)
    np.testing.assert_allclose(cd.compute_percentile_rank(x), want, equal_nan=True)


def _wild(seed=5):
    raw = s.bars(seed, 400, price=1200.0)
    rng = np.random.default_rng(seed)
    jump = np.where(rng.random(400) < 0.1, rng.choice([0.8, 0.93, 1.08, 1.25], 400), 1.0)
    raw[COLS] = raw[COLS].mul(np.cumprod(jump), axis=0).round(0)
    return raw


def test_batch_equals_single_day_at_each_scale():
    raw = _wild()
    splits, divs = {200: 3.0, 330: 1.5}, {150: 0.03, 260: 0.04, 380: 0.02}
    full = s.adjusted("1300", raw, splits, divs)
    pos = list(range(0, 400, 7)) + [199, 200, 329, 330, 399]
    batch = cd.compute_candle_descriptors_batch(full.bars, full.scale, pos)
    for i, got in zip(pos, batch.itertuples(index=False, name=None), strict=True):
        asof = s.adjusted("1300", raw, splits, divs, upto=i + 1)
        assert got == cd.compute_candle_descriptors(asof.bars), i
    plain = cd.compute_candle_descriptors_batch(raw, positions=pos[::5])
    for i, got in zip(pos[::5], plain.itertuples(index=False, name=None), strict=True):
        assert got == cd.compute_candle_descriptors(raw.iloc[:i + 1])


def test_limit_check_uses_each_days_scale():
    # その日の尺度では 900 円（値幅 150）。後の 1:3 分割で 300 円（値幅 80）に見える
    rows = [[900, 950, 850, 900]] * 30 + [[950, 1050, 940, 1040], [1040, 1050, 1030, 1040]]
    raw = frame(rows).assign(Volume=1000.0)
    raw.iloc[-1, :4] = raw.iloc[-1, :4] / 3
    full = s.adjusted("1300", raw, {31: 3.0})
    labels = cd.compute_candle_descriptors_batch(full.bars, full.scale)["candle_labels"].iloc[30]
    assert labels.startswith("LIMIT_HIGH_TOUCH,")
    assert labels == cd.compute_candle_descriptors(raw.iloc[:31])[0]


def test_rounding():
    df = frame([[100, 103, 100, 101]])
    assert cd.compute_candle_features(df)["br"].iloc[0] == 0.333333333
    # 4 桁に丸めると制限値幅ちょうど
    assert cd.compute_limit_suspect_labels(frame([[1200, 1299.99999, 1200, 1250]]), 1000.0) == "LIMIT_HIGH_TOUCH"


def test_short_series():
    assert cd.compute_candle_descriptors(frame([[1, 2, 1, 2]])) == ("", "")
    assert cd.compute_candle_descriptors_batch(frame([])).empty


def test_corrupt_limit_table_raises(tmp_path, monkeypatch):
    bad = tmp_path / "t.yaml"
    bad.write_text("table: []\n", encoding="utf-8")
    monkeypatch.setattr(cd, "_JPX_LIMIT_TABLE_CACHE", None)
    monkeypatch.setattr(settings, "config_path", lambda *a: bad)
    with pytest.raises(ValueError):
        cd.get_jpx_limit_table()
