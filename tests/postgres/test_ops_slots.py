"""scheduled_slots（040）を実 Postgres で検証する自己完結テスト。"""
from __future__ import annotations

import copy
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from stockradar.core.outcome import Outcome
from stockradar.ops import slots as L
from stockradar.core.settings import load_config
from stockradar.ops.schedule import parse_schedule
from stockradar.store.api import ConflictError, StorageError

pytestmark = pytest.mark.postgres_integration

DSN = os.environ.get("STOCKRADAR_TEST_PG_DSN", "").strip()
MIGRATION = Path(__file__).resolve().parents[2] / "supabase/migrations/040_adr006_scheduled_slots.sql"
SID = "daily:2027-01-13"
T0 = datetime(2027, 1, 13, 6, 46, tzinfo=timezone.utc)
FAIL = Outcome.of(["internal_error"])


@pytest.fixture(autouse=True)
def fixed_cutover(monkeypatch):
    """切替日の設定に依存させない。"""
    raw = copy.deepcopy(load_config("schedule.yaml"))
    raw["enabled_from"] = "2027-01-01"
    for j in raw["jobs"].values():
        j.pop("enabled_from", None)
    s = parse_schedule(raw)
    monkeypatch.setattr(L, "load_schedule", lambda: s)
    monkeypatch.setattr(L, "flag", lambda n: "2027-01-04")
    return s



@pytest.fixture(scope="module")
def dsn():
    if not DSN:
        pytest.skip("STOCKRADAR_TEST_PG_DSN is not set")
    psycopg = pytest.importorskip("psycopg")
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    host = str(conninfo_to_dict(DSN).get("host") or "localhost")
    if host not in ("127.0.0.1", "localhost", "::1", "postgres") and not host.startswith("/"):
        pytest.fail("STOCKRADAR_TEST_PG_DSN must point to a local server")
    name = f"ops_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True) as admin:
        for role, extra in (("anon", ""), ("authenticated", ""), ("service_role", "BYPASSRLS")):
            try:
                admin.execute(f"CREATE ROLE {role} NOLOGIN {extra}")
            except (psycopg.errors.DuplicateObject, psycopg.errors.UniqueViolation):
                continue
        admin.execute(f'CREATE DATABASE "{name}"')
        try:
            target = make_conninfo(DSN, dbname=name)
            with psycopg.connect(target, autocommit=True) as c:
                c.execute("GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role")
                for kind in ("TABLES", "FUNCTIONS"):
                    c.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON {kind} "
                              "TO anon, authenticated, service_role")
                sql = MIGRATION.read_text(encoding="utf-8")
                c.execute(sql)
                c.execute(sql)  # 再適用できる
            yield target
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


class PgRpc:
    def __init__(self, dsn: str, role: str = "service_role"):
        import psycopg

        self.pg = psycopg
        self.conn = psycopg.connect(dsn, autocommit=True)
        self.conn.execute(f"SET ROLE {role}")

    def rpc(self, name, **params):
        args, vals = [], []
        for k, v in params.items():
            if isinstance(v, (dict, list)):
                args.append(f"{k} => %s::jsonb")
                vals.append(json.dumps(v))
            else:
                args.append(f"{k} => %s")
                vals.append(v)
        try:
            return self.conn.execute(f"SELECT public.{name}({', '.join(args)})", vals).fetchone()[0]
        except self.pg.Error as exc:
            if exc.sqlstate == "SR409":
                raise ConflictError(str(exc)) from exc
            raise StorageError(str(exc)) from exc


@pytest.fixture
def admin(dsn):
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("TRUNCATE public.scheduled_slots")
        yield c


@pytest.fixture
def pg(dsn, admin):
    s = PgRpc(dsn)
    yield s
    s.conn.close()


def claim(store, run=1, now=T0, sid=SID, **kw):
    return L.claim(store, sid, workflow="daily.yml", github_run_id=run, attempt=1, ref="refs/heads/main",
                   now=now, **kw)


