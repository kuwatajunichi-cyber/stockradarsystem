from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from stockradar.core.codec import gz, sha256
from stockradar.core.outcome import PipelineError
from stockradar.pipeline import daily, migrate, regenerate as rg
from stockradar.pipeline.context import BUNDLE, SNAPSHOT
from stockradar.store.api import DerivedPart, MetricSet
from tests.fixtures.adr006.pipeline import world as w
from tests.fixtures.adr006.pipeline.world import A, B, legacy_csv, legacy_source, releases

pytestmark = pytest.mark.job_integration

NIGHT = 12  # 21:00 JST


def legacy_world(*days):
    W = w.World()
    W.go(w.D1, NIGHT)
    for d in days:
        W.store.put("legacy_input", str(d), gz(legacy_csv(d)))
    return W


def legacy_gen(W, day, profile):
    kinds = [("snapshot", None), ("snapshot_manifest", None)] if profile == SNAPSHOT else [
        ("web_asof_bundle", "topix"), ("web_asof_bundle", "nikkei"), ("web_asof_manifest", None)]
    parts = [DerivedPart(k, b"old", sha256(k.encode()), "x", b) for k, b in kinds]
    return W.store.write_generation(set_id=w.SET.id, day=day, profile=profile, mode="normal", parts=parts,
                                    input_fingerprint="0" * 64, input_id=None, idempotency_key=f"{day}{profile}")


def aligned(W, day):
    inp = W.store.get("daily_input", str(day))
    assert all(W.gen(day, p).input_id == inp.id for p in (SNAPSHOT, BUNDLE))
    for k in rg.PUBLISHED:
        o = W.store.get(k, str(day))
        assert o.meta["input_id"] == inp.id and all(W.store.mirrors(o.id).values())
    return inp


def test_regenerate_replaces_everything():
    W = legacy_world(A, B)
    old = legacy_gen(W, A, SNAPSHOT), legacy_gen(W, A, BUNDLE)
    W.store.put("published_csv", str(A), b"old")
    before = list(W.shared_writes())
    assert rg.regenerate(W.deps).reasons == ("replay_only",)
    assert W.shared_writes() == before
    out = rg.regenerate(W.deps, limit=1, dry_run=False)
    assert not out.failed and out.detail["days"] == [str(A)]
    inp = aligned(W, A)
    assert inp.meta["origin"] == "regenerate" and all(W.store.gens[g.id].status == "superseded" for g in old)
    assert rg.pending_days(W.deps) == [B]
    assert not rg.regenerate(W.again(), dry_run=False).failed
    assert rg.regenerate(W.again(), dry_run=False).reasons == ("already_complete",)
    assert W.store.get("legacy_input", str(A))


def test_regenerated_metrics_match_daily():
    W = w.World(w.D0)
    daily.run_daily(W.deps, w.D0, "normal")
    other = legacy_world(w.D0)
    other.store.put("price_store", "current", W.store.read(W.store.get("price_store", "current")),
                    expected=other.store.get("price_store", "current").sha256)
    other.store.put("index_store", "current", W.store.read(W.store.get("index_store", "current")),
                    expected=other.store.get("index_store", "current").sha256)
    assert not rg.regenerate(other.deps, dry_run=False).failed
    cols = ["code", *W.deps.engine.resolve_catalog(w.SET.fingerprint).metric_keys]
    assert W.frame(w.D0)[cols].equals(other.frame(w.D0)[cols])


def test_regenerate_guards():
    W = legacy_world(A)
    with pytest.raises(PipelineError, match="invalid_request"):
        rg.regenerate(W.deps, limit=11)
    with pytest.raises(PipelineError, match="invalid_request"):
        rg.regenerate(W.go(w.D1, 8), dry_run=False)
    W.go(w.D1, NIGHT).headroom = lambda: 1
    with pytest.raises(PipelineError, match="storage_capacity_exceeded"):
        rg.regenerate(W.deps, dry_run=False)
    legacy_gen(W, B, BUNDLE)
    with pytest.raises(PipelineError, match="input_invalid"):
        rg.regenerate(W.deps)


