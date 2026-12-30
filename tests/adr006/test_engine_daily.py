"""日次計算・品質判定・snapshot（F09, F10, F15, F82, F99）。"""
from __future__ import annotations

import json
from datetime import date

import numpy as np
import pandas as pd
import pytest

from stockradar.core import calendar
from stockradar.core.codec import csv_bytes, gz, read_csv
from stockradar.core.outcome import PipelineError
from stockradar.engine import api, daily, snapshot
from stockradar.storage import derived_snapshot as ds
from stockradar.store.api import MetricSet
from stockradar.store.fake import FakeStore
from tests.fixtures.adr006.engine import synth as s

pytestmark = pytest.mark.unit
CAT = s.catalog()


def test_columns_match_legacy_and_sorted():
    series, benches, names = s.universe(3)
    res = api.compute_daily(dict(reversed(series.items())), benches, CAT, s.DAY, names)
    assert list(res.frame.columns) == (s.HERE / "legacy_columns.txt").read_text().strip().split(",")
    assert list(res.frame["code"]) == ["1300", "1301", "1302"]
    assert set(res.frame["date"]) == {"2026-12-29"} and set(res.frame["n_bars_used"]) == {520}
    assert str(res.frame["perfect_order_days"].dtype) == "Int64"
    assert res.outcome.status == "success" and res.report["market_surge"] == api.market_surge(res.frame)


def test_future_bars_are_ignored():
    series, benches, names = s.universe(2)
    day = calendar.shift(s.DAY, -20)
    cut = {c: x.at(day) for c, x in series.items()}
    a = api.compute_daily(series, benches, CAT, day, names).frame
    b = api.compute_daily(cut, {k: v.at(day) for k, v in benches.items()}, CAT, day, names).frame
    pd.testing.assert_frame_equal(a, b)


def _with_stale(n):
    series, benches, names = s.universe(2)
    stale = s.plain("x", series["1300"].bars.iloc[:-1])
    for i in range(n):
        series[str(5000 + i)] = stale
        names[str(5000 + i)] = "停止"
    return api.compute_daily(series, benches, CAT, s.DAY, names)


def test_exclusion_limit():
    assert _with_stale(2).outcome.status == "success"
    ok = _with_stale(9)
    assert ok.outcome.reasons == ("price_exclusions",) and len(ok.frame) == 2
    assert len(ok.report["excluded"]) == 9
    ng = _with_stale(10)
    assert ng.outcome.failed and ng.outcome.reasons == ("price_exclusions_exceeded",)
    assert ng.frame.empty


@pytest.mark.parametrize("overall,col,candles,want", [
    (0.01, 0.10, 0, []),
    (0.0101, 0.05, 0, ["metrics_missing"]),
    (0.05, 0.10, 0, ["metrics_missing"]),
    (0.0501, 0.06, 0, ["metrics_missing_exceeded"]),
    (0.005, 0.1001, 0, ["metrics_missing_exceeded"]),
    (0.0, 0.0, 1, ["candle_errors"]),
    (0.0, 0.0, 9, ["candle_errors"]),
    (0.0, 0.0, 10, ["candle_errors_exceeded"]),
])
def test_quality_thresholds(overall, col, candles, want):
    assert daily.judge_quality(overall, {"a": col}, candles) == want


def test_missing_rate_denominator_and_record_only():
    series, benches, names = s.universe(4)
    series["1300"] = s.plain("1300", series["1300"].bars.iloc[-300:])  # beta 2 列が欠損
    res = api.compute_daily(series, benches, CAT, s.DAY, names)
    assert res.report["missing_cells"] == 2
    assert res.report["missing_rate"] == pytest.approx(2 / (4 * 23))
    assert res.report["missing_rate_by_column"]["beta_adjusted_rs_topix"] == 0.25
    assert res.outcome.reasons == ("metrics_missing_exceeded",) and res.frame.empty
    soft = api.compute_daily(series, benches, CAT, s.DAY, names, enforce_quality=False)
    assert soft.outcome.status == "success" and len(soft.frame) == 4
    assert soft.report["quality_gate"] == {"reasons": ["metrics_missing_exceeded"], "enforced": False}


