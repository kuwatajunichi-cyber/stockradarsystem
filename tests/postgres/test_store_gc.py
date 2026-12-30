"""実 Postgres 上の削除・照合・容量・一回限りの削除・撤去。"""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from stockradar.core import calendar
from stockradar.core.codec import gz, sha256
from stockradar.store import audit, cleanup, gc, lifecycle
from stockradar.store.api import ConflictError, StorageError
from stockradar.store.backend import MIGRATED, SHRINK, LedgerBackend
from stockradar.store.blobs import MemoryBlobs
from stockradar.store.legacy import LedgerLegacySource
from tests.postgres import seed
from tests.postgres.harness import REPO_ROOT
from tests.postgres.seed import one
from tests.postgres.store_contract import FP, Env, write

pytestmark = pytest.mark.postgres_integration

NOW = datetime.now(timezone.utc)
TODAY = calendar.today_jst(NOW)
RETIRE = (REPO_ROOT / "supabase" / "retirement" / "retire_legacy.sql").read_text(encoding="utf-8")


def later(days: float) -> datetime:
    return NOW + timedelta(days=days)


def status(pg: Any, ident: str, table: str = "storage_objects") -> str | None:
    return one(pg, f"SELECT status FROM {table} WHERE id = %s", ident)


def migrate(store: Any) -> None:
    store.put("price_store", "current", b"p")
    store.put("monthly", "2026-12", b"m")
    LedgerLegacySource(store).mark_complete({"by": "test"})


def claim(store: Any, section: str, ident: str, st: str, now: datetime = NOW) -> dict[str, Any]:
    be = LedgerBackend(store)
    rid = str(uuid.uuid4())
    be.start(rid, now, "gc", 1)
    return be.claim(rid, now, [{"section": section, "id": ident, "status": st}])


def versions(store: Any, n: int) -> list[Any]:
    out = [store.put("price_store", "current", b"v0")]
    for i in range(1, n):
        out.append(store.put("price_store", "current", f"v{i}".encode(), expected=out[-1].sha256))
    return out


# ---------------------------------------------------------------- 日次削除

def test_gc_lifecycle_and_prune(env: Env, pg: Any) -> None:
    s = env.store
    vs = versions(s, 6)
    old = (TODAY - timedelta(days=200)).isoformat()
    pub = s.put("published_csv", old, b"csv")
    s.record_mirror(pub.id, "r2", True)
    art = s.put("run_artifact", "daily-1-1/x", b"a")

    assert gc.run_gc(s, later(20), dry_run=True).detail["planned"] == 4
    assert status(pg, art.id) == "committed" and one(pg, "SELECT count(*) FROM storage_gc_runs") == 0

    out = gc.run_gc(s, later(20), dry_run=False)
    assert out.status == "success", out
    assert out.detail["purged"] == 4
    assert [status(pg, v.id) for v in vs] == ["purged", "purged", *["superseded"] * 3, "committed"]
    assert vs[0].key not in s.blobs.data and vs[2].key in s.blobs.data
    assert pg.execute("SELECT purging_at IS NOT NULL, purged_at IS NOT NULL, purge_run_id::text FROM storage_objects "
                      "WHERE id = %s", (art.id,)).fetchone() == (True, True, out.detail["run_id"])
    assert one(pg, "SELECT purged FROM storage_gc_runs") == 4
    assert audit.run_audit(s, later(20)).status == "success"

    # 同じ内容を削除後に書き直せる（X21）
    assert s.put("run_artifact", "daily-1-1/x", b"a").id != art.id

    gc.run_gc(s, later(100), dry_run=False)
    assert status(pg, art.id) == "purged"
    out = gc.run_gc(s, later(111), dry_run=False)
    assert out.detail["pruned"]["storage_objects"] == 4
    assert status(pg, art.id) is None and one(pg, "SELECT count(*) FROM mirror_deliveries") == 0
    assert one(pg, "SELECT sum(row_count) FROM storage_prune_log WHERE table_name = 'storage_objects'") == 4


