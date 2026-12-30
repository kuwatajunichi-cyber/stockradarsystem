"""ADR-006 K8 の migration（045-047）を実 Postgres で検証する自己完結テスト。"""
from __future__ import annotations

import json
import os
import threading
import uuid
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.postgres_integration

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "supabase" / "migrations"
DSN = os.environ.get("STOCKRADAR_TEST_PG_DSN", "").strip()

BOOTSTRAP = """
GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON FUNCTIONS TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO anon, authenticated, service_role;
CREATE SCHEMA auth;
CREATE TABLE auth.users (id uuid PRIMARY KEY DEFAULT gen_random_uuid());
CREATE TABLE public.runs (workflow text, status text, started_at_utc timestamptz);
CREATE TABLE public.derived_object_index (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  object_kind text NOT NULL,
  metric_set_version_id uuid NOT NULL,
  trade_date date,
  benchmark text,
  generation_id uuid,
  object_key text NOT NULL,
  byte_sha256 text,
  status text NOT NULL DEFAULT 'pending'
);
"""
ROLES = """
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN CREATE ROLE anon NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
    CREATE ROLE service_role NOLOGIN BYPASSRLS;
  END IF;
END $$;
"""


def _files() -> list[Path]:
    wanted = ("017_", "019_", "026_", "045_", "046_", "047_", "048_", "049_")
    return [p for p in sorted(MIGRATIONS.glob("*.sql")) if p.name.startswith(wanted)]


@pytest.fixture(scope="module")
def db() -> Iterator[str]:
    if not DSN:
        pytest.skip("STOCKRADAR_TEST_PG_DSN is not set")
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    host = str(conninfo_to_dict(DSN).get("host") or "localhost")
    if host not in {"127.0.0.1", "localhost", "::1", "postgres"} and not host.startswith("/"):
        pytest.fail("STOCKRADAR_TEST_PG_DSN must point to a local test server")
    name = f"sr_web_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute("SELECT pg_advisory_lock(6006006)")
        try:
            admin.execute(ROLES)
        finally:
            admin.execute("SELECT pg_advisory_unlock(6006006)")
        admin.execute(f'CREATE DATABASE "{name}"')
        try:
            dsn = make_conninfo(DSN, dbname=name)
            with psycopg.connect(dsn, autocommit=True) as conn:
                conn.execute(BOOTSTRAP)
                for f in _files():
                    conn.execute(f.read_text(encoding="utf-8"))
            yield dsn
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _connect(dsn: str, role: str | None = "service_role") -> Any:
    import psycopg

    conn = psycopg.connect(dsn, autocommit=True)
    if role:
        conn.execute(f"SET ROLE {role}")
    return conn


@pytest.fixture
def conn(db: str) -> Iterator[Any]:
    c = _connect(db)
    yield c
    c.close()


@pytest.fixture
def admin(db: str) -> Iterator[Any]:
    c = _connect(db, None)
    yield c
    c.close()


@pytest.fixture
def uid(admin: Any) -> str:
    return str(admin.execute("INSERT INTO auth.users DEFAULT VALUES RETURNING id").fetchone()[0])


def _bag(*codes: str) -> dict[str, Any]:
    return {"favorites": {"lists": [{"id": "l1", "name": "A", "hue": 0, "codes": list(codes)}]}}


def _commit(c: Any, uid: str, rev: int, bag: Any, batch: str | None = None, writer: str = "ops") -> dict[str, Any]:
    return c.execute("SELECT public.commit_user_preferences(%s, %s, %s, %s::jsonb, %s)",
                     (uid, rev, batch or str(uuid.uuid4()), json.dumps(bag), writer)).fetchone()[0]


def _get(c: Any, uid: str, batch: str | None = None) -> dict[str, Any]:
    return c.execute("SELECT public.get_user_preferences(%s, %s)", (uid, batch)).fetchone()[0]