def test_candle_errors_are_counted(monkeypatch):
    series, benches, names = s.universe(11)

    def boom(*_):
        raise ValueError("broken")

    monkeypatch.setattr(daily, "_candle", boom)
    one = api.compute_daily({"1300": series["1300"]}, benches, CAT, s.DAY, names)
    assert one.outcome.reasons == ("candle_errors",)
    assert "broken" in one.report["candle_errors"]["1300"]
    assert one.frame["candle_labels"].isna().all()
    many = api.compute_daily(series, benches, CAT, s.DAY, names)
    assert many.outcome.reasons == ("candle_errors_exceeded",) and many.frame.empty


def test_invalid_inputs():
    series, benches, names = s.universe(2)
    res = api.compute_daily(series, benches, CAT, s.DAY, {"1300": "a", "1301": " "})
    assert res.outcome.reasons == ("input_invalid",) and res.report["unnamed"] == ["1301"]
    assert api.compute_daily({}, benches, CAT, s.DAY, names).outcome.failed
    bad = {"1300": s.plain("1300", series["1300"].bars.iloc[::-1])}
    with pytest.raises(PipelineError) as e:
        api.compute_daily(bad, benches, CAT, s.DAY, names)
    assert e.value.code == "input_invalid"


def test_corrupt_limit_table_stops(monkeypatch):
    series, benches, names = s.universe(1)

    def boom():
        raise ValueError("corrupt")

    monkeypatch.setattr(daily, "get_jpx_limit_table", boom)
    with pytest.raises(PipelineError) as e:
        api.compute_daily(series, benches, CAT, s.DAY, names, enforce_quality=False)
    assert e.value.code == "preflight_failed"


@pytest.mark.parametrize("mode", ["missing", "stale", "empty"])
def test_benchmark_required_on_every_path(mode):
    series, benches, names = s.universe(2)
    frame = api.compute_daily(series, benches, CAT, s.DAY, names).frame
    pre = api.precompute_history(series, benches, CAT, s.DAY)
    n = benches["nikkei"].bars
    bad = {"topix": benches["topix"]}
    if mode != "missing":
        bad["nikkei"] = s.plain("nikkei", n.iloc[:-1] if mode == "stale" else n.iloc[:0])
    kw = dict(set_id=s.SET_ID, run_date=s.DAY, input_id=None, input_sha256=None)
    calls = [
        lambda: api.compute_history(series["1300"], bad, CAT),
        lambda: api.compute_daily(series, bad, CAT, s.DAY, names),
        lambda: api.compute_daily(series, bad, CAT, s.DAY, names, enforce_quality=False),
        lambda: api.compute_daily(series, bad, CAT, s.DAY, names, precomputed=pre),
        lambda: api.build_bundle_parts(frame, series, bad, CAT, **kw),
        lambda: api.build_bundle_parts(frame, series, bad, CAT, precomputed=pre, **kw),
        lambda: api.build_projection(series, bad, CAT, [s.DAY]),
    ]
    if mode != "stale":
        calls.append(lambda: api.precompute_history(series, bad, CAT))
    for call in calls:
        with pytest.raises(PipelineError) as e:
            call()
        assert e.value.code == "benchmark_missing"


def test_perfect_order_censoring():
    series, benches, names = s.universe(2)
    series["1300"] = s.plain("1300", s.bars(1, drift=0.01))
    series["1301"] = s.plain("1301", s.bars(2, drift=-0.01))
    res = api.compute_daily(series, benches, CAT, s.DAY, names)
    assert res.report["perfect_order_censored"] == {"flag": True, "count": 1, "codes": ["1300"]}
    assert res.frame["perfect_order_days"].tolist() == [321, 0]


def test_year_crossing_daily():
    end = date(2027, 1, 4)
    assert calendar.next_session(date(2026, 12, 30)) == end
    series, benches, names = s.universe(2, end=end)
    for day in (date(2026, 12, 30), end):
        res = api.compute_daily(series, benches, CAT, day, names)
        assert res.outcome.status == "success" and set(res.frame["date"]) == {day.isoformat()}
    assert res.frame["price_change_pct"].notna().all()


# ---- 市場全体の急増

def test_market_surge_on_real_days():
    z = pd.read_csv(s.HERE / "surge_z.csv.gz")
    got = {d: api.market_surge(g) for d, g in z.groupby("date")}
    assert [d for d, r in got.items() if r["surge"]] == ["2026-10-29"]
    assert got["2026-10-29"]["ratio"] == pytest.approx(0.38, abs=0.001)
    assert "38%" in got["2026-10-29"]["note"]
    assert all(r["note"] is None for r in got.values() if not r["surge"])


