from __future__ import annotations

import numpy as np
import pandas as pd

import pytest

from stockradar.indicators.date_anchor import (
    asof_value,
    build_anchor_context,
    nth_business_anchor,
    prepare_asof_series,
)

pytestmark = pytest.mark.unit


def test_nth_business_anchor_uses_unique_sorted_dates() -> None:
    idx = pd.to_datetime(["2026-01-03", "2026-01-02", "2026-01-02", "2026-01-06"])
    ctx = build_anchor_context(idx)
    anchor = pd.Timestamp("2026-01-06")
    assert nth_business_anchor(ctx, anchor, 0) == pd.Timestamp("2026-01-06")
    assert nth_business_anchor(ctx, anchor, 1) == pd.Timestamp("2026-01-03")
    assert nth_business_anchor(ctx, anchor, 2) == pd.Timestamp("2026-01-02")
    assert nth_business_anchor(ctx, anchor, np.int64(1)) == pd.Timestamp("2026-01-03")


def test_asof_value_uses_dropna_sort_and_latest_before_anchor() -> None:
    s = pd.Series(
        [None, 10.0, 11.0],
        index=pd.to_datetime(["2026-01-03", "2026-01-01", "2026-01-05"]),
    )
    prepared = prepare_asof_series(s)
    assert asof_value(prepared, pd.Timestamp("2026-01-04")) == 10.0
    assert asof_value(prepared, pd.Timestamp("2026-01-05")) == 11.0


def test_build_anchor_context_accepts_timezone_aware_index() -> None:
    idx = pd.to_datetime(["2026-01-01 15:00:00+09:00", "2026-01-02 15:00:00+09:00"], utc=True)
    ctx = build_anchor_context(idx)
    assert len(ctx.index) == 2
    # timezone-naive に正規化されること
    assert ctx.index.tz is None


def test_asof_value_with_timezone_aware_series() -> None:
    s = pd.Series(
        [10.0, 11.0],
        index=pd.to_datetime(["2026-01-01 00:00:00+00:00", "2026-01-05 00:00:00+00:00"], utc=True),
    )
    prepared = prepare_asof_series(s)
    assert asof_value(prepared, pd.Timestamp("2026-01-04")) == 10.0