def test_gc_generations_and_references(env: Env, pg: Any) -> None:
    s = env.store
    day = TODAY - timedelta(days=1830)
    inp = s.put("daily_input", day.isoformat(), gz(b"i"))
    g1 = write(env, day=day, input_id=inp.id)
    g2 = write(env, "b", day=day, mode="reconcile", expected=g1.digest, input_id=inp.id)
    assert claim(s, "objects", inp.id, "committed")["skipped"][0]["reason"] == "referenced"
    s.pin(g2.id, "h", later(30))
    out = gc.run_gc(s, later(10), dry_run=False)
    assert out.detail["purged"] == 1 and out.detail["protected"] == {"pinned": 1, "referenced": 1}
    assert status(pg, g1.id, "derived_generation_runs") == "purged"
    s.unpin("h")
    out = gc.run_gc(s, later(10), dry_run=False)
    assert out.detail["purged"] == 2, out
    assert status(pg, inp.id) == "purged" and not s.blobs.data
    out = gc.run_gc(s, later(101), dry_run=False)
    assert out.detail["pruned"] == {"derived_object_index": 4}
    assert status(pg, inp.id) == "purged"  # 世代の記録が残る間は保護


def test_partial_failure_resumes(env: Env, pg: Any) -> None:
    s = env.store
    a, b = (s.put("run_artifact", f"r/{i}", b"x") for i in "ab")
    s.blobs.fail_delete.add(a.key)
    out = gc.run_gc(s, later(15), dry_run=False)
    assert out.reasons == ("gc_partial_failure",)
    assert (status(pg, a.id), status(pg, b.id)) == ("purging", "purged")
    with pytest.raises(ConflictError):
        s.pin(a.id, "h", later(30))
    s.blobs.fail_delete.clear()
    assert gc.run_gc(s, later(15), dry_run=False).detail["by_kind"] == {"run_artifact:resume": 1}
    assert status(pg, a.id) == "purged"


def test_protections_in_sql(env: Env, pg: Any) -> None:
    s = env.store
    vs = versions(s, 2)
    assert claim(s, "objects", vs[1].id, "committed")["skipped"][0]["reason"] == "current"  # F48
    assert claim(s, "objects", vs[0].id, "committed")["skipped"][0]["reason"] == "changed"
    s.pin(vs[0].id, "h", later(1))
    assert claim(s, "objects", vs[0].id, "superseded")["skipped"][0]["reason"] == "pinned"
    s.unpin("h")
    m = s.put("monthly", "2020-01", b"m")
    assert claim(s, "objects", m.id, "committed")["skipped"][0]["reason"] == "latest"
    rid = s.start_run("daily.yml", 42, 1, TODAY, "normal", None)
    art = s.put("run_artifact", "daily-42-1/x", b"a")
    assert claim(s, "objects", art.id, "committed")["skipped"][0]["reason"] == "running"
    assert rid
    # 成果物が揃うまで入力の価格ストアを保護する
    inp = s.put("daily_input", TODAY.isoformat(), gz(b"i"), meta={"price_store_id": vs[0].id, "set_id": env.active})
    assert claim(s, "objects", vs[0].id, "superseded")["skipped"][0]["reason"] == "in_use"
    for p in ("snapshot_only", "web_asof"):
        write(env, profile=p, day=TODAY, input_id=inp.id)
    for k in ("published_csv", "published_xlsx"):
        s.put(k, TODAY.isoformat(), b"x", meta={"input_id": inp.id})
    assert claim(s, "objects", vs[0].id, "superseded")["claimed"]


def test_expired_pending(env: Env, pg: Any) -> None:
    oid = str(uuid.uuid4())
    env.store.rpc("store_begin_object", p_id=oid, p_kind="quality", p_slot="2026-12-28", p_key="quality/daily/x",
                  p_sha256=FP, p_size=1, p_meta={}, p_expected=None, p_idempotency_key=None)
    assert gc.run_gc(env.store, later(2), dry_run=False).detail["expired_pending"] == 1
    assert pg.execute("SELECT status, failure_code FROM storage_objects").fetchone() == ("orphan", "expired")
    with pytest.raises(ConflictError):
        env.store.rpc("store_commit_object", p_id=oid)
    assert gc.run_gc(env.store, later(10), dry_run=False).detail["purged"] == 1


def test_table_retention(env: Env, pg: Any) -> None:
    for i, age in enumerate((401, 399)):
        pg.execute("INSERT INTO download_grants (created_at_utc, request_id, actor_ref, operation, ttl_seconds, "
                   "mint_result, reason_code) VALUES (%s, %s, 'a', 'get', 60, 'denied', 'x')", (later(-age), str(i)))
    free, held = seed.legacy_run(pg, 1), seed.legacy_run(pg, 2)
    seed.legacy_artifact(pg, held, "runs/daily/2/a")
    be = LedgerBackend(env.store)
    res = be.prune(NOW, {"download_grants": 1})  # 下限より短くはできない
    assert res["download_grants"] == 1 and one(pg, "SELECT request_id FROM download_grants") == "1"
    res = be.prune(seed.OLD + timedelta(days=1900), lifecycle.prune_rules())
    assert res["runs"] == 1
    assert status(pg, free, "runs") is None and status(pg, held, "runs") == "success"
    assert all(isinstance(v, int) or v == "absent" for v in res.values()), res


