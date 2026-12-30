"""日ごとの計算入力の入口と、一括実行と単日実行の等価性。移行時の上場廃止確認と作り直し。"""
from __future__ import annotations

import ast
import io
import zipfile
from dataclasses import replace
from datetime import date
from functools import lru_cache
from pathlib import Path

import pandas as pd
import pytest

from stockradar.core import bundle_codec, calendar
from stockradar.core.codec import gz
from stockradar.core.outcome import PipelineError
from stockradar.ops.schedule import load_schedule
from stockradar.pipeline import checks, daily, inputs, migrate, preflight, regenerate as rg
from stockradar.pipeline.context import BUNDLE, SNAPSHOT, unpack_json
from stockradar.prices import api as prices
from stockradar.prices.config import to_day
from stockradar.prices.model import Mismatch, Quarantine
from stockradar.prices.quarantine import OPERATOR_HOLD
from stockradar.store.api import MetricSet
from tests.fixtures.adr006.pipeline import world as w

pytestmark = pytest.mark.job_integration
DAYS = calendar.sessions(date(2026, 12, 21), w.B)
MID = DAYS[3]
CAT = w.engine.resolve_catalog(w.SET.fingerprint)
SHADOW = "00000000-0000-4000-8000-000000000002"


@lru_cache(maxsize=1)
def base_stores():
    raw = {k: v.copy() for k, v in w.market().items()}
    df = raw["6003"]
    df.loc[str(MID):, ["Open", "High", "Low", "Close"]] /= 2
    df.loc[str(MID):, "Volume"] *= 2
    acts = {"6002": [(DAYS[2], "dividend", 30.0)], "6003": [(MID, "split", 2.0)],
            "1475.T": [(DAYS[4], "dividend", 20.0)]}
    p = prices.FakeProvider.from_raw(raw, acts, now=w.B)
    a = prices.build_initial(w.CODES, p, now=w.at(w.B))
    b = prices.update_index(None, w.B, p, now=w.at(w.B))
    assert not a.outcome.failed and not b.outcome.failed
    return a.store, b.store


def quarantine(st, code, day, kind="moderate"):
    d = to_day(day) if day else 0
    st.quarantine[(code, d)] = Quarantine(code, d, kind, 0.7, to_day(w.B), to_day(w.B), "active")


def mismatch(st, code, day, kind="price_mismatch"):
    d = to_day(day)
    st.mismatches[(code, "m1")] = Mismatch(code, "m1", kind, d, d, to_day(w.B), "open", "refresh_error")


CASES = {
    "quarantine": lambda st: quarantine(st, "6001", MID),
    "hold": lambda st: quarantine(st, "6004", None, OPERATOR_HOLD),
    "unverified": lambda st: mismatch(st, "6002", MID),
    "unverified_all": lambda st: mismatch(st, "6003", MID, "action_mismatch"),
}


def put(W, kind, store):
    cur = W.store.get(kind, "current")
    return W.store.put(kind, "current", store.to_bytes(), expected=cur.sha256 if cur else None)


def make_world(case=None, days=DAYS):
    ps, ix = base_stores()
    st = ps._state().copy()
    if case:
        CASES[case](st)
    W = w.World()
    W.go(w.D1, 12)
    put(W, "price_store", prices.PriceStore(st))
    put(W, "index_store", ix)
    for d in days:
        W.store.put("legacy_input", str(d), gz(w.legacy_csv(d)))
    return W


def outputs(W, day):
    snap = W.deps.engine.read_snapshot(W.store.read_part(W.gen(day, SNAPSHOT), "snapshot"))
    bundles = {}
    for b in ("topix", "nikkei"):
        x = bundle_codec.unpack(W.store.read_part(W.gen(day, BUNDLE), "web_asof_bundle", b))
        x.pop("input", None)
        bundles[b] = x
    return W.frame(day), snap, bundles, W.store.get("daily_input", str(day)).meta["input_fingerprint"]


def same(a, b):
    pd.testing.assert_frame_equal(a[0], b[0])
    pd.testing.assert_frame_equal(a[1], b[1], check_exact=True)
    assert a[2:] == b[2:]


def test_only_inputs_module_reads_series():
    names = {"load_series", "load_view", "load_range", "load_benchmarks", "load_benchmark_range", "action_days"}
    for f in Path(inputs.__file__).parent.glob("*.py"):
        if f.name == "inputs.py":
            continue
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            assert not (isinstance(n, ast.Attribute) and n.attr in names), f"{f.name}:{n.lineno}"


@pytest.mark.parametrize("case", list(CASES))
def test_batch_equals_single_day(case):
    many, one = make_world(case), make_world(case)
    assert not rg.regenerate(many.deps, dry_run=False).failed
    for d in DAYS:
        assert not rg.regenerate(one.again(), d, d, dry_run=False).failed
        same(outputs(many, d), outputs(one, d))


