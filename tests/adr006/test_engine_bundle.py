"""Web バンドル（F44, F99）。"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date

import numpy as np
import pandas as pd
import pytest

from stockradar.core import bundle_codec, calendar
from stockradar.core.codec import csv_bytes, read_csv, sha256
from stockradar.core.outcome import PipelineError
from stockradar.core.settings import repo_root
from stockradar.engine import api
from stockradar.storage import web_asof_bundle as wb
from stockradar.store.rules import check_generation
from tests.fixtures.adr006.engine import synth as s

pytestmark = pytest.mark.unit
CAT = s.catalog()
LAYOUT = json.loads((s.HERE / "legacy_bundle_layout.json").read_text())
GOOD = "https://www.release.tdnet.info/inbs/140120261218599265.pdf"


def enrich(frame):
    f = frame.copy()
    f["event_cause_type"] = ""
    f["research_prompt_block"] = ""
    for i in (1, 2, 3):
        for k in ("title", "url", "source", "score"):
            f[f"event_news_{i}_{k}"] = ""
    f["event_status"] = "not_target"
    f.loc[0, ["event_cause_type", "research_prompt_block", "event_news_1_title", "event_news_1_url",
              "event_status"]] = ["A", '{"a":1}', " 決算短信 ", GOOD, "found"]
    f.loc[1, ["event_cause_type", "research_prompt_block", "event_news_1_title", "event_status"]] = [
        "C", '{"a":2}', "材料不明・需給起因疑い", "none"]
    return f


@pytest.fixture(scope="module")
def world():
    series, benches, names = s.universe(4)
    bars = series["1303"].bars
    series["1303"] = s.plain("1303", bars.drop(bars.index[-10]))
    frame = api.compute_daily(series, benches, CAT, s.DAY, names, enforce_quality=False).frame
    return series, benches, names, enrich(frame)


def build(world, frame=None, **kw):
    series, benches, _, f = world
    args = dict(set_id=s.SET_ID, run_date=s.DAY, input_id="in-1", input_sha256="a" * 64) | kw
    return api.build_bundle_parts(f if frame is None else frame, series, benches, CAT, **args)


def unpack(parts):
    return {p.benchmark: bundle_codec.unpack(p.data) for p in parts if p.benchmark}


def test_layout_matches_legacy(world):
    parts, out = build(world)
    assert out.status == "success" and out.detail["last_bar_mismatches"] == 0
    assert out.detail["encoding"] == {"topix": "columnar_v1", "nikkei": "columnar_v1"}
    assert check_generation("web_asof", "normal", "active", parts, None, None) == "create"
    b = unpack(parts)["topix"]
    assert set(LAYOUT["top"]) <= set(b)
    assert b["axis_dates"] == LAYOUT["axis"] and b["csv_source"] == "enriched_csv"
    assert all(list(r) == [*LAYOUT["row"], "event_status"] for r in b["rows"])
    assert all(list(v) == LAYOUT["series"] for v in b["series"].values())
    wb.validate_web_asof_bundle(b)
    schema = json.loads((repo_root() / "docs/contracts/web_asof_bundle.schema.json").read_text("utf-8"))
    assert set(b) <= set(schema["properties"])
    assert set(b["rows"][0]) <= set(schema["properties"]["rows"]["items"]["properties"])
    man = json.loads(parts[-1].data)
    assert man["schema_id"] == "web_asof_manifest_v1"
    assert [o["byte_sha256"] for o in man["objects"]] == [sha256(p.data) for p in parts[:2]]


def test_values_rounding_and_gaps(world):
    series, benches, _, f = world
    b = unpack(build(world)[0])
    for bench in ("topix", "nikkei"):
        row = b[bench]["rows"][0]
        assert row["rs63"] == round(f.loc[0, f"rs63_{bench}"], 6)
        assert row["beta_adjusted_rs"] == round(f.loc[0, f"beta_adjusted_rs_{bench}"], 6)
        assert isinstance(row["perfect_order_days"], float)
    hist = api.compute_history(series["1300"], benches, CAT).iloc[-60:]
    assert b["topix"]["series"]["1300"]["rs31"] == [round(v, 6) for v in hist["rs31_topix"]]
    gap = b["topix"]["series"]["1303"]["z_turnover_60"]
    assert gap[-10] is None and gap[-11] is not None


def test_last_bar_is_csv_value(world):
    f = world[3].copy()
    f.loc[0, "rs31_topix"] = 0.1234567
    parts, out = build(world, f)
    b = unpack(parts)["topix"]
    assert b["rows"][0]["rs31"] == b["series"]["1300"]["rs31"][-1] == 0.123457
    assert out.detail["last_bar_mismatch_codes"] == ["1300"]


def test_csv_input_and_plain_encoding_are_equivalent(world):
    a, _ = build(world)
    b, out = build(world, read_csv(csv_bytes(world[3].iloc[::-1])), columnar=False)
    assert [p.logical_digest for p in a] == [p.logical_digest for p in b]
    assert out.reasons == ("ok",) and out.detail["encoding"]["topix"] == "plain"
    assert list(unpack(b)["topix"])[:9] == LAYOUT["top"]


def test_encoding_fallback(world):
    f = world[3].copy()
    f.loc[0, "z_turnover_60"] = 1e12
    parts, out = build(world, f)
    assert out.reasons == ("bundle_encoding_fallback",) and out.status == "success"
    assert unpack(parts)["topix"]["rows"][0]["z_turnover_60"] == 1e12


def test_events_and_urls(world):
    f = world[3].copy()
    f.loc[0, ["event_news_2_title", "event_news_2_url"]] = ["偽", "javascript:alert(1)"]
    f.loc[0, ["event_news_3_title", "event_news_3_url"]] = ["外部", "https://evil.example.com/x"]
    parts, out = build(world, f)
    rows = unpack(parts)["topix"]["rows"]
    assert rows[0]["event_news_bundle"] == [{"title": "決算短信", "url": GOOD}, {"title": "偽"}, {"title": "外部"}]
    assert rows[1]["event_news_bundle"] == [{"title": "材料不明・需給起因疑い"}]
    assert rows[2]["event_news_bundle"] is None and rows[2]["research_prompt_block"] is None
    assert [r["event_status"] for r in rows] == ["found", "none", "not_target", "not_target"]
    assert out.detail["rejected_urls"] == 2
    legacy = unpack(build(world, world[3].drop(columns="event_status"))[0])["topix"]["rows"]
    assert [r["event_status"] for r in legacy] == ["found", "none", "not_target", "not_target"]


def test_extras(world):
    cov = {"sources": {"tdnet": "complete"}, "lookback_days": 20, "cutoff": "15:30"}
    ctx = {"ratio": 0.4, "surge": True, "note": "注記"}
    src = {"id": "other", "sha256": "b" * 64}
    b = unpack(build(world, extra={"event_coverage": cov, "market_context": ctx, "input": src})[0])["nikkei"]
    assert (b["event_coverage"], b["market_context"], b["input"]) == (cov, ctx, src)
    d = unpack(build(world)[0])["topix"]
    assert "event_coverage" not in d and d["input"] == {"id": "in-1", "sha256": "a" * 64}
    assert d["market_context"] == api.market_surge(world[3])
    assert "input" not in unpack(build(world, input_id=None, input_sha256=None)[0])["topix"]
    for bad in ({"unknown": {}}, {"event_coverage": {}}, {"input": {"id": 1}}):
        with pytest.raises(PipelineError):
            build(world, extra=bad)


def test_rejects_invalid_frames(world):
    series, benches, names, f = world
    cases = [f.assign(name=["a", "", "c", "d"]), f.assign(name=None), f.drop(columns="name"),
             f.drop(columns="rs31_topix"), f.drop(columns="link_kabutan"), f.drop(columns="price_text"),
             f.drop(columns="event_news_2_url"),
             f.iloc[:0], f.assign(event_status="maybe"), f.assign(date="2026-12-28")]
    for bad in cases:
        with pytest.raises(PipelineError) as e:
            build(world, bad)
        assert e.value.code == "input_invalid"
    with pytest.raises(PipelineError) as e:
        build(({k: v for k, v in series.items() if k != "1300"}, benches, names, f))
    assert e.value.code == "input_invalid"
    with pytest.raises(PipelineError) as e:
        api.build_bundle_parts(f, series, benches, s.catalog(s.V1), set_id=s.SET_ID, run_date=s.DAY,
                               input_id=None, input_sha256=None)
    assert e.value.code == "catalog_mismatch"


def test_quality_failures(world, monkeypatch):
    f = world[3].copy()
    f.loc[0, "rs_sma75_nikkei"] = np.nan
    parts, out = build(world, f)
    assert parts == [] and out.reasons == ("bundle_failed",)
    monkeypatch.setattr(wb, "GZIP_MAX_BYTES", 100)
    parts, out = build(world)
    assert parts == [] and out.failed


def test_short_history_is_outside_sma_denominator(world):
    series, benches, names, _ = world
    series = {**series, "1304": s.plain("1304", series["1300"].bars.iloc[-50:])}
    f = api.compute_daily(series, benches, CAT, s.DAY, {**names, "1304": "新規"}, enforce_quality=False).frame
    parts, out = build((series, benches, names, f))
    assert not out.failed and out.detail["event_columns_absent"]
    row = unpack(parts)["topix"]["rows"][-1]
    assert row["rs_sma75"] is None and row["event_status"] == "not_collected"


def test_axis_crosses_year():
    end = date(2027, 1, 4)
    series, benches, names = s.universe(2, end=end)
    f = api.compute_daily(series, benches, CAT, end, names).frame
    b = unpack(build((series, benches, names, f), run_date=end)[0])["topix"]
    assert b["axis_dates"][-2:] == ["2026-12-30", "2027-01-04"] and len(b["axis_dates"]) == 60
    assert all(v is not None for v in b["series"]["1300"]["rs252"])
    with pytest.raises(PipelineError):
        api.bundle_axis(date(2027, 1, 1))


def test_precomputed_matches_per_day():
    series, benches, names = s.universe(3)
    raw = {c: x.bars for c, x in series.items()}
    ev = ({500: 2.0}, {490: 0.05, 510: 0.03})
    full = {c: s.adjusted(c, r, *ev) for c, r in raw.items()}
    days = [calendar.shift(s.DAY, -k) for k in (40, 15, 0)]
    pre = api.precompute_history(full, benches, CAT, days[0])
    for d in days:
        n = int(raw["1300"].index.searchsorted(pd.Timestamp(d), side="right"))
        asof = {c: s.adjusted(c, r, *ev, upto=n) for c, r in raw.items()}
        bcut = {k: v.at(d) for k, v in benches.items()}
        one = api.compute_daily(asof, bcut, CAT, d, names).frame
        many = api.compute_daily(asof, bcut, CAT, d, names, precomputed=pre).frame
        pd.testing.assert_frame_equal(one, many, check_exact=True)
        a = unpack(build((asof, bcut, names, one), run_date=d)[0])
        b = unpack(build((asof, bcut, names, one), run_date=d, precomputed=pre)[0])
        assert a == b


def test_precomputed_is_only_a_cache(world):
    series, benches, names, _ = world
    pre = api.precompute_history(series, benches, CAT, s.DAY)
    other = {**series, "1300": s.plain("1300", s.bars(77))}
    args = (other, benches, names, world[3])
    assert unpack(build(args, precomputed=pre)[0]) == unpack(build(args)[0])
    assert pre.misses == 1 and pre.hits == len(series) - 1
    with pytest.raises(PipelineError) as e:
        api.compute_daily(series, benches, s.catalog(s.V1), s.DAY, names, precomputed=pre)
    assert e.value.code == "catalog_mismatch"
    early = calendar.shift(s.DAY, -100)
    pd.testing.assert_frame_equal(api.compute_daily(series, benches, CAT, early, names, precomputed=pre).frame,
                                  api.compute_daily(series, benches, CAT, early, names).frame, check_exact=True)
    # 空の系列や欠けた銘柄を事前計算で補わない
    assert api.compute_daily({}, benches, CAT, s.DAY, names, precomputed=pre).outcome.reasons == ("input_invalid",)
    with pytest.raises(PipelineError) as e:
        build(({k: v for k, v in series.items() if k != "1300"}, benches, names, world[3]), precomputed=pre)
    assert e.value.code == "input_invalid"


@pytest.mark.parametrize("what", ["Open", "High", "Low", "Close", "Volume", "scale", "split_scale"])
def test_precomputed_requires_exact_match(world, what):
    series, benches, names, _ = world
    pre = api.precompute_history(series, benches, CAT, s.DAY)
    x = series["1300"]
    bars, scale, split = x.bars.copy(), x.scale.copy(), x.split_scale.copy()
    if what == "scale":
        scale[10] *= 1 + 1e-12
    elif what == "split_scale":
        split[10] *= 1 + 1e-12
    else:
        bars.iloc[10, bars.columns.get_loc(what)] *= 1 + 1e-12
    changed = {**series, "1300": replace(x, bars=bars, scale=scale, split_scale=split)}
    api.compute_daily(changed, benches, CAT, s.DAY, names, precomputed=pre)
    assert pre.misses == 1
