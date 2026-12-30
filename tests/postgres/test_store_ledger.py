"""LedgerStore 固有の保証（障害、同時実行、権限、遷移、旧世代）。"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import date, timedelta
from typing import Any

import pytest

from stockradar.core.codec import gz, sha256
from stockradar.core.outcome import Outcome
from stockradar.store import lifecycle, rules
from stockradar.store.api import ConflictError, StorageError
from stockradar.store.blobs import MemoryBlobs
from stockradar.store.ledger import LedgerStore
from stockradar.store.transport import PostgrestTransport, PsycopgTransport, TransientError
from tests.postgres import seed
from tests.postgres.seed import one
from tests.postgres.store_contract import DAY, FP, Env, parts, write

pytestmark = pytest.mark.postgres_integration


class Flaky:
    """指定した RPC を、実行前（before）または実行後（after）に失敗させる。"""

    def __init__(self, inner: Any):
        self.inner = inner
        self.before: dict[str, int] = {}
        self.after: dict[str, int] = {}
        self.hook: dict[str, Any] = {}
        self.calls: list[str] = []

    def call(self, name: str, params: Any) -> Any:
        self.calls.append(name)
        if name in self.hook:
            self.hook.pop(name)()
        if self.before.get(name, 0) > 0:
            self.before[name] -= 1
            raise TransientError("lost request")
        res = self.inner.call(name, params)
        if self.after.get(name, 0) > 0:
            self.after[name] -= 1
            raise TransientError("lost response")
        return res

    def close(self) -> None:
        self.inner.close()


@pytest.fixture
def flaky(env: Env) -> Flaky:
    f = Flaky(env.store.transport)
    env.store.transport = f
    return f


def _do(env: Env, kind: str, idem: str = "k") -> Any:
    if kind == "object":
        return env.store.put("quality", "2026-12-28", b"x", idempotency_key=idem)
    return write(env, idem=idem)


def _states(pg: Any, kind: str) -> list[tuple[str, str | None]]:
    t = "storage_objects" if kind == "object" else "derived_generation_runs"
    return pg.execute(f"SELECT status, failure_code FROM {t} ORDER BY status").fetchall()


# ---------------------------------------------------------------- 障害（F27, F28, F34）

@pytest.mark.parametrize("kind", ["object", "generation"])
def test_retry_after_lost_response(env: Env, flaky: Flaky, pg: Any, kind: str) -> None:
    flaky.after = {f"store_begin_{kind}": 1, f"store_commit_{kind}": 1}
    assert _do(env, kind).status == "committed"
    assert _states(pg, kind) == [("committed", None)]


@pytest.mark.parametrize("kind", ["object", "generation"])
def test_commit_survives_when_all_responses_lost(env: Env, flaky: Flaky, pg: Any, kind: str) -> None:
    flaky.after = {f"store_commit_{kind}": 3}
    assert _do(env, kind).status == "committed"
    assert f"store_abort_{kind}" in flaky.calls
    assert _states(pg, kind) == [("committed", None)]


@pytest.mark.parametrize("kind", ["object", "generation"])
@pytest.mark.parametrize("stage,code", [("begin", "begin_unknown"), ("commit", "commit_unknown"),
                                        ("upload", "upload_failed")])
def test_failures_leave_no_pending(env: Env, flaky: Flaky, pg: Any, kind: str, stage: str, code: str) -> None:
    if stage == "begin":
        flaky.after = {f"store_begin_{kind}": 3}
    elif stage == "commit":
        flaky.before = {f"store_commit_{kind}": 3}
    else:
        env.store.blobs.fail_put.add("")
    with pytest.raises(StorageError):
        _do(env, kind)
    assert _states(pg, kind) == [("orphan", code)]
    env.store.blobs.fail_put.clear()
    # 失敗した試行の冪等キーは再利用できる
    assert _do(env, kind).status == "committed"


@pytest.mark.parametrize("kind", ["object", "generation"])
def test_pending_left_when_abort_fails_is_resumed_or_expired(env: Env, flaky: Flaky, pg: Any, kind: str) -> None:
    flaky.before = {f"store_commit_{kind}": 3, f"store_abort_{kind}": 3}
    with pytest.raises(StorageError):
        _do(env, kind)
    assert _states(pg, kind) == [("pending", None)]
    assert _do(env, kind).status == "committed"
    assert _states(pg, kind) == [("committed", None)]


def test_generation_failure_detail_and_children(env: Env, pg: Any) -> None:
    env.store.blobs.fail_put.add("derived-snapshots/")
    with pytest.raises(StorageError):
        write(env)
    code, detail = pg.execute("SELECT failure_code, failure_detail FROM derived_generation_runs").fetchone()
    assert code == "upload_failed" and "injected" in detail
    assert pg.execute("SELECT DISTINCT status, orphaned_at IS NOT NULL FROM derived_object_index").fetchall() == [
        ("orphan", True)]


# ---------------------------------------------------------------- 同時実行（F26）

@pytest.mark.parametrize("kind", ["object", "generation"])
def test_concurrent_commit_one_winner(env: Env, flaky: Flaky, pg: Any, pg_db: Any, kind: str) -> None:
    other = seed.open_ledger(pg_db)
    rival = Env(other, env.active, env.shadow, env.retired)
    won: list[Any] = []
    flaky.hook[f"store_commit_{kind}"] = lambda: won.append(
        other.put("quality", "2026-12-28", b"rival") if kind == "object" else write(rival, "rival"))
    try:
        with pytest.raises(ConflictError):
            _do(env, kind)
    finally:
        other.close()
    assert won and _states(pg, kind) == [("committed", None), ("orphan", "conflict")]


def test_concurrent_same_content_returns_winner(env: Env, flaky: Flaky, pg_db: Any) -> None:
    other = seed.open_ledger(pg_db)
    won: list[Any] = []
    flaky.hook["store_commit_generation"] = lambda: won.append(write(Env(other, env.active, "", "")))
    try:
        assert write(env).id == won[0].id
    finally:
        other.close()


def test_parallel_writers(env: Env, pg: Any, pg_db: Any) -> None:
    stores = [seed.open_ledger(pg_db) for _ in range(4)]
    barrier = threading.Barrier(len(stores))
    results: list[str] = []

    def run(i: int) -> None:
        barrier.wait()
        try:
            write(Env(stores[i], env.active, "", ""), f"s{i}")
            results.append("ok")
        except ConflictError:
            results.append("conflict")

    ts = [threading.Thread(target=run, args=(i,)) for i in range(len(stores))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    for s in stores:
        s.close()
    assert sorted(results) == ["conflict"] * 3 + ["ok"]
    assert one(pg, "SELECT count(*) FROM derived_generation_runs WHERE status = 'committed'") == 1


# ---------------------------------------------------------------- 許可表と派生（F16, F36, F50）

def test_registry_matches_rules(pg: Any) -> None:
    assert dict(pg.execute("SELECT kind, prefix FROM storage_kinds").fetchall()) == {
        k: v[0] for k, v in rules.KINDS.items()}
    assert {(p, m): life for p, m, life in pg.execute("SELECT * FROM derived_write_policy")} == rules.WRITE_POLICY
    got: dict[str, set[tuple[str, str | None]]] = {}
    for p, k, b in pg.execute("SELECT * FROM derived_profile_parts"):
        got.setdefault(p, set()).add((k, b or None))
    assert got == {k: set(v) for k, v in rules.PROFILE_PARTS.items()}


def test_policy_rechecked_at_commit(env: Env, flaky: Flaky, pg: Any) -> None:
    flaky.hook["store_commit_generation"] = lambda: pg.execute(
        "UPDATE metric_set_versions SET lifecycle_status = 'retired' WHERE id = %s", (env.shadow,))
    with pytest.raises(ConflictError):
        write(env, mode="backfill", set_id=env.shadow)
    assert _states(pg, "generation") == [("orphan", "conflict")]


def test_replaced_generation_is_superseded(env: Env, pg: Any) -> None:
    rid = env.store.start_run("daily.yml", 5, 1, DAY, "normal", None)
    inp = env.store.put("daily_input", DAY.isoformat(), gz(b"a"))
    g1 = write(env, input_id=inp.id)
    write(env, profile="web_asof", input_id=inp.id)  # 同じ実行で両方書ける
    assert one(pg, "SELECT count(*) FROM derived_object_index WHERE generation_id = %s", g1.id) == 2
    assert str(one(pg, "SELECT source_run_id FROM derived_generation_runs WHERE id = %s", g1.id)) == rid
    g2 = write(env, "b", mode="reconcile", expected=g1.digest, input_id=inp.id)
    assert pg.execute("SELECT status, superseded_by::text, superseded_at IS NOT NULL FROM derived_generation_runs "
                      "WHERE id = %s", (g1.id,)).fetchone() == ("superseded", g2.id, True)
    assert pg.execute("SELECT DISTINCT status FROM derived_object_index WHERE generation_id = %s",
                      (g1.id,)).fetchall() == [("superseded",)]
    assert env.store.generation_by_id(g1.id).objects == g1.objects


def test_input_must_be_committed(env: Env) -> None:
    a = env.store.put("daily_input", DAY.isoformat(), gz(b"a"))
    env.store.put("daily_input", DAY.isoformat(), gz(b"b"), expected=a.sha256)
    with pytest.raises(ConflictError):
        write(env, input_id=a.id)
    with pytest.raises(StorageError):
        env.store.put("daily_input", "2026-12-29", b"plain")


def test_restore_requires_blobs(env: Env) -> None:
    g1 = write(env)
    g2 = write(env, "b", mode="reconcile", expected=g1.digest)
    del env.store.blobs.data[g1.objects[0]["key"]]
    with pytest.raises(StorageError):
        env.store.restore_generation(g1.id, g2.digest)


def test_restore_retry(env: Env, flaky: Flaky) -> None:
    g1 = write(env)
    g2 = write(env, "b", mode="reconcile", expected=g1.digest)
    flaky.after = {"store_restore_generation": 1}
    assert env.store.restore_generation(g1.id, g2.digest).id == g1.id


# ---------------------------------------------------------------- 一覧（F33）

def test_more_than_1000_rows(env: Env, pg: Any) -> None:
    pg.execute("""INSERT INTO storage_objects (id, kind, slot, object_key, sha256, size_bytes)
                  SELECT gen_random_uuid(), 'run_artifact', 'r/' || lpad(i::text, 5, '0'), 'runs/r/' || i, %s, 1
                  FROM generate_series(1, 1205) i""", (FP,))
    pg.execute("UPDATE storage_objects SET status = 'committed', committed_at = now()")
    rows = env.store.list("run_artifact")
    assert len(rows) == 1205 and rows[-1].slot == "r/01205"
    assert len(env.store.select("storage_objects", kind="run_artifact")) == 1205
    assert len(env.store.select("storage_objects", slot={"gte": "r/01200", "lt": "r/01203"})) == 3
    assert len(env.store.select("storage_objects", slot=["r/00001", "r/00002"], failure_code=None)) == 2
    with pytest.raises(StorageError):
        env.store.select("storage_objects", nope=1)
    with pytest.raises(StorageError):
        env.store.select("no_such_table")


def test_pagination_small_pages(env: Env) -> None:
    env.store.page_size = 2
    for i in range(5):
        write(env, day=DAY - timedelta(days=i))
        env.store.start_run("w", i, 1, DAY - timedelta(days=i), "normal", None)
    assert len(env.store.generations(env.active, "snapshot_only")) == 5
    assert len(env.store.select("ops_runs_by_day")) == 5
    assert len(env.store.select("derived_write_policy")) == 5


# ---------------------------------------------------------------- 実行（F34, F58, F60）

def test_run_columns_and_views(env: Env, pg: Any) -> None:
    s = env.store
    r = s.start_run("daily.yml", 7, 2, DAY, "recover", "daily:x")
    assert s.start_run("daily.yml", 7, 2, DAY, "recover", "daily:x") == r
    with pytest.raises(ConflictError):
        s.start_run("daily.yml", 7, 2, DAY, "normal", "daily:x")
    with pytest.raises(StorageError):
        s.rpc("finalize_run", p_run_id=r, p_status="failed", p_reason_codes=[])
    s.finish_run(r, Outcome.of(["gc_backlog"], v=float("nan"), d=DAY))
    row = s.select("runs", id=r)[0]
    assert (row["status"], row["reason_codes"], row["outcome_version"], row["run_attempt"], row["mode"],
            row["slot_id"]) == ("degraded", ["gc_backlog"], 2, 2, "recover", "daily:x")
    assert row["outcome_detail"] == {"v": None, "d": DAY.isoformat()}
    s.finish_run(s.start_run("daily.yml", 8, 1, DAY, "normal", None), Outcome.of())
    v = s.select("ops_runs_success_rate_30d")[0]
    assert (v["n_success"], v["n_degraded"], v["n_terminal"]) == (1, 1, 2)
    assert float(v["success_rate"]) == 0.5 and float(v["delivery_rate"]) == 1
    assert s.select("ops_runs_by_day", status="degraded")[0]["reason_codes"] == ["gc_backlog"]
    # 旧形式の滞留 run も閉じられる
    old = seed.legacy_run(pg, 99, status="running")
    assert [x["id"] for x in s.running_runs()] == [old]
    s.finish_run(old, Outcome.of(["stale_run"]))
    assert s.running_runs() == []


# ---------------------------------------------------------------- 保護（F39, F47）

def test_direct_delete_and_truncate_forbidden(env: Env, pg: Any, pg_db: Any) -> None:
    import psycopg

    o = env.store.put("quality", "2026-12-28", b"x")
    write(env)
    run = seed.legacy_run(pg, 1)
    seed.legacy_artifact(pg, run, "runs/daily/1/a")
    seed.legacy_publish(pg, run, "2026-08-03")
    seed.legacy_cache(pg, "cache/ohlc-store-zip-v2/objects/a.zip", b"a", pointer=True)
    seed.legacy_monthly(pg)
    tables = ["storage_objects", "derived_object_index", "derived_generation_runs", "runs", "artifact_index",
              "cache_index", "cache_pointers", "monthly_snapshots", "publish_status"]
    with pg_db.connect() as svc:
        svc.execute("SET ROLE service_role")
        for t in tables:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                svc.execute(f"DELETE FROM {t}")
            with pytest.raises(psycopg.Error) as e:
                pg.execute(f"DELETE FROM {t}")
            assert e.value.sqlstate == "SR403"
            with pytest.raises(psycopg.Error):
                pg.execute(f"TRUNCATE {t} CASCADE")
    assert {r[0] for r in pg.execute(
        "SELECT confdeltype::text FROM pg_constraint WHERE contype='f' AND confrelid='runs'::regclass")} == {"r"}
    with pytest.raises(psycopg.Error, match="illegal transition"):
        pg.execute("UPDATE storage_objects SET status = 'pending' WHERE id = %s", (o.id,))
    with pytest.raises(psycopg.Error, match="immutable"):
        pg.execute("UPDATE storage_objects SET object_key = 'quality/daily/x' WHERE id = %s", (o.id,))
    with pytest.raises(psycopg.Error, match="read-only"):
        pg.execute("UPDATE cache_index SET status = 'committed'")
    with pytest.raises(psycopg.Error, match="illegal"):
        pg.execute("UPDATE derived_object_index SET status = 'orphan', orphaned_at = now()")


def test_grants_and_rls(pg: Any) -> None:
    fns = pg.execute("""SELECT p.proname, p.prosecdef, p.proconfig IS NOT NULL,
        has_function_privilege('anon', p.oid, 'execute'), has_function_privilege('authenticated', p.oid, 'execute'),
        has_function_privilege('service_role', p.oid, 'execute')
        FROM pg_proc p WHERE pronamespace = 'public'::regnamespace
        AND (proname LIKE 'store\\_%' OR proname = 'finalize_run')""").fetchall()
    assert len(fns) > 40
    for name, secdef, cfg, anon, auth, svc in fns:
        assert cfg and not anon and not auth, name
        assert svc == (not name.startswith("store__")), name
        if svc and name != "store_select":
            assert secdef, name
    assert one(pg, "SELECT count(*) FROM pg_proc WHERE proname LIKE 'delete_orphan_derived%'") == 0
    for fn in ("commit_fixed_cache", "commit_cache_pointer_cas", "begin_derived_generation",
               "commit_derived_generation", "commit_monthly_snapshot_with_backfill_request"):
        assert pg.execute("SELECT DISTINCT has_function_privilege('service_role', oid, 'execute') FROM pg_proc "
                          "WHERE proname = %s", (fn,)).fetchall() == [(False,)], fn
    own = [t for t, e in lifecycle.load()["tables"].items() if e["owner"] == "store" and e["retention"] != "legacy"]
    for t in [*own, "mirror_deliveries"]:
        assert one(pg, "SELECT relrowsecurity FROM pg_class WHERE oid = %s::regclass", t), t
        assert not one(pg, "SELECT has_table_privilege('authenticated', %s, 'select')", t), t
        assert not one(pg, "SELECT has_table_privilege('service_role', %s, 'insert,update,delete,truncate')", t), t


def test_discovered_tables_match_database(pg: Any) -> None:
    real = {r[0] for r in pg.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}
    assert real == lifecycle.discover_tables()


def test_adopt(env: Env) -> None:
    key = "derived-inputs/snapshots/trade-date=2026-08-03/in.csv"
    env.store.blobs.seed(key, b"old")
    with pytest.raises(StorageError):
        env.store.adopt("legacy_input", "2026-08-03", key, expected_sha256=sha256(b"no"))
    o = env.store.adopt("legacy_input", "2026-08-03", key)
    assert o.key == key and env.store.read(o) == b"old"
    assert env.store.adopt("legacy_input", "2026-08-03", key).id == o.id


def test_over_postgrest(env: Env, pg_db: Any) -> None:
    """PostgREST 相当の中継を挟んでも同じ結果になる。"""
    import httpx

    inner = PsycopgTransport(pg_db.dsn)

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["apikey"] == "k"
        try:
            return httpx.Response(200, content=json.dumps(inner.call(req.url.path.rsplit("/", 1)[1],
                                                                     json.loads(req.content))))
        except ConflictError as e:
            return httpx.Response(500, json={"code": "SR409", "message": f"storage_conflict: {e.detail}"})

    s = LedgerStore(PostgrestTransport("https://x.test", "k", client=httpx.Client(
        transport=httpx.MockTransport(handler))), MemoryBlobs())
    try:
        o = s.put("quality", "2026-12-28", b"a")
        assert s.get("quality", "2026-12-28") == o and s.get("quality", "2026-12-29") is None
        with pytest.raises(ConflictError):
            s.put("quality", "2026-12-28", b"b")
        assert write(Env(s, env.active, "", "")).status == "committed"
    finally:
        inner.close()


# ---------------------------------------------------------------- 旧世代の移行

def test_legacy_generations(pg_cluster: Any) -> None:
    blobs = MemoryBlobs()
    ids: dict[str, str] = {}
    d2 = date(2026, 12, 25)

    def before(f: Any, conn: Any) -> None:
        if not f.name.startswith("031"):
            return
        sid = ids["set"] = seed.add_set(conn)
        ids["old"] = seed.legacy_generation(conn, blobs, sid, DAY, seed="o", obj_status="orphan")
        ids["cur"] = seed.legacy_generation(conn, blobs, sid, DAY, seed="c", age=1, series=2)
        ids["fail"] = seed.legacy_generation(conn, blobs, sid, d2, status="failed", obj_status="orphan")
        ids["pend"] = seed.legacy_generation(conn, blobs, sid, d2, status="pending", obj_status="pending")
        ids["web"] = seed.legacy_generation(conn, blobs, sid, DAY, profile="web_asof")
        ids["series"] = seed.legacy_generation(conn, blobs, sid, d2, profile="series_only", series=1)
        ids["run"] = seed.legacy_run(conn, 1, status="failed")

    db = pg_cluster.create_fresh(before=before)
    s = seed.open_ledger(db)
    s.blobs = blobs
    try:
        with db.connect() as pg:
            sid = ids["set"]
            g = s.generation(sid, DAY, "snapshot_only")
            assert g is not None and g.id == ids["cur"] and g.profile == "snapshot_only" and g.input_id is None
            assert g.digest == rules.generation_digest(parts("snapshot_only", "c"))
            assert [x.id for x in s.generations(sid, "snapshot_only")] == [g.id]
            assert s.read_part(g, "snapshot") == parts("snapshot_only", "c")[0].data
            assert s.generation(sid, DAY, "web_asof").id == ids["web"]  # type: ignore[union-attr]
            st = {str(i): (a, b) for i, a, b in pg.execute(
                "SELECT id, status, failure_code FROM derived_generation_runs")}
            assert st[ids["old"]] == ("superseded", None)
            assert st[ids["fail"]] == ("orphan", "legacy_unspecified")
            assert st[ids["pend"]] == ("orphan", "abandoned")
            assert one(pg, "SELECT reason_codes FROM runs WHERE id = %s", ids["run"]) == ["legacy_unspecified"]
            env = Env(s, sid, "", "")
            new = write(env, "n", mode="reconcile", expected=g.digest)
            assert s.generation_by_id(g.id).status == "superseded"
            # 旧系列の行には触れない
            assert one(pg, "SELECT count(*) FROM derived_object_index WHERE generation_id = %s "
                           "AND object_kind = 'series' AND status = 'committed'", g.id) == 2
            assert s.restore_generation(g.id, new.digest).digest == g.digest
    finally:
        s.close()
        db.drop()


def test_unknown_ids(env: Env) -> None:
    with pytest.raises(StorageError):
        env.store.get_by_id("not-a-uuid")
    with pytest.raises(StorageError):
        env.store.restore_generation(str(uuid.uuid4()), FP)