def test_cache_is_segmented_and_used():
    ps, ix = base_stores()
    W = w.World()
    batch = inputs.Batch(W.deps, CAT, ps, ix, DAYS, w.CODES)
    assert batch.segments == [DAYS[:4], DAYS[4:]]
    names = {c: c for c in w.CODES}
    for d in DAYS:
        got = batch.load(w.CODES, d)
        cache = batch.cache(d)
        a = w.engine.compute_daily(got.series, got.benchmarks, CAT, d, names, precomputed=cache)
        b = w.engine.compute_daily(got.series, got.benchmarks, CAT, d, names)
        pd.testing.assert_frame_equal(a.frame, b.frame, check_exact=True)
        assert a.report == b.report and cache.misses == 0


def test_split_points_do_not_matter(monkeypatch):
    a, b = make_world("quarantine"), make_world("quarantine")
    assert not rg.regenerate(a.deps, dry_run=False).failed
    real = inputs.segments
    monkeypatch.setattr(inputs, "segments", lambda days, cuts: real(days, [DAYS[1], DAYS[5]]))
    assert not rg.regenerate(b.deps, dry_run=False).failed
    for d in DAYS:
        same(outputs(a, d), outputs(b, d))


def test_loss_reasons_recorded_and_empty_day_fails():
    W = make_world("quarantine", [DAYS[0], MID])
    assert not rg.regenerate(W.deps, dry_run=False).failed
    q = unpack_json(W.store.read(W.store.get("quality", str(MID))))
    assert q["lost_reasons"] == {"6001": "quarantined"}
    assert "6001" in set(W.frame(DAYS[0])["code"])

    W = make_world(None, [DAYS[0], MID])
    st = base_stores()[0]._state().copy()
    for c in w.CODES:
        quarantine(st, c, MID)
    put(W, "price_store", prices.PriceStore(st))
    for kw in ({}, {"start": MID, "end": MID}):
        out = rg.regenerate(W.again(), **kw)
        assert out.failed and out.reasons[0] == "input_invalid"
        assert out.detail["stages"][str(MID)]["detail"]["lost_reasons"] == dict.fromkeys(w.CODES, "quarantined")


def test_backfill_and_correct_share_loss_check(monkeypatch):
    W = make_world(None, [DAYS[0], MID])
    assert not rg.regenerate(W.deps, dry_run=False).failed
    W.store.sets[SHADOW] = MetricSet(SHADOW, "next", w.SET.fingerprint, "shadow")
    st = base_stores()[0]._state().copy()
    mismatch(st, "6002", MID)
    put(W, "price_store", prices.PriceStore(st))
    dry = rg.backfill(W.again(), SHADOW)
    assert dry.detail["stages"][str(MID)]["detail"]["lost_reasons"] == {"6002": "unverified"}
    real = inputs.cfg()
    monkeypatch.setattr(inputs, "cfg", lambda: {**real, "regenerate": {**real["regenerate"], "max_missing_rows": 0}})
    cur = W.store.get("daily_input", str(MID))
    for out in (rg.backfill(W.again(), SHADOW), rg.backfill(W.again(), SHADOW, dry_run=False),
                rg.correct(W.again(), MID, cur.sha256, refresh_prices=False)):
        assert out.failed and out.reasons[0] == "price_exclusions_exceeded"
    assert not W.store.generation(SHADOW, MID, SNAPSHOT)
    monkeypatch.setattr(inputs, "cfg", lambda: real)
    out = rg.backfill(W.again(), SHADOW, dry_run=False)
    assert out.detail["stages"][str(MID)]["detail"]["lost"] == ["6002"]


@pytest.mark.parametrize("case,code,why", [("quarantine", "6001", "quarantined"),
                                           ("unverified", "6002", "unverified")])
def test_projection_keeps_days_before_block(case, code, why):
    W = make_world(case)
    assert not rg.regenerate(W.deps, dry_run=False).failed
    proj, _, _ = checks.project(W.deps, codes=w.CODES)
    rows = proj[proj["code"] == code].set_index("date")["reason"]
    assert rows[:str(DAYS[2])].isna().all() and set(rows[str(MID):]) == {why}
    rec, _ = w.engine.projection_quality(proj, elapsed=1.0, snapshots=None)
    assert rec["suspended_rate"] == 0 and rec["blocked"]["rows"] == len(DAYS) - 3
    assert rec["rows_by_reason"][why] == len(DAYS) - 3


def test_daily_rejects_unsettled_day():
    W = w.World()
    out = daily.run_daily(W.go(w.D1, 2), w.D1, "normal")
    assert out.reasons == ("invalid_request",) and not W.store.list("daily_input")