def test_extra_retention(env: Env, pg: Any) -> None:
    pg.execute("CREATE TABLE extra_log (id int, owner text, at timestamptz)")
    pg.execute("INSERT INTO extra_log SELECT i, 'u', now() FROM generate_series(1, 5) i")
    pg.execute("INSERT INTO storage_retention_extra VALUES ('extra_log', ARRAY['id'], ARRAY['owner'], NULL, 2)")
    assert LedgerBackend(env.store).prune(NOW, {})["extra_log"] == 3
    assert pg.execute("SELECT id FROM extra_log ORDER BY id").fetchall() == [(4,), (5,)]


# ---------------------------------------------------------------- 旧索引（X19）

def test_legacy_gc_gated(env: Env, pg: Any) -> None:
    s = env.store
    run = seed.legacy_run(pg, 1)
    key = "runs/daily/2026-08-03/1/artifacts/x/a.zip"
    aid = seed.legacy_artifact(pg, run, key)
    pid, pkey = seed.legacy_publish(pg, run, "2026-08-03")
    cid = seed.legacy_cache(pg, "cache/ohlc-store-zip-v2/objects/a.zip", b"c")
    for k in (key, key.replace("artifacts/x/a.zip", "manifests/x.json"), pkey):
        s.blobs.seed(k, b"abc")
    now = datetime(2027, 1, 10, tzinfo=timezone.utc)

    out = gc.run_gc(s, now, dry_run=False)
    assert out.detail["protected"] == {"legacy_gate": 2} and len(s.blobs.data) == 3
    assert claim(s, "legacy", f"artifact_index:{aid}", "legacy")["skipped"][0]["reason"] == "legacy_gate"

    src = LedgerLegacySource(s)
    with pytest.raises(ConflictError):
        src.mark_complete({})
    assert src.rows("publish_status")[0]["object_key"] == pkey and src.read(pkey) == b"abc"
    assert [k for k, _ in src.keys("published/")] == [pkey]
    with pytest.raises(StorageError):
        src.rows("runs")
    migrate(s)
    assert src.is_complete()
    with pytest.raises(StorageError):
        s.set_marker(MIGRATED, None)
    assert claim(s, "legacy", f"cache_index:{cid}", "legacy")["skipped"][0]["reason"] == "cleanup_only"

    assert gc.run_gc(s, now, dry_run=False).detail["purged"] == 2
    assert not any(k.startswith(("runs/", "published/")) for k in s.blobs.data)
    assert one(pg, "SELECT purge_state FROM publish_status WHERE id = %s", pid) == "purged"
    assert src.rows("publish_status") == []


# ---------------------------------------------------------------- 照合と容量

def test_audit_and_capacity(env: Env, pg: Any) -> None:
    s = env.store
    o = s.put("quality", "2026-12-28", b"12345")
    write(env, profile="web_asof")
    assert audit.run_audit(s, NOW).status == "success"
    assert audit.capacity_headroom(s, now=NOW) == 8 * lifecycle.GB - sum(map(len, s.blobs.data.values()))

    seed.legacy_cache(pg, "cache/ohlc-store-zip-v2/objects/gone.zip", b"1234567890")
    s.blobs.seed("derived-series/x", b"zz")
    del s.blobs.data[o.key]
    out = audit.run_audit(s, later(1))
    assert set(out.reasons) == {"audit_mismatch", "audit_unowned"}
    assert out.detail["legacy_missing"] == 1 and "derived-series/x" in s.blobs.data
    real = sum(map(len, s.blobs.data.values()))
    assert audit.capacity_headroom(s, now=later(1)) == 9 * lifecycle.GB - real - 5  # X31

    cfg = json.loads(json.dumps(lifecycle.load()))
    cfg["capacity"].update(warn_gb=1e-9, shrink_gb=2e-9)
    assert audit.check_capacity(s, later(1), cfg=cfg).detail["level"] == "critical"
    assert SHRINK in s.markers()
    assert audit.check_capacity(s, later(1)).detail["bundle_shrink"] is False
    assert SHRINK not in s.markers()


# ---------------------------------------------------------------- 一回限りの削除