def scenario(s):
    log = []

    def rec(fn):
        try:
            log.append(fn())
        except (ConflictError, StorageError) as exc:
            log.append(type(exc).__name__)

    h = timedelta(hours=1)
    rec(lambda: claim(s))
    rec(lambda: claim(s))
    rec(lambda: claim(s, 2))
    rec(lambda: L.finish_slot(s, SID, FAIL, github_run_id=2, now=T0))
    rec(lambda: L.finish_slot(s, SID, FAIL, github_run_id=1, now=T0))
    rec(lambda: L.finish_slot(s, SID, FAIL, github_run_id=1, now=T0))
    rec(lambda: L.finish_slot(s, SID, Outcome.of(), github_run_id=1, now=T0))
    rec(lambda: L.finish_slot(s, "daily:2020-01-06", FAIL, github_run_id=1, now=T0))
    rec(lambda: claim(s))
    rec(lambda: claim(s, 2, T0 + h))
    rec(lambda: claim(s, 1, T0 + 5 * h))
    rec(lambda: claim(s, 3, T0 + 5 * h))
    rec(lambda: L.mark_missed(s, T0 + 5 * h))
    late = T0 + timedelta(days=4)
    rec(lambda: L.sync_slots(s, late))
    rec(lambda: L.mark_missed(s, late))
    rec(lambda: L.mark_missed(s, late))
    rec(lambda: L.finish_slot(s, SID, FAIL, github_run_id=3, now=late))
    rec(lambda: L.mark_missed(s, late + h))
    rec(lambda: L.finish_slot(s, SID, FAIL, github_run_id=3, now=late + h))
    rec(lambda: claim(s, 4, late + 2 * h, mode="recover"))
    rec(lambda: L.finish_slot(s, SID, Outcome.of(["missing_days"]), github_run_id=4, now=late + 3 * h))
    rec(lambda: claim(s, 5, late + 4 * h, mode="recover"))
    rec(lambda: L.list_slots(s, page_size=9))
    rec(lambda: L.list_slots(s, statuses=["missed", "due"], job="daily", since=T0 - timedelta(days=3)))
    rec(lambda: [(e["attempt_no"], e["github_run_id"], e["status"], e["reason_codes"])
                 for e in L.get_slot(s, SID).history])
    return log


def test_matches_memory_implementation(pg):
    got, want = scenario(pg), scenario(L.MemorySlotStore())
    assert len(got) == len(want)
    for i, (a, b) in enumerate(zip(got, want, strict=True)):
        assert a == b, i
    assert L.get_slot(pg, SID).status == "degraded"


def test_concurrent_claims(dsn, pg):
    def one(i):
        s = PgRpc(dsn)
        try:
            return claim(s, 100 + i)
        finally:
            s.conn.close()

    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(one, range(6)))
    assert sum(c.claimed for c in res) == 1
    assert all(c.wait_for_run for c in res if not c.claimed)


def _rec(**kw):
    return {"slot_id": SID, "job": "daily", "workflow": "daily.yml", "target_date": "2027-01-13",
            "scheduled_at": "2027-01-13T06:45:00Z", "deadline_at": "2027-01-15T06:45:00Z",
            "lease_seconds": 600, **kw}


def _raw(pg, **kw):
    p = {"p_slot": _rec(), "p_workflow": "daily.yml", "p_github_run_id": 1, "p_attempt": 1,
         "p_ref": "refs/heads/main", "p_now": "2027-01-13T07:00:00Z", **kw}
    return pg.rpc("ops_claim_slot", **p)


def test_sql_guards(pg):  # F58
    assert _raw(pg, p_ref="refs/heads/x")["reason"] == "ref_not_allowed"
    assert _raw(pg, p_attempt=2)["reason"] == "rerun_rejected"
    assert L.list_slots(pg) == []
    for kw in ({"p_mode": "replay"}, {"p_workflow": "x.yml"}, {"p_github_run_id": 0},
               {"p_slot": _rec(target_date="2027-01-14")}, {"p_slot": _rec(deadline_at="2027-01-01T00:00:00Z")}):
        with pytest.raises(StorageError):
            _raw(pg, **kw)
    assert _raw(pg)["claimed"]
    for codes in ([], ["Bad Code"]):
        with pytest.raises(StorageError):
            pg.rpc("ops_finish_slot", p_slot_id=SID, p_github_run_id=1, p_status="failed", p_reason_codes=codes)


def test_privileges(dsn, pg, admin):
    import psycopg

    claim(pg)
    assert pg.conn.execute("SELECT count(*) FROM public.scheduled_slots").fetchone()[0] > 0
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        pg.conn.execute("DELETE FROM public.scheduled_slots")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        pg.conn.execute("SELECT public.ops__lock()")
    for role in ("anon", "authenticated"):
        s = PgRpc(dsn, role)
        try:
            for q in ("SELECT * FROM public.scheduled_slots", "SELECT public.ops_list_slots()",
                      "SELECT public.ops_mark_missed('[]'::jsonb)"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    s.conn.execute(q)
        finally:
            s.conn.close()
    assert admin.execute("SELECT relrowsecurity FROM pg_class WHERE relname='scheduled_slots'").fetchone()[0]