def test_too_many_lost_rows_stops():
    W = legacy_world()
    W.store.put("legacy_input", str(A), gz(legacy_csv(A, [*w.CODES, *[str(8000 + i) for i in range(10)]])))
    W.store.put("legacy_input", str(B), gz(legacy_csv(B)))
    assert rg.regenerate(W.deps, dry_run=False).reasons == ("price_exclusions_exceeded",)
    assert not W.store.list("daily_input")


def test_interrupted_regeneration_resumes():
    W = legacy_world(A)
    legacy_gen(W, A, BUNDLE)
    W.store.fail_on.add(f"gen:{BUNDLE}")
    assert rg.regenerate(W.deps, dry_run=False).failed
    inp = W.store.get("daily_input", str(A))
    assert rg.pending_days(W.deps) == [A] and W.store.pins
    W.store.fail_on.clear()
    assert not rg.regenerate(W.again(), dry_run=False).failed
    assert aligned(W, A).id == inp.id and not W.store.pins


def test_outside_windows_only_snapshot(monkeypatch):
    old = date(2026, 7, 7)
    W = legacy_world(old)
    W.now = w.at(date(2027, 6, 1), NIGHT)
    monkeypatch.setattr(daily, "in_bundle_window", lambda d, t: False)
    monkeypatch.setattr(rg, "in_bundle_window", lambda d, t: False)
    assert not rg.regenerate(W.deps, dry_run=False).failed
    assert W.gen(old, SNAPSHOT) and not W.gen(old, BUNDLE) and not W.store.list("published_csv")
    assert rg.pending_days(W.deps) == []


@pytest.mark.parametrize("refresh", [True, False])
def test_correct_and_restore(refresh):
    W = w.World(w.D0)
    W.deps.sources = [w.FakeSource("tdnet", status="failed"), W.kabutan]
    daily.run_daily(W.deps, w.D0, "normal")
    cur, gen = aligned(W, w.D0), W.gen(w.D0, BUNDLE)
    with pytest.raises(PipelineError, match="storage_conflict"):
        rg.correct(W.again(), w.D0, "f" * 64)
    W.deps.sources = [W.tdnet, W.kabutan]
    W.store.fail_on.add(f"gen:{SNAPSHOT}")
    assert rg.correct(W.again(), w.D0, cur.sha256, refresh_prices=refresh).failed
    W.store.fail_on.clear()
    assert not rg.correct(W.again(), w.D0, cur.sha256, refresh_prices=refresh).failed  # 同じ訂正の再開
    new = aligned(W, w.D0)
    assert new.id != cur.id and new.meta["replaces"]["sha256"] == cur.sha256
    assert W.frame(w.D0).set_index("code").loc[w.SPIKE, "event_status"] == "found"
    rg.restore_bundle(W.deps, gen.id, W.gen(w.D0, BUNDLE).digest)
    assert W.gen(w.D0, BUNDLE).id == gen.id


def test_correct_without_change_keeps_input():
    W = w.World()
    daily.run_daily(W.deps, w.D1, "normal")
    cur = aligned(W, w.D1)
    assert not rg.correct(W.again(), w.D1, cur.sha256, refresh_prices=False).failed
    assert aligned(W, w.D1).id == cur.id


def test_backfill_shadow_only():
    W = w.World()
    daily.run_daily(W.deps, w.D1, "normal")
    sid = "00000000-0000-4000-8000-000000000002"
    W.store.sets[sid] = MetricSet(sid, "next", w.SET.fingerprint, "shadow")
    with pytest.raises(PipelineError, match="invalid_request"):
        rg.backfill(W.deps, w.SET.id)
    assert rg.backfill(W.deps, sid).reasons == ("replay_only",)
    assert not rg.backfill(W.deps, sid, dry_run=False).failed
    assert W.store.generation(sid, w.D1, SNAPSHOT)
    assert rg.backfill(W.deps, sid, dry_run=False).reasons == ("already_complete",)
    W.store.sets[sid] = replace(W.store.sets[sid], fingerprint="0" * 64)
    with pytest.raises(PipelineError, match="catalog_mismatch"):
        rg.backfill(W.deps, sid)