def run_cleanup(s: Any, m: dict[str, Any], now: datetime = NOW, **kw: Any) -> Any:
    h = cleanup.manifest_hash(m)
    kw.setdefault("approve", h)
    return cleanup.apply(s, m, h, now, **kw)


def test_cleanup_old_caches(env: Env, pg: Any, tmp_path: Path) -> None:
    s = env.store
    base = "cache/ohlc-store-zip-v2/"
    keys = [f"{base}objects/{i}.zip" for i in range(4)]
    for i, k in enumerate(keys):
        s.blobs.seed(k, k.encode(), seed.OLD + timedelta(days=i))
        if i < 3:
            seed.legacy_cache(pg, k, k.encode(), pointer=i == 0)
    s.blobs.seed(base + "ohlc_store.zip", b"fixed", seed.OLD)
    m = cleanup.build_plan(s, "old_caches", NOW)
    assert m["count"] == 2 and m["kept"] == sorted([keys[0], keys[3], base + "ohlc_store.zip"])
    assert run_cleanup(s, m).reasons == ("preflight_failed",)
    migrate(s)
    assert run_cleanup(s, m, approve=None).detail["dry_run"] is True
    assert run_cleanup(s, m, approve="0" * 64).reasons == ("invalid_request",)
    assert keys[1] in s.blobs.data

    plan_file = tmp_path / "p.json"
    assert cleanup.main(["plan", "old_caches", "--out", str(plan_file)], store=s, now=NOW) == 0
    _, h = cleanup.load_manifest(plan_file)
    assert cleanup.main(["apply", str(plan_file), "--approve", h, "--limit", "1"], store=s, now=NOW) == 0
    assert s.rpc("store_capacity")["old_caches_pending"] is True
    assert cleanup.main(["apply", str(plan_file), "--approve", h], store=s, now=NOW) == 0
    assert keys[1] not in s.blobs.data and keys[2] not in s.blobs.data and keys[0] in s.blobs.data
    assert s.rpc("store_capacity")["old_caches_pending"] is False

    rest = cleanup.build_plan(s, "old_caches", NOW, include_kept=True)
    assert run_cleanup(s, rest).status == "success"
    assert not list(s.blobs.list(base))


def test_cleanup_legacy_rows_and_objects(env: Env, pg: Any) -> None:
    s = env.store
    migrate(s)
    seed.legacy_monthly(pg)
    stray = "derived-inputs/snapshots/trade-date=2026-08-03/x.csv"
    s.blobs.seed(stray, b"x")
    with pytest.raises(Exception, match="legacy prefix"):
        cleanup.build_plan(s, "legacy_objects", NOW, prefixes=["derived-inputs/"])
    m = cleanup.build_plan(s, "legacy_objects", NOW, prefixes=["derived-inputs/snapshots/trade-date="])
    s.blobs.seed(stray, b"changed")
    assert run_cleanup(s, m).failed
    m = cleanup.build_plan(s, "legacy_objects", NOW, prefixes=["derived-inputs/snapshots/trade-date="])
    assert run_cleanup(s, m).detail["deleted"] == 1
    m = cleanup.build_plan(s, "legacy_rows", NOW, tables=["monthly_snapshots"])
    assert run_cleanup(s, m).detail["purged"] == 1
    assert run_cleanup(s, m).detail["purged"] == 0  # 再実行は無害


def _series_key(prefix: str, gen: str, data: bytes, name: str = "series") -> str:
    return f"{prefix}symbol=1301/year=2026/generation={gen}/{name}-sha256={sha256(data)}.json.gz"