def _parallel(dsn: str, n: int, fn: Any) -> list[Any]:
    barrier = threading.Barrier(n)
    out: list[Any] = [None] * n

    def run(i: int) -> None:
        c = _connect(dsn)
        try:
            barrier.wait(10)
            out[i] = fn(c, i)
        finally:
            c.close()

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return out


def test_shared_rpc_cases(conn: Any, uid: str) -> None:
    spec = json.loads((ROOT / "tests/fixtures/adr006/web/prefs_rpc_cases.json").read_text(encoding="utf-8"))
    for s in spec["steps"]:
        r = _commit(conn, uid, s["expected"], spec["bags"][s["bag"]], str(uuid.UUID(int=s["batch"])),
                    s.get("writer", "ops"))
        assert r["status"] == s["status"], s
        if "reason" in s:
            assert r["reason"] == s["reason"]
        if "revision" in s:
            assert r["revision"] == s["revision"]
        if s.get("replayed"):
            assert r["replayed"] is True
        if "codes" in s:
            assert r["bag"]["favorites"]["codes"] == s["codes"]
    end = _get(conn, uid, str(uuid.UUID(int=3)))
    assert end["revision"] == spec["final"]["revision"]
    assert end["bag"]["favorites"]["codes"] == spec["final"]["codes"]
    assert end["legacy_notice"]["bag"]["favorites"]["codes"] == spec["final"]["notice_codes"]
    assert end["replay"]["revision"] == 3
    n = conn.execute("SELECT count(*) FROM public.user_preferences_history WHERE user_id = %s", (uid,)).fetchone()[0]
    assert n == spec["final"]["history"]
    ack = conn.execute("SELECT public.ack_user_preferences_notice(%s, %s)", (uid, end["legacy_notice"]["id"]))
    assert ack.fetchone()[0] == {"acknowledged": 1}
    assert _get(conn, uid)["legacy_notice"] is None


def test_empty_state(conn: Any, uid: str) -> None:
    s = _get(conn, uid)
    assert (s["exists"], s["revision"], s["bag"], s["replay"]) == (False, 0, {}, None)


def test_concurrent_writers_single_winner(db: str, conn: Any, uid: str) -> None:
    for rev in (0, 1):
        res = _parallel(db, 8, lambda c, i, rev=rev: _commit(c, uid, rev, _bag(f"100{i}")))
        assert sorted(r["status"] for r in res) == ["applied"] + ["conflict"] * 7
    assert _get(conn, uid)["revision"] == 2


def test_concurrent_resend_applies_once(db: str, conn: Any, uid: str) -> None:
    batch = str(uuid.uuid4())
    res = _parallel(db, 6, lambda c, i: _commit(c, uid, 0, _bag("7203"), batch))
    assert {r["status"] for r in res} == {"applied"}
    assert sum(not r["replayed"] for r in res) == 1
    assert _get(conn, uid)["revision"] == 1


def test_history_keeps_200(conn: Any, uid: str) -> None:
    for i in range(205):
        assert _commit(conn, uid, i, _bag(str(1000 + i)))["status"] == "applied"
    n, lo, hi = conn.execute("SELECT count(*), min(revision), max(revision) FROM public.user_preferences_history "
                             "WHERE user_id = %s", (uid,)).fetchone()
    assert (n, lo, hi) == (200, 6, 205)
    prev = conn.execute("SELECT prev_bag FROM public.user_preferences_history WHERE user_id = %s AND revision = 205",
                        (uid,)).fetchone()[0]
    assert prev["favorites"]["codes"] == ["1203"]


def test_limits(conn: Any, uid: str) -> None:
    def lists(n: int, per: int) -> dict[str, Any]:
        return {"favorites": {"lists": [{"id": f"l{i}", "name": "A", "codes": [str(1000 + j) for j in range(per)]}
                                        for i in range(n)]}}

    assert _commit(conn, uid, 0, lists(13, 1))["reason"] == "too_many_lists"
    assert _commit(conn, uid, 0, lists(1, 501))["reason"] == "too_many_codes"
    assert _commit(conn, uid, 0, lists(4, 400))["reason"] == "too_many_memberships"
    assert _commit(conn, uid, 0, {**_bag(), "x": "a" * 70000})["status"] == "too_large"
    assert _commit(conn, uid, 0, lists(3, 500))["status"] == "applied"


