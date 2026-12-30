"""移行から日次・訂正・保守までを実 Postgres の台帳で通す。"""
from __future__ import annotations

import json
from datetime import date

import pytest

from stockradar.core.codec import sha256
from stockradar.ops import slots
from stockradar.pipeline import daily, production, regenerate as rg
from stockradar.pipeline.context import BUNDLE, SNAPSHOT
from stockradar.selection import api as selection
from stockradar.selection.bundle import FILES
from stockradar.selection.fake import FakeUniverseFetch
from stockradar.store.blobs import MemoryBlobs
from tests.fixtures.adr006.engine import synth
from tests.fixtures.adr006.pipeline import world as w
from tests.postgres import seed

pytestmark = pytest.mark.postgres_integration


def ok(res):
    code, out = res
    assert code == 0, json.dumps(out, ensure_ascii=False)
    return out


def seed_legacy(pg, blobs):
    src = w.legacy_source()
    tag = "monthly-20261201-1"
    keys = {"monthly_snapshots_schema_version": 1}
    for part, name in {**FILES, "manifest": "manifest.json"}.items():
        data = src.blobs[f"monthly/t/{name}"]
        k = f"monthly/{tag}/{name}"
        blobs.seed(k, data)
        keys[part] = {"object_key": k, "sha256": sha256(data), "size_bytes": len(data), "content_type": "application/json" if part == "manifest" else "text/csv"}
    seed.insert_legacy(pg, "INSERT INTO monthly_snapshots (monthly_tag, snapshot_date, github_run_id, object_keys, "
                           "sha256, status, committed_at_utc) VALUES (%s, '2026-12-01', 1, %s, %s, 'committed', now())",
                       tag, json.dumps(keys), keys["core"]["sha256"])
    run = seed.legacy_run(pg, 1, str(w.B))
    pid, key = seed.legacy_publish(pg, run, str(w.B))
    data = w.legacy_csv(w.B)
    blobs.seed(key, data)
    seed.insert_legacy(pg, "UPDATE publish_status SET sha256 = %s, size_bytes = %s WHERE id = %s",
                       sha256(data), len(data), pid)
    ck = src.tables["cache_pointers"][0]["object_key"]
    blobs.seed(ck, src.blobs[ck])
    seed.legacy_cache(pg, ck, src.blobs[ck], pointer=True)


def test_migration_to_daily(pg_cluster, tmp_path):
    blobs, ids = MemoryBlobs(), {}

    def before(f, conn):
        if f.name.startswith("031"):
            seed.add_set(conn, set_id=w.SET.id, fingerprint=w.SET.fingerprint)
            ids[SNAPSHOT] = seed.legacy_generation(conn, blobs, w.SET.id, w.B, series=1)
            ids[BUNDLE] = seed.legacy_generation(conn, blobs, w.SET.id, w.B, profile="web_asof")

    db = pg_cluster.create_fresh(before=before)
    store = seed.open_ledger(db)
    store.blobs = blobs
    try:
        with db.connect() as pg:
            seed_legacy(pg, blobs)
            W = w.World(w.B, store=store, seed=False)
            c = w.Cli(W, tmp_path)
            c.legacy = production.legacy(store)
            rel = w.releases(tmp_path)
            ok(c("regenerate", "migrate-import", f"--releases={rel}"))
            ok(c.next_run()("regenerate", "migrate-import", f"--releases={rel}", "--apply"))
            ok(c.next_run()("regenerate", "migrate-build", "--apply"))
            ok(c.next_run()("regenerate", "migrate-complete", "--apply"))
            assert c.legacy.is_complete()
            W.go(w.B, 12)
            ok(c.next_run()("regenerate", "regenerate", "--apply"))
            inp = store.get("daily_input", str(w.B))
            for p in (SNAPSHOT, BUNDLE):
                assert W.gen(w.B, p).input_id == inp.id
                assert store.generation_by_id(ids[p]).status == "superseded"
            assert rg.pending_days(W.deps) == []
            ok(c.next_run()("regenerate", "restore", f"--generation={ids[BUNDLE]}",
                            f"--expected={W.gen(w.B, BUNDLE).digest}", "--apply"))
            ok(c.next_run()("regenerate", "regenerate", "--apply"))
            assert W.gen(w.B, BUNDLE).input_id == inp.id
    finally:
        store.close()
        db.drop()