def test_cleanup_unindexed_series(env: Env, pg: Any, tmp_path: Path) -> None:
    s = env.store
    prefix = lifecycle.load()["cleanup"]["unindexed_series"]["prefixes"][0]
    gen = str(uuid.uuid4())
    keys = []
    for i in range(3):
        data = f"d{i}".encode()
        keys.append(_series_key(prefix, gen, data))
        s.blobs.seed(keys[-1], data, seed.OLD)
    fresh = _series_key(prefix, gen, b"new")
    s.blobs.seed(fresh, b"new", datetime(2026, 10, 1, tzinfo=timezone.utc))

    def index(kind: str, key: str, data: bytes) -> None:
        seed.insert_legacy(pg, "INSERT INTO derived_object_index (object_kind, metric_set_version_id, instrument_code,"
                               " series_year, object_key, logical_digest, byte_sha256, size_bytes, "
                               "layer1_input_fingerprint, writer_workflow, status, committed_at_utc) "
                               "VALUES (%s, %s, '1301', 2026, %s, %s, %s, %s, %s, 'w', 'committed', now())",
                           kind, env.active, key, sha256(data), sha256(data), len(data), FP)

    index("series", keys[0], b"d0")
    m = cleanup.build_plan(s, "unindexed_series", NOW)
    assert sorted(o[0] for o in m["objects"]) == sorted(keys[1:])
    assert run_cleanup(s, m, later(8)).failed  # 退避なし
    dests = [tmp_path / "a", tmp_path / "b"]
    m = cleanup.create_backup(s, m, dests, NOW)
    assert run_cleanup(s, m, later(6), dests=dests).failed  # 待機期間
    shard = next(dests[1].glob("*.tar"))
    good = shard.read_bytes()
    shard.write_bytes(good[:-1] + b"!")
    assert run_cleanup(s, m, later(8), dests=dests).failed
    shard.write_bytes(good)

    man = json.dumps({"object_sha256": sha256(b"d1")}).encode()
    mk = _series_key(prefix, gen, man, "manifest")
    s.blobs.seed(mk, man, seed.OLD)
    index("series_manifest", mk, man)
    assert run_cleanup(s, m, later(8), dests=dests).failed  # committed manifest が参照
    seed.insert_legacy(pg, "DELETE FROM derived_object_index WHERE object_key = %s", mk)
    del s.blobs.data[mk]

    out = run_cleanup(s, m, later(8), dests=dests)
    assert out.status == "success" and out.detail["deleted"] == 2, out
    assert set(s.blobs.data) == {keys[0], fresh}
    assert cleanup.restore(dests[0], tmp_path / "r") == 2
    assert (tmp_path / "r" / keys[1]).read_bytes() == b"d1"


def test_retirement(pg_cluster: Any, tmp_path: Path) -> None:
    import psycopg

    blobs = MemoryBlobs()
    ids: dict[str, str] = {}
    day = date(2026, 8, 20)

    def before(f: Any, conn: Any) -> None:
        if f.name.startswith("031"):
            ids["set"] = seed.add_set(conn)
            seed.add_set(conn, "retired", set_id=seed.SAMPLE_SET, fingerprint=sha256(ids["set"].encode()))
            ids["gen"] = seed.legacy_generation(conn, blobs, ids["set"], day, series=3)
            seed.legacy_generation(conn, blobs, ids["set"], day, profile="series_only", series=1)
            seed.legacy_generation(conn, blobs, seed.SAMPLE_SET, day, seed="t", series=1)
            seed.legacy_monthly(conn)

    blobs.seed("derived-inputs/monthly-new-core/x.json", b"{}")
    db = pg_cluster.create_fresh(before=before)
    s = seed.open_ledger(db)
    s.blobs = blobs
    try:
        with db.connect() as pg:
            with pytest.raises(psycopg.Error, match="refused"):
                pg.execute(RETIRE)
            pg.execute("ROLLBACK")
            migrate(s)
            with pytest.raises(psycopg.Error, match="refused"):
                pg.execute(RETIRE)
            pg.execute("ROLLBACK")
            with pytest.raises(ConflictError):
                s.rpc("store_retire_claim", p_sha256=FP, p_ids=[])

            m = cleanup.build_plan(s, "retirement", NOW)
            assert len(m["rows"]) == 7 and len(m["objects"]) == 1
            dests = [tmp_path / "a", tmp_path / "b"]
            m = cleanup.create_backup(s, m, dests, NOW)
            out = run_cleanup(s, m, dests=dests)
            assert out.status == "success", out
            assert len(blobs.data) == 4  # 残る snapshot 2 + 台帳 2

            pg.execute(RETIRE)
            pg.execute(RETIRE)  # 再実行しても壊れない
            assert one(pg, "SELECT to_regclass('public.latest_derived_observations')") is None
            assert one(pg, "SELECT count(*) FROM derived_object_index") == 2
            assert one(pg, "SELECT count(*) FROM metric_set_versions") == 1
            assert one(pg, "SELECT count(*) FROM pg_proc WHERE proname LIKE 'store_retire%'") == 0
            with pytest.raises(psycopg.errors.UniqueViolation):
                seed.add_set(pg, "shadow", fingerprint=sha256(ids["set"].encode()))
            # 撤去後も通常の処理が動く
            env = Env(s, ids["set"], "", "")
            write(env, day=TODAY)
            assert not gc.run_gc(s, later(200), dry_run=False).failed
            assert audit.run_audit(s, later(200)).status == "success"
    finally:
        s.close()
        db.drop()
