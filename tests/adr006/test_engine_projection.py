"""履歴投影（F19, F20, F21, F22, F25）。"""
from __future__ import annotations

import json
import time
from datetime import date

import numpy as np
import pandas as pd
import pytest

from stockradar.core import calendar
from stockradar.core.outcome import PipelineError
from stockradar.engine import api
from tests.fixtures.adr006.engine import synth as s

pytestmark = pytest.mark.unit
CAT = s.catalog()
DAYS = [calendar.shift(s.DAY, -k) for k in range(9, -1, -1)]


def quality(p, elapsed=1.0, snapshots=None):
    return api.projection_quality(p, elapsed=elapsed, snapshots=snapshots)


def snap(series, benches, names, day):
    f = api.compute_daily(series, benches, CAT, day, names, enforce_quality=False).frame
    parts = api.build_snapshot_parts(f, CAT, set_id=s.SET_ID, run_date=day, input_fingerprint="f" * 64,
                                     input_id=None)
    return api.read_snapshot(parts[0].data)


@pytest.fixture(scope="module")
def world():
    series, benches, names = s.universe(4)
    return series, benches, names, api.build_projection(series, benches, CAT, DAYS)


def test_cross_year_equals_daily():
    end = date(2027, 1, 6)
    series, benches, names = s.universe(3, end=end)
    series["1300"] = s.adjusted("1300", series["1300"].bars, {518: 2.0}, {517: 0.04})
    days = calendar.sessions(date(2026, 12, 25), end)
    assert {d.year for d in days} == {2026, 2027}
    p = api.build_projection(series, benches, CAT, days)
    for d in days:
        cut = {c: x.at(d) for c, x in series.items()}
        f = api.compute_daily(cut, benches, CAT, d, names).frame
        got = p[p["date"] == pd.Timestamp(d)]
        assert list(got["code"]) == list(f["code"])
        for k in CAT.metric_keys:
            np.testing.assert_allclose(got[k].to_numpy(float), f[k].to_numpy(float), rtol=1e-8, atol=1e-9)


def test_schema_order_and_reasons():
    series, benches, _ = s.universe(3)
    series["2000"] = s.plain("2000", s.bars(50).iloc[-5:])
    series["2001"] = s.plain("2001", s.bars(51).iloc[:-12])
    bars = series["1301"].bars
    series["1301"] = s.plain("1301", bars.drop(bars.index[-3]))
    series["2002"] = s.plain("2002", bars.iloc[:0])
    p = api.build_projection(dict(reversed(series.items())), benches, CAT, DAYS[::-1] + DAYS[:2])
    assert len(p) == 60 and not p.duplicated(["date", "code"]).any()
    assert p[["date", "code"]].equals(p[["date", "code"]].sort_values(["date", "code"]))
    assert str(p["perfect_order_days"].dtype) == "Int64" and p["rs31_topix"].dtype == "float64"
    new = p[p["code"] == "2000"]
    assert list(new["reason"][:5]) == ["pre_listing"] * 5 and new["reason"][5:].isna().all()
    assert new[CAT.metric_keys][:5].isna().all().all()
    assert list(p[p["code"] == "1301"]["reason"].dropna()) == ["suspended"]
    assert set(p[p["code"] == "2001"]["reason"]) == {"suspended"}
    assert set(p[p["code"] == "2002"]["reason"]) == {"no_data"}
    rec, out = quality(p)
    assert rec["rows_by_reason"] == {"pre_listing": 5, "suspended": 11, "no_data": 10, "quarantined": 0, "unverified": 0}
    assert out.reasons == ("projection_missing",)