def test_only_rpc_can_write(db: str, conn: Any, uid: str) -> None:
    import psycopg

    for sql in ("INSERT INTO public.user_preferences (user_id) VALUES (%s)",
                "UPDATE public.user_preferences SET revision = 9 WHERE user_id = %s",
                "DELETE FROM public.user_preferences WHERE user_id = %s",
                "DELETE FROM public.user_preferences_history WHERE user_id = %s"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql, (uid,))
    for role in ("anon", "authenticated"):
        c = _connect(db, role)
        try:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                _get(c, uid)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                _commit(c, uid, 0, _bag())
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("SELECT public.record_download_grant('{}'::jsonb, 1)")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("SELECT * FROM public.user_preferences_history")
        finally:
            c.close()


def _grant(c: Any, actor: str, limit: int) -> dict[str, Any]:
    g = {"id": str(uuid.uuid4()), "request_id": str(uuid.uuid4()), "object_key": "k", "actor_ref": actor,
         "operation": "GetObject", "ttl_seconds": 300, "expires_at_utc": "2030-01-01T00:00:00Z",
         "mint_result": "issued", "reason_code": None}
    return c.execute("SELECT public.record_download_grant(%s::jsonb, %s)", (json.dumps(g), limit)).fetchone()[0]


def test_grant_quota_under_concurrency(db: str, conn: Any, admin: Any) -> None:
    res = _parallel(db, 10, lambda c, i: _grant(c, "actor-a", 4))
    assert sum(r["status"] == "recorded" for r in res) == 4
    assert sum(r["status"] == "quota_exceeded" for r in res) == 6
    assert conn.execute("SELECT count(*) FROM public.download_grants WHERE actor_ref='actor-a'").fetchone()[0] == 4
    assert _grant(conn, "actor-b", 4)["grant"]["actor_ref"] == "actor-b"
    admin.execute("UPDATE public.download_grants SET created_at_utc = now() - interval '25 hours'")
    assert _grant(conn, "actor-a", 4)["status"] == "recorded"


def test_web_bundle_key_check(admin: Any) -> None:
    import psycopg

    from stockradar.core.codec import sha256
    from stockradar.store.rules import part_key

    sid, gid, day = str(uuid.uuid4()), str(uuid.uuid4()), date(2026, 1, 5)
    part = SimpleNamespace(object_kind="web_asof_bundle", data=b"bundle", benchmark="topix")
    key, h = part_key(sid, day, gid, part), sha256(b"bundle")  # type: ignore[arg-type]

    def ins(k: str = key, status: str = "committed", digest: str | None = h, bench: str | None = "topix",
            gen: str | None = gid, kind: str = "web_asof_bundle") -> None:
        admin.execute("INSERT INTO public.derived_object_index (object_kind, metric_set_version_id, trade_date, "
                      "benchmark, generation_id, object_key, byte_sha256, status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                      (kind, sid, day, bench, gen, k, digest, status))

    ins()
    ins(status="pending", digest=None)
    for st in ("orphan", "superseded", "purging", "purged"):
        ins(status=st)
    ins(k="anything", kind="snapshot", bench=None)
    bad: list[dict[str, Any]] = [
        {"digest": None},
        {"digest": "0" * 64},
        {"bench": "nikkei"},
        {"bench": None},
        {"gen": None},
        {"gen": str(uuid.uuid4())},
        {"k": key.replace("2026-01-05", "2026-01-06")},
        {"k": key + "x"},
        {"k": "x/" + key},
        {"k": f"derived-web-asof/metric-set={sid}/benchmark=topix/as-of=2026-01-05/bundle.json.gz",
         "status": "pending", "digest": None},
    ]
    for kw in bad:
        with pytest.raises(psycopg.errors.CheckViolation):
            ins(**kw)
