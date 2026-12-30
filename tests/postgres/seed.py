"""実 Postgres テスト用のデータ投入。他領域のテストからも使える。"""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

from stockradar.core.codec import sha256
from stockradar.store.api import DerivedPart
from stockradar.store.blobs import MemoryBlobs
from stockradar.store.ledger import LedgerStore
from stockradar.store.rules import part_key
from stockradar.store.transport import PsycopgTransport
from tests.postgres.harness import TempDatabase
from tests.postgres.store_contract import Env, parts

SAMPLE_SET = "11111111-2222-3333-4444-555555555555"
OLD = datetime(2026, 8, 20, tzinfo=timezone.utc)


def open_ledger(db: TempDatabase, **kw: Any) -> LedgerStore:
    return LedgerStore(PsycopgTransport(db.dsn), MemoryBlobs(), sleep=lambda _: None, **kw)


def add_set(conn: Any, lifecycle: str = "active", *, set_id: str | None = None,
            fingerprint: str | None = None) -> str:
    sid = set_id or str(uuid.uuid4())
    conn.execute("INSERT INTO metric_set_versions (id, set_key, set_fingerprint, writer_workflow) "
                 "VALUES (%s, %s, %s, 'test')", (sid, f"set-{sid}", fingerprint or sha256(sid.encode())))
    conn.execute("UPDATE metric_set_versions SET lifecycle_status = %s WHERE id = %s", (lifecycle, sid))
    if lifecycle == "active":
        conn.execute("UPDATE active_metric_set SET metric_set_version_id = %s, updated_at_utc = now() "
                     "WHERE pointer_key = 'default'", (sid,))
    return sid


def seed_env(conn: Any, store: LedgerStore) -> Env:
    return Env(store, add_set(conn, "active"), add_set(conn, "shadow"), add_set(conn, "retired"))


def one(conn: Any, sql: str, *args: Any) -> Any:
    row = conn.execute(sql, args or None).fetchone()
    return row[0] if row else None


def insert_legacy(conn: Any, sql: str, *args: Any) -> Any:
    """読取専用化の後でも旧索引へ試験データを入れる。"""
    conn.execute("SET session_replication_role = replica")
    try:
        cur = conn.execute(sql, args or None)
        return cur.fetchone()[0] if cur.description else None
    finally:
        conn.execute("SET session_replication_role = origin")


def legacy_run(conn: Any, n: int, day: str = "2026-08-03", status: str = "success") -> str:
    return str(one(conn, "INSERT INTO runs (workflow, github_run_id, run_date, status, started_at_utc, finished_at_utc) "
                         "VALUES ('daily.yml', %s, %s, %s, %s, %s) RETURNING id", n, day, status, OLD,
                   None if status == "running" else OLD))


def legacy_artifact(conn: Any, run: str, key: str) -> str:
    return str(insert_legacy(conn, "INSERT INTO artifact_index (run_id, source_name, object_key, size_bytes, sha256, "
                                   "status, committed_at_utc) VALUES (%s, %s, %s, 3, %s, 'committed', %s) RETURNING id",
                             run, key, key, sha256(b"abc"), OLD))


def legacy_publish(conn: Any, run: str, day: str) -> tuple[str, str]:
    key = f"published/0011_work/{day[:7]}/{day}/indicators.csv"
    i = insert_legacy(conn, "INSERT INTO publish_status (run_id, github_run_id, run_date, logical_kind, visibility, "
                            "object_key, manifest_object_key, size_bytes, sha256, content_type, status, "
                            "committed_at_utc, created_at_utc) VALUES (%s, 1, %s, 'indicators_csv', 'work', %s, %s, 3, "
                            "%s, 'text/csv', 'committed', %s, %s) RETURNING id",
                      run, day, key, key + ".manifest.json", sha256(b"abc"), OLD, OLD)
    return str(i), key