def test_quality_record(world):
    series, benches, names, p = world
    snaps = {d: snap(series, benches, names, d) for d in DAYS[-2:]}
    rec, out = quality(p, 12.5, snaps)
    assert out.status == "success"
    assert (rec["rows"], rec["dates"], rec["codes"], rec["metrics"]) == (40, 10, 4, 23)
    assert rec["missing_rate"] == 0 and rec["elapsed_seconds"] == 12.5 and rec["budget_seconds"] == 600
    assert rec["snapshot_diff"]["rows"] == 8 and rec["snapshot_diff"]["rows_changed"] == 0
    json.dumps(rec, allow_nan=False)
    again = api.build_projection(series, benches, CAT, DAYS)
    assert quality(again)[0]["digest"] == rec["digest"]

    changed = snaps[DAYS[-1]].copy()
    changed.loc["1300", "rs31_topix"] += 0.01
    rec2, out2 = quality(p, 1.0, {DAYS[-1]: changed, date(2020, 1, 6): changed})
    d = rec2["snapshot_diff"]
    assert out2.status == "success" and d["rows_changed"] == 1
    assert d["cells_changed_by_column"] == {"rs31_topix": 1} and d["codes_changed_sample"] == ["1300"]
    assert d["max_abs_diff"]["rs31_topix"] == pytest.approx(0.01)
    assert d["dates_outside_projection"] == ["2020-01-06"]


def test_newly_added_code_has_all_dates(world):
    series, benches, names, p = world
    old = {c: x for c, x in series.items() if c != "1303"}
    rec, _ = quality(p, snapshots={DAYS[0]: snap(old, benches, names, DAYS[0])})
    assert len(p[p["code"] == "1303"]) == len(DAYS)
    assert p[p["code"] == "1303"][CAT.metric_keys].notna().all().all()
    assert rec["snapshot_diff"]["only_in_projection"] == 1


def test_injected_missing_and_budget(world):
    p = world[3].copy()
    p.loc[0, "rs31_topix"] = np.nan
    rec, out = quality(p)
    assert out.status == "degraded" and out.reasons == ("projection_missing",)
    assert rec["worst_day"]["date"] == DAYS[0].isoformat() and rec["missing_cells"] == 1
    assert quality(world[3], 600.0)[1].status == "success"
    assert quality(world[3], 600.1)[1].reasons == ("projection_over_budget",)


def test_invalid_projection(world):
    p = world[3]
    with_reason = p.copy()
    with_reason.loc[0, "reason"] = "suspended"
    for bad in (p.iloc[::-1], pd.concat([p.iloc[:1], p]), p.iloc[1:], p.drop(columns="rs31_topix"),
                p.drop(columns="reason"), p.astype({"perfect_order_days": float}), with_reason, p.iloc[:0]):
        rec, out = quality(bad)
        assert out.reasons == ("projection_invalid",) and rec["errors"]


def test_invalid_requests(world):
    series, benches, _, p = world
    with pytest.raises(PipelineError):
        api.build_projection(series, benches, CAT, [])
    with pytest.raises(PipelineError):
        api.build_projection({}, benches, CAT, DAYS)
    with pytest.raises(PipelineError):
        quality(p, -1)


def test_survives_parquet_roundtrip(world, tmp_path):
    p = world[3]
    p.to_parquet(tmp_path / "p.parquet", index=False)
    assert quality(pd.read_parquet(tmp_path / "p.parquet"))[0]["digest"] == quality(p)[0]["digest"]


def test_1250_days_within_budget():
    idx = pd.bdate_range(end="2026-12-29", periods=1650)
    series = {str(1300 + i): s.adjusted(str(1300 + i), s.bars(i, index=idx), {900: 2.0}, {700: 0.02, 1200: 0.02})
              for i in range(10)}
    benches = {k: s.plain(k, s.bars(i, index=idx)) for i, k in enumerate(("topix", "nikkei"), 900)}
    days = [d.date() for d in idx[-1250:]]
    t = time.perf_counter()
    p = api.build_projection(series, benches, CAT, days)
    elapsed = time.perf_counter() - t
    rec, out = quality(p, elapsed)
    assert out.status == "success" and rec["rows"] == 12500 and rec["metrics"] == 23
    # 2,500 銘柄へ外挿しても予算内（共有 CI の揺らぎを見込み 2 倍まで許す）
    assert elapsed / 10 * 2500 < 2 * rec["budget_seconds"]