def test_regenerate_after_set_switch():
    W = w.World()
    daily.run_daily(W.deps, w.D1, "normal")
    old = W.store.get("daily_input", str(w.D1))
    W.store.put("daily_input", old.slot, gz(legacy_csv(w.D1)), meta={**old.meta, "catalog": w.synth.V1},
                expected=old.sha256)  # 旧セットで作った入力
    sid = "00000000-0000-4000-8000-000000000002"
    W.store.sets[sid] = MetricSet(sid, "next", w.synth.V11, "shadow")
    assert not rg.backfill(W.deps, sid, dry_run=False).failed
    W.store.sets[w.SET.id] = replace(w.SET, lifecycle="retired")
    W.store.sets[sid] = replace(W.store.sets[sid], lifecycle="active")
    assert rg.pending_days(W.deps) == [w.D1]
    W.go(w.D1, 12)
    out = rg.regenerate(W.deps, dry_run=False)
    assert not out.failed, out
    inp = W.store.get("daily_input", str(w.D1))
    assert inp.meta["catalog"] == w.synth.V11
    for p in (SNAPSHOT, BUNDLE):
        assert W.store.generation(sid, w.D1, p).input_id == inp.id
    assert rg.pending_days(W.deps) == []


# ---- 移行

def empty_world():
    return w.World(B, seed=False)


def test_migration_end_to_end(tmp_path):
    W, src, rel = empty_world(), legacy_source(), releases(tmp_path)
    with pytest.raises(PipelineError, match="preflight_failed"):
        migrate.build_stores(W.deps, src)
    assert migrate.complete(W.deps, src, dry_run=False).failed and not src.is_complete()
    out = migrate.import_legacy(W.deps, src, rel)
    assert out.detail["counts"] == {"monthly": 2, "inputs": 2, "archived": 2, "skipped": 0}
    assert not W.store.writes
    assert migrate.import_legacy(W.deps, src, rel, dry_run=False).reasons == ("ok",)
    n = len(W.store.writes)
    assert migrate.import_legacy(W.deps, src, rel, dry_run=False).detail["counts"]["skipped"] == 5
    assert len(W.store.writes) == n
    assert migrate.build_stores(W.deps, src).detail["codes"] == len(w.CODES)
    assert migrate.build_stores(W.go(B, 2), src).detail["through"] == str(A)  # 取引中は前営業日まで
    assert not migrate.build_stores(W.go(B), src, dry_run=False).failed
    assert migrate.complete(W.deps, src).reasons == ("replay_only",) and not src.is_complete()
    assert migrate.complete(W.deps, src, dry_run=False).reasons == ("ok",)
    assert migrate.complete(W.deps, src).reasons == ("already_complete",)
    assert not rg.regenerate(W.go(B, NIGHT), dry_run=False).failed
    aligned(W, A)


def test_migration_rejects_tampered_and_missing():
    W, src = empty_world(), legacy_source()
    src.blobs["published/b.csv"] = b"tampered"
    with pytest.raises(PipelineError, match="storage_error"):
        migrate.import_legacy(W.deps, src, None, dry_run=False)
    assert f"input:{B}" in migrate.missing_for_completion(W.deps, src)


def test_pick_caches():
    keys = [("c/fixed.zip", "2026-07-01"), ("c/a.zip", "2026-08-01"), ("c/b.zip", "2026-08-30"),
            ("c/c.zip", "2026-09-01"), ("c/x.json", "2026-09-02")]
    assert migrate.pick_caches(keys, "c/fixed.zip", "c/a.zip") == ["c/fixed.zip", "c/b.zip", "c/c.zip", "c/a.zip"]


def test_prune_releases(tmp_path):
    W, src, rel = empty_world(), legacy_source(), releases(tmp_path)
    c = w.Cli(W, tmp_path)
    c.legacy = src
    migrate.import_legacy(W.deps, src, rel, dry_run=False)
    files = W.store.get("archive", "releases/daily-202612").meta["files"]
    c.releases.data = {"daily-202612": dict(files), "daily-202611": {"x": "y"}, "monthly-20260601-5": {"a": "b"}}
    assert c("prune-releases", "--apply")[0] == 1
    src.mark_complete({})
    assert c("prune-releases", "--apply")[0] == 1 and len(c.releases.data) == 3
    del c.releases.data["daily-202611"]
    assert c("prune-releases")[1]["detail"]["releases"] == ["daily-202612"] and len(c.releases.data) == 2
    assert c("prune-releases", "--apply")[0] == 0 and list(c.releases.data) == ["monthly-20260601-5"]
    assert c("prune-releases", "--apply")[1]["reasons"] == ["already_complete"]