def legacy_cache(conn: Any, key: str, data: bytes, pointer: bool = False) -> str:
    i = insert_legacy(conn, "INSERT INTO cache_index (cache_key, cache_kind, object_key, size_bytes, sha256, "
                            "writer_workflow, source_ref) VALUES ('ohlc-store-zip-v2', 'fixed', %s, %s, %s, 'w', 'r') "
                            "RETURNING id", key, len(data), sha256(data))
    if pointer:
        insert_legacy(conn, "INSERT INTO cache_pointers (cache_key, object_key, sha256, size_bytes, writer_workflow, "
                            "source_github_run_id) VALUES ('ohlc-store-zip-v2', %s, %s, %s, 'w', 1)",
                      key, sha256(data), len(data))
    return str(i)


def legacy_monthly(conn: Any, tag: str = "monthly-20260801-1") -> str:
    ref = {"sha256": sha256(b"abc"), "size_bytes": 3}
    keys: dict[str, Any] = {k: {**ref, "object_key": f"monthly/{tag}/{k}.csv", "content_type": "text/csv"}
                            for k in ("core", "ipo", "illiquid")}
    keys["manifest"] = {**ref, "object_key": f"monthly/{tag}/manifest.json", "content_type": "application/json"}
    keys["monthly_snapshots_schema_version"] = 1
    return str(insert_legacy(conn, "INSERT INTO monthly_snapshots (monthly_tag, snapshot_date, github_run_id, "
                                   "object_keys, sha256, status, committed_at_utc) VALUES (%s, '2026-07-31', 1, %s, %s, "
                                   "'committed', now()) RETURNING id", tag, json.dumps(keys), ref["sha256"]))


def legacy_generation(conn: Any, blobs: MemoryBlobs, set_id: str, day: date, *,
                      profile: str = "snapshot_series_latest", seed: str = "old", status: str = "committed",
                      obj_status: str = "committed", age: int = 0, series: int = 0) -> str:
    """031 より前のスキーマに旧世代を入れる。"""
    gid = str(uuid.uuid4())
    at = OLD + timedelta(hours=age)
    conn.execute("INSERT INTO derived_generation_runs (id, metric_set_version_id, trade_date, mode, artifact_profile, "
                 "repository, workflow, github_run_id, writer_workflow, status, created_at_utc, committed_at_utc, "
                 "failed_at_utc) VALUES (%s, %s, %s, 'normal', %s, 'r', %s, 1, 'w', %s, %s, %s, %s)",
                 (gid, set_id, day, profile, f"w-{gid}", status, at, at if status == "committed" else None,
                  at if status == "failed" else None))
    ps = parts("web_asof" if profile == "web_asof" else "snapshot_only", seed) if profile != "series_only" else []
    rows: list[tuple[DerivedPart, str, date | None, str | None, int | None]] = [
        (p, part_key(set_id, day, gid, p), day, None, None) for p in ps]
    base = 2000 if profile == "series_only" else 1300
    for i in range(series):
        data = f"{seed}{i}".encode()
        p = DerivedPart("series", data, sha256(b"L" + data), "x")
        rows.append((p, f"derived-series/metric-set={set_id}/symbol={base + i}/year=2026/generation={gid}/"
                        f"series-sha256={sha256(data)}.json.gz", None, str(base + i), 2026))
    for p, key, d, code, year in rows:
        blobs.seed(key, p.data, at)
        oid = one(conn, "INSERT INTO derived_object_index (object_kind, metric_set_version_id, trade_date, "
                        "instrument_code, series_year, benchmark, object_key, logical_digest, byte_sha256, size_bytes, "
                        "layer1_input_fingerprint, writer_workflow, generation_id, created_at_utc) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'w',%s,%s) RETURNING id",
                  p.object_kind, set_id, d, code, year, p.benchmark, key, p.logical_digest, sha256(p.data),
                  len(p.data), sha256(b"fp"), gid, at)
        if obj_status != "pending":
            conn.execute("UPDATE derived_object_index SET status = %s, committed_at_utc = %s WHERE id = %s",
                         (obj_status, at if status == "committed" else None, oid))
    return gid