def test_daily_schedule_after_settlement():
    sched = load_schedule()
    preflight.check_settle_schedule(sched, prices.settle_minutes(), w.D1)
    with pytest.raises(ValueError, match="before prices settle"):
        preflight.check_settle_schedule(sched, prices.settle_minutes() + 1, w.D1)
    job = sched.job_for_workflow("daily.yml")
    early = replace(sched, jobs={**sched.jobs, job.id: replace(job, hour=job.hour - 1)})
    with pytest.raises(ValueError):
        preflight.check_settle_schedule(early, 15, w.D1)
    assert "jpx" in preflight.SOURCES["regenerate.yml"]


# ---- 移行

def imported(extra="9998"):
    W, src = w.World(w.B, seed=False), w.legacy_source()
    migrate.import_legacy(W.deps, src, None, dry_run=False)
    W.store.put("legacy_input", str(w.A), gz(w.legacy_csv(w.A, [*w.CODES, extra])))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for c in w.CODES:
            z.writestr(f"{c}.csv", w.market()[c].loc[:str(w.B)].rename_axis("Date").to_csv())
        z.writestr(f"{extra}.csv", w.market()["6002"].loc[:"2026-07-31"].rename_axis("Date").to_csv())
    src.blobs["cache/ohlc-store-zip-v2/objects/sha256=a.zip"] = buf.getvalue()
    return W, src


def test_build_needs_fresh_delistings_first():
    W, src = imported()
    W.deps.delisted_fetcher = w.selection.FakeFetcher({})
    for dry in (True, False):
        with pytest.raises(PipelineError, match="preflight_failed"):
            migrate.build_stores(W.deps, src, dry_run=dry)
    assert not W.deps.provider.calls


def test_build_failure_saves_nothing():
    W, src = imported("9997")
    before = list(W.shared_writes())
    out = migrate.build_stores(W.deps, src, dry_run=False)
    assert out.reasons == ("price_build_incomplete",) and out.detail["incomplete_sample"][0]["code"] == "9997"
    assert W.shared_writes() == before


def test_completion_checks_legacy_basis():
    W, src = imported()
    assert not migrate.build_stores(W.deps, src, dry_run=False).failed
    assert migrate.missing_for_completion(W.deps, src) == []
    m = W.store.get("monthly", "2026-12")
    W.store.put("monthly", "2026-12", w.selection.pack_monthly(w.members([*w.CODES, "9998"]), {}),
                expected=m.sha256)
    assert migrate.missing_for_completion(W.deps, src) == ["legacy_in_universe:9998"]
    W.deps.selection.seed_delisted(W.store, replace=True)
    assert migrate.missing_for_completion(W.deps, src) == ["delisted_list:coverage"]


def test_completion_uses_universe_after_patch():
    W, src = imported("9996")
    W.deps.delisted_fetcher = w.delisted_site([(w.A, "9996")])
    out = migrate.build_stores(W.deps, src, dry_run=False)
    assert not out.failed, out
    m = W.store.get("monthly", "2026-12")
    codes = [*w.CODES, "9996", *(str(7000 + i) for i in range(60))]
    W.store.put("monthly", "2026-12", w.selection.pack_monthly(w.members(codes), {}), expected=m.sha256)
    assert "9996" in w.selection.resolve_universe(W.store, w.B).frame["code"].tolist()
    before = list(W.shared_writes())
    assert migrate.missing_for_completion(W.deps, src) == []
    assert W.shared_writes() == before
    preview = w.selection.preview_patch(W.store, w.B)
    assert preview.meta["removed"] == ["9996"]
    assert not w.selection.run_patch(W.store, w.B, fetcher=W.deps.delisted_fetcher).failed
    assert w.selection.resolve_universe(W.store, w.B).frame["code"].tolist() == preview.frame["code"].tolist()


def test_rebuild_before_completion(tmp_path):
    W, src = imported()
    with pytest.raises(PipelineError, match="invalid_request"):
        migrate.rebuild_stores(W.deps, src, "x")
    old = migrate.build_stores(W.deps, src, dry_run=False).detail["price_store"]
    with pytest.raises(PipelineError, match="storage_conflict"):
        migrate.rebuild_stores(W.deps, src, "f" * 64)
    assert migrate.rebuild_stores(W.deps, src, old).reasons == ("replay_only",)
    c = w.Cli(W, tmp_path)
    c.legacy = src
    W.go(w.D0)
    assert c("status")[1]["detail"]["stores"]["price_store"] == old
    code, out = c("regenerate", "migrate-rebuild", f"--expected={old}", "--apply")
    assert code == 0, out
    new = W.store.get("price_store", "current")
    assert new.sha256 != old and new.meta["replaces"] == old
    assert migrate.rebuild_stores(W.deps, src, old, dry_run=False).reasons == ("already_complete",)
    src.mark_complete({})
    with pytest.raises(PipelineError, match="invalid_request"):
        migrate.rebuild_stores(W.deps, src, new.sha256)
    src.marker = None
    W.store.put("daily_input", str(w.A), gz(w.legacy_csv(w.A)))
    with pytest.raises(PipelineError, match="invalid_request"):
        migrate.rebuild_stores(W.deps, src, new.sha256)