def test_market_surge_boundary():
    f = pd.DataFrame({"z_turnover_60": [2.5] * 3 + [2.0] * 16 + [np.nan]})
    assert api.market_surge(f) == {"ratio": 0.15, "surge": False, "note": None}
    f.loc[3, "z_turnover_60"] = 3.0
    assert api.market_surge(read_csv(csv_bytes(f)))["surge"] is True


# ---- snapshot

def _snap(frame, **kw):
    args = dict(set_id=s.SET_ID, run_date=s.DAY, input_fingerprint="f" * 64, input_id="in-1") | kw
    return api.build_snapshot_parts(frame, CAT, **args)


def test_snapshot_roundtrip_and_idempotency():
    series, benches, names = s.universe(3)
    series["1302"] = s.plain("1302", series["1302"].bars.iloc[-100:])
    frame = api.compute_daily(series, benches, CAT, s.DAY, names, enforce_quality=False).frame
    parts = _snap(frame)
    assert [p.object_kind for p in parts] == ["snapshot", "snapshot_manifest"]
    assert _snap(read_csv(csv_bytes(frame))) == parts
    man = json.loads(parts[1].data)
    assert man["input_id"] == "in-1" and man["row_count"] == 3
    assert man["layer1_input_fingerprint"] == "f" * 64 and man["logical_digest"] == parts[0].logical_digest
    back = api.read_snapshot(parts[0].data)
    assert back.index.name == "code" and str(back["perfect_order_days"].dtype) == "Int64"
    assert pd.isna(back.loc["1302", "perfect_order_days"])
    np.testing.assert_allclose(back["rs31_topix"], frame["rs31_topix"], atol=1e-9)

    store = FakeStore(MetricSet(s.SET_ID, CAT.set_key, CAT.fingerprint, "active"))
    kw = dict(set_id=s.SET_ID, day=s.DAY, profile="snapshot_only", mode="normal", parts=parts,
              input_fingerprint="f" * 64, input_id="in-1", idempotency_key="k")
    g = store.write_generation(**kw)
    assert store.write_generation(**kw).id == g.id
    assert api.read_snapshot(store.read_part(g, "snapshot")).equals(back)


@pytest.mark.parametrize("name,ncols,code,po", [
    ("legacy_flags.parquet", 13, "1301", 0), ("legacy_noflags.parquet", 13, "7200", 10),
    ("legacy_v11.parquet", 23, "1301", 0), ("legacy_snapshot.json", 13, "1301", 0),
])
def test_read_legacy_snapshots(name, ncols, code, po):
    raw = (s.HERE / name).read_bytes()
    got = api.read_snapshot(raw)
    assert len(got.columns) == ncols and got.index[0] == code and got["perfect_order_days"].iloc[0] == po
    assert str(got["perfect_order_days"].dtype) == "Int64"
    assert api.read_snapshot(gz(raw)).equals(got)


def test_read_json_fallback(monkeypatch):
    monkeypatch.setattr(snapshot, "build_snapshot_parquet_bytes", ds._build_snapshot_json_fallback_bytes)
    series, benches, names = s.universe(2)
    frame = api.compute_daily(series, benches, CAT, s.DAY, names).frame
    got = api.read_snapshot(_snap(frame)[0].data)
    assert list(got.columns) == CAT.metric_keys and str(got["perfect_order_days"].dtype) == "Int64"


def test_snapshot_rejects_bad_input():
    series, benches, names = s.universe(2)
    frame = api.compute_daily(series, benches, CAT, s.DAY, names).frame
    for bad in (frame.drop(columns="rs31_topix"), frame.iloc[:0], pd.concat([frame, frame]),
                frame.assign(perfect_order_days=1.5), frame.assign(rs31_topix="abc")):
        with pytest.raises(PipelineError) as e:
            _snap(bad)
        assert e.value.code == "input_invalid"
    with pytest.raises(PipelineError):
        _snap(frame, run_date=date(2026, 12, 28))
    for raw in (b"", b"PAR1xxxx", b"[1]", b'{"schema_version": 1}'):
        with pytest.raises(PipelineError) as e:
            api.read_snapshot(raw)
        assert e.value.code == "input_invalid"