def test_daily_correct_backfill_maintenance(pg, ledger, tmp_path):
    seed.add_set(pg, set_id=w.SET.id, fingerprint=w.SET.fingerprint)
    W = w.World(store=ledger)
    W.deps.sources = [w.FakeSource("tdnet", status="failed"), W.kabutan]
    W.mirrors["drive"].fail_put = True
    c = w.Cli(W, tmp_path)
    slot = f"daily:{w.D1}"
    out = ok(c("run", "daily", f"--slot-id={slot}", "--mode=normal"))
    assert "mirror_drive_failed" in out["reasons"]
    assert slots.get_slot(ledger, slot).status == "degraded"
    assert seed.one(pg, "SELECT count(*) FROM derived_generation_runs WHERE source_run_id IS NOT NULL") == 2
    assert seed.one(pg, "SELECT count(*) FROM storage_pins") == 0

    W.mirrors["drive"].fail_put = False
    W.deps.sources = [w.FakeSource("tdnet", [w.event(w.D1)]), W.kabutan]
    cur = ledger.get("daily_input", str(w.D1))
    ok(c.next_run()("regenerate", "correct", f"--date={w.D1}", f"--expected={cur.sha256}", "--apply"))
    new = ledger.get("daily_input", str(w.D1))
    assert new.id != cur.id and W.gen(w.D1, SNAPSHOT).input_id == new.id

    sid = seed.add_set(pg, "shadow", fingerprint=synth.V11_FREE)
    ok(c.next_run()("backfill", f"--set-id={sid}", "--apply"))
    assert ledger.generation(sid, w.D1, SNAPSHOT)

    W.go(w.D2)
    ok(c.next_run()("run", "daily", "--mode=replay"))
    assert not daily.run_daily(W.again(), w.D2, "normal").failed
    W.go(w.D2, 18)
    c.job_kw = w.ops_kw(W)
    c.job_kw["github"].add(104, "maintenance.yml", status="in_progress")
    out = ok(c.next_run()("run", "maintenance", f"--slot-id=maintenance:{w.D2}", "--force"))
    assert set(out["reasons"]) <= {"ok", "slot_missed"}, out
    assert ledger.get("history_quality", str(w.D2))
    assert seed.one(pg, "SELECT count(*) FROM runs WHERE status = 'running'") == 0


def test_close_recovers_from_ledger(pg, ledger, tmp_path, monkeypatch):
    seed.add_set(pg, set_id=w.SET.id, fingerprint=w.SET.fingerprint)
    W = w.World(store=ledger)
    c = w.Cli(W, tmp_path)
    slot = f"daily:{w.D1}"

    class Killed(BaseException):
        pass

    def kill(*a, **k):
        raise Killed()

    monkeypatch.setattr(daily, "run_daily", kill)
    with pytest.raises(Killed):
        c("run", "daily", f"--slot-id={slot}")
    for f in tmp_path.glob("stockradar-*.json"):
        f.unlink()  # 状態ファイルを失っても台帳から閉じる
    out = ok(c("close", "daily", "--cancelled=true", f"--slot-id={slot}"))
    assert out["detail"]["recorded"]["reasons"] == ["cancelled"]
    assert slots.get_slot(ledger, slot).reason_codes == ("cancelled",)
    assert seed.one(pg, "SELECT count(*) FROM runs WHERE status = 'running'") == 0
    assert c.pings.sent == ["daily:start", "daily:fail"]


def test_monthly_and_patch(pg, ledger, tmp_path):
    seed.add_set(pg, set_id=w.SET.id, fingerprint=w.SET.fingerprint)
    W = w.World(date(2027, 2, 1), store=ledger)
    values = {**{k: 50e6 for k in w.CODES}, "7001": (50e6, 100), "7002": 1e6}
    page = w.delisted_page((("2027/01/20", "9999"),), 2027)
    c = w.Cli(W, tmp_path, listing=selection.Listing(date(2026, 12, 31), {k: f"会社{k}" for k in values}),
              fetch=FakeUniverseFetch(values), delisted_fetcher=page)
    ok(c("run", "monthly", "--mode=replay"))
    ok(c.next_run()("run", "monthly", "--slot-id=monthly:2027-02-01"))
    assert all(ledger.mirrors(ledger.get("monthly", "2027-02").id).values())
    c.job_kw = {"fetcher": page}
    ok(c.next_run()("run", "patch", "--slot-id=patch:2027-02-01"))
    assert ledger.get("universe_daily", "2027-02-01")
