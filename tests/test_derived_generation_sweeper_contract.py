"""Contract tests for the derived orphan sweeper (docs/contracts/derived_orphan_sweep.md)."""
from __future__ import annotations

import hashlib
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from scripts.storage.derived_generation_sweeper import main, should_delete_orphan_object_key
from stockradar.storage.derived_orphan_sweep import (
    DB_BATCH_MAX,
    EXIT_FAILED,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_OVER_CAPACITY,
    EXIT_WRITER_ACTIVE,
    REPLACED_KEEP_DAYS,
    FakeSweepIndex,
    SupabaseSweepIndex,
    SweepError,
    SweepOptions,
    capacity_level,
    plan_sweep,
    run_sweep,
)
from stockradar.storage.phase4_5_rollout import object_key_for, prefix_for
from stockradar.storage.phase45_budget import (
    SUPABASE_CLEANUP_BYTES,
    SUPABASE_WARN_BYTES,
    BudgetProjectionInputs,
)
from stockradar.storage.r2_object_store import FakeR2ObjectStore, S3R2ObjectStore
from stockradar.storage.web_asof_bundle import physical_bundle_object_key

pytestmark = pytest.mark.unit
_REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 30, 6, 0, tzinfo=timezone.utc)
SET_ID = "11111111-2222-3333-4444-555555555555"
LIVE = SweepOptions(dry_run=False, delete_rows=True)


def _ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


def _row(
    gen: int,
    days_ago: float,
    status: str = "orphan",
    *,
    code: str = "7203",
    kind: str = "series",
    committed: bool = True,
) -> dict[str, Any]:
    generation = f"00000000-0000-0000-0000-{gen:012d}"
    row_id = f"{kind}-{code}-{gen}"
    digest = hashlib.sha256(row_id.encode()).hexdigest()
    row: dict[str, Any] = {
        "id": row_id,
        "object_kind": kind,
        "metric_set_version_id": SET_ID,
        "generation_id": generation,
        "trade_date": None,
        "instrument_code": None,
        "series_year": None,
        "benchmark": None,
        "byte_sha256": digest,
        "size_bytes": 10,
        "status": status,
        "created_at_utc": _ago(days_ago),
        "committed_at_utc": _ago(days_ago) if committed else None,
        "purged_at": None,
    }
    if kind.startswith("series"):
        row.update(instrument_code=code, series_year=2026)
        row["object_key"] = object_key_for(
            prefixes=prefix_for(SET_ID),
            object_kind="series",
            instrument_code=code,
            year=2026,
            generation_uuid=generation,
            object_sha256=digest,
            manifest=kind == "series_manifest",
        )
    elif kind.startswith("snapshot"):
        row["trade_date"] = "2026-12-01"
        row["object_key"] = object_key_for(
            prefixes=prefix_for(SET_ID),
            object_kind="snapshot",
            trade_date="2026-12-01",
            generation_uuid=generation,
            object_sha256=digest,
            manifest=kind == "snapshot_manifest",
        )
    else:
        row.update(trade_date="2026-11-13", benchmark="topix")
        row["object_key"] = physical_bundle_object_key(
            metric_set_version_id=SET_ID,
            benchmark="topix",
            as_of="2026-11-13",
            generation_id=generation,
            digest=digest,
        )
    return row


def _chain(n: int = 5, **kwargs: Any) -> list[dict[str, Any]]:
    """n generations, one per 10 days; the newest is committed."""
    return [
        _row(i, (n - i) * 10, "committed" if i == n else "orphan", **kwargs) for i in range(1, n + 1)
    ]


def _ids(rows: list[dict[str, Any]], **kwargs: Any) -> list[str]:
    kwargs.setdefault("delete_rows", True)
    return [row["id"] for row in plan_sweep(rows, now=NOW, **kwargs).candidates]


def _world(rows: list[dict[str, Any]]) -> tuple[FakeSweepIndex, FakeR2ObjectStore]:
    blobs = FakeR2ObjectStore()
    for row in rows:
        blobs.put_create_only(row["object_key"], b"x")
    return FakeSweepIndex(rows=[dict(row) for row in rows]), blobs


def test_retention_matches_adr005_budget() -> None:
    assert BudgetProjectionInputs(symbols=1, metrics=1).derived_series_superseded_days == (
        REPLACED_KEEP_DAYS
    )


@pytest.mark.parametrize("kind", ["series", "series_manifest", "snapshot", "snapshot_manifest"])
def test_keeps_previous_generation(kind: str) -> None:
    rows = _chain(4, kind=kind)
    plan = plan_sweep(rows, now=NOW, delete_rows=True)
    assert [r["id"] for r in plan.candidates] == [rows[0]["id"], rows[1]["id"]]
    assert plan.retained == {"previous_generation": 1}


def test_age_counts_from_replacement() -> None:
    rows = [_row(1, 30), _row(2, 2), _row(3, 1, "committed")]
    plan = plan_sweep(rows, now=NOW, delete_rows=True)
    assert plan.candidates == []
    assert plan.retained["recently_replaced"] == 1
    rows[1] = _row(2, 3.5)
    assert _ids(rows) == [rows[0]["id"]]


def test_uncommitted_orphans_kept_seven_days() -> None:
    rows = [_row(1, 8, committed=False), _row(2, 6, committed=False), _row(3, 1, "committed")]
    assert _ids(rows) == [rows[0]["id"]]


def test_no_committed_successor_is_retained() -> None:
    rows = [_row(1, 30), _row(2, 20), _row(3, 10)]
    plan = plan_sweep(rows, now=NOW, delete_rows=True)
    assert plan.candidates == []
    assert plan.retained == {"no_committed_successor": 3}


def test_superseded_rows_are_never_selected() -> None:
    rows = _chain(5)
    rows[0]["status"] = "superseded"
    rows[2]["status"] = "superseded"
    assert _ids(rows) == [rows[1]["id"]]


def test_web_asof_is_opt_in() -> None:
    rows = _chain(4, kind="web_asof_bundle")
    plan = plan_sweep(rows, now=NOW, delete_rows=True)
    assert plan.candidates == []
    assert plan.retained == {"kind_excluded": 3}
    assert len(_ids(rows, include_web_asof=True)) == 2


def test_protected_and_unexpected_keys() -> None:
    assert not should_delete_orphan_object_key(
        object_key="derived-inputs/x", object_kind="series_seed_delta", committed_object_keys=set()
    )
    assert not should_delete_orphan_object_key(
        object_key="derived-series/x",
        object_kind="series",
        committed_object_keys={"derived-series/x"},
    )
    rows = _chain(6)
    rows[0]["object_key"] = rows[5]["object_key"]  # points at the live object
    rows[1]["object_key"] = rows[1]["object_key"].replace("symbol=7203", "symbol=9999")
    refs = {(rows[2]["generation_id"], "7203")}
    plan = plan_sweep(rows, now=NOW, delete_rows=True, latest_refs=refs)
    assert [r["id"] for r in plan.candidates] == [rows[3]["id"]]
    assert plan.retained["protected"] == 1
    assert plan.retained["unexpected_key"] == 1
    assert plan.retained["latest_observation"] == 1


def test_plan_is_order_independent() -> None:
    rows = _chain(6) + _chain(6, code="1301")
    shuffled = rows[:]
    random.Random(0).shuffle(shuffled)
    assert _ids(rows) == _ids(shuffled)


def test_dry_run_changes_nothing() -> None:
    index, blobs = _world(_chain(5))
    code, summary = run_sweep(index, blobs, SweepOptions(delete_rows=True), now=NOW)
    assert code == EXIT_OK and summary["eligible_rows"] == 3
    assert len(index.rows) == 5 and len(blobs.objects) == 5


def test_live_sweep_is_idempotent_and_keeps_live_rows() -> None:
    rows = _chain(5)
    index, blobs = _world(rows)
    archived: list[dict[str, Any]] = []
    code, summary = run_sweep(index, blobs, LIVE, now=NOW, archive=archived.extend)
    assert code == EXIT_OK and summary["orphan_rows_deleted"] == 3
    assert [r["id"] for r in index.rows] == [r["id"] for r in rows[3:]]
    assert set(blobs.objects) == {r["object_key"] for r in rows[3:]}
    assert [r["id"] for r in archived] == [r["id"] for r in rows[:3]]
    code, summary = run_sweep(index, blobs, LIVE, now=NOW)
    assert code == EXIT_OK and summary["orphan_rows_deleted"] == 0


def test_mark_only_mode_then_delete() -> None:
    index, blobs = _world(_chain(5))
    mark = SweepOptions(dry_run=False)
    _, summary = run_sweep(index, blobs, mark, now=NOW)
    assert summary["purged_object_ids"] == 3 and len(index.rows) == 5
    _, summary = run_sweep(index, blobs, mark, now=NOW)
    assert summary["retained"]["already_purged"] == 3
    _, summary = run_sweep(index, blobs, LIVE, now=NOW)
    assert summary["orphan_rows_deleted"] == 3


def test_serial_parallel_and_split_runs_are_equivalent() -> None:
    rows = [row for c in range(6) for row in _chain(8, code=str(1300 + c))]
    results = []
    for options in (
        SweepOptions(dry_run=False, delete_rows=True, batch_size=1000, concurrency=1),
        SweepOptions(dry_run=False, delete_rows=True, batch_size=3, concurrency=4),
        SweepOptions(dry_run=False, delete_rows=True, batch_size=2, max_objects=7),
    ):
        index, blobs = _world(rows)
        while True:
            code, summary = run_sweep(index, blobs, options, now=NOW)
            assert code == EXIT_OK
            if not summary["remaining"]:
                break
            assert summary["status"] == "object_limit"
        results.append((sorted(r["id"] for r in index.rows), sorted(blobs.objects)))
    assert results[0] == results[1] == results[2]


def test_time_limit_stops_cleanly() -> None:
    index, blobs = _world(_chain(5))
    ticks = iter(range(0, 1000, 10))
    options = SweepOptions(dry_run=False, delete_rows=True, max_seconds=5)
    code, summary = run_sweep(index, blobs, options, now=NOW, clock=lambda: next(ticks))
    assert code == EXIT_OK and summary["status"] == "time_limit" and summary["remaining"] == 3


def test_preflight_failures_delete_nothing() -> None:
    rows = _chain(5)
    index, blobs = _world(rows)
    index.rpc_available = False
    code, summary = run_sweep(index, blobs, LIVE, now=NOW)
    assert code == EXIT_FAILED and summary["status"] == "preflight_failed"
    assert len(blobs.objects) == 5

    index.rpc_available = True
    blobs.delete_object(rows[4]["object_key"])
    code, summary = run_sweep(index, blobs, LIVE, now=NOW)
    assert code == EXIT_FAILED and "R2 location check failed" in summary["errors"][0]
    assert len(index.rows) == 5


def test_active_writer_blocks_but_abandoned_does_not() -> None:
    index, blobs = _world(_chain(5))
    index.pending_generations = [{"id": "g", "heartbeat_at": _ago(0.01)}]
    code, _ = run_sweep(index, blobs, LIVE, now=NOW)
    assert code == EXIT_WRITER_ACTIVE and len(blobs.objects) == 5
    index.pending_generations = [{"id": "g", "heartbeat_at": _ago(2)}]
    code, _ = run_sweep(index, blobs, LIVE, now=NOW)
    assert code == EXIT_OK


def test_r2_failure_keeps_that_row_and_stops() -> None:
    rows = _chain(6)
    index, blobs = _world(rows)
    bad = rows[0]["object_key"]
    real = blobs.delete_objects

    def flaky(keys: list[str]) -> dict[str, str]:
        real([k for k in keys if k != bad])
        return {bad: "InternalError"} if bad in keys else {}

    blobs.delete_objects = flaky  # type: ignore[method-assign]
    options = SweepOptions(dry_run=False, delete_rows=True, batch_size=2, concurrency=1)
    code, summary = run_sweep(index, blobs, options, now=NOW)
    assert code == EXIT_FAILED and summary["orphan_rows_deleted"] == 1
    assert {r["id"] for r in index.rows} == {r["id"] for r in rows} - {rows[1]["id"]}


def test_db_failure_is_recoverable_by_rerun() -> None:
    index, blobs = _world(_chain(5))
    real = index.delete_rows

    def broken(ids: list[str]) -> int:
        if ids:
            raise SweepError("boom")
        return 0

    index.delete_rows = broken  # type: ignore[method-assign]
    code, _ = run_sweep(index, blobs, LIVE, now=NOW)
    assert code == EXIT_FAILED and len(index.rows) == 5
    index.delete_rows = real  # type: ignore[method-assign]
    code, summary = run_sweep(index, blobs, LIVE, now=NOW)
    assert code == EXIT_OK and summary["orphan_rows_deleted"] == 3


def test_capacity_thresholds() -> None:
    assert capacity_level(SUPABASE_WARN_BYTES - 1) == "ok"
    assert capacity_level(SUPABASE_WARN_BYTES) == "warning"
    assert capacity_level(SUPABASE_CLEANUP_BYTES) == "cleanup"
    index, blobs = _world(_chain(5))
    index.database_bytes = SUPABASE_CLEANUP_BYTES
    code, summary = run_sweep(index, blobs, LIVE, now=NOW)
    assert code == EXIT_OVER_CAPACITY and summary["orphan_rows_deleted"] == 3


@pytest.mark.parametrize(
    "argv", [["--batch-size", "0"], ["--batch-size", "1001"], ["--concurrency", "6"], ["--max-objects", "0"]]
)
def test_cli_rejects_invalid_input(argv: list[str]) -> None:
    assert main(argv) == EXIT_INVALID


def _store(response: dict[str, Any]) -> tuple[S3R2ObjectStore, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    class Client:
        def delete_objects(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(kwargs)
            return response

    store = S3R2ObjectStore("a", "b", "bucket", "base/", "https://example")
    store._client = Client()
    return store, calls


def test_s3_batch_delete_requires_confirmation() -> None:
    store, calls = _store(
        {
            "Deleted": [{"Key": "base/a"}],
            "Errors": [
                {"Key": "base/b", "Code": "NoSuchKey"},
                {"Key": "base/c", "Code": "AccessDenied", "Message": "no"},
            ],
        }
    )
    failed = store.delete_objects(["a", "b", "c", "d"])
    assert set(failed) == {"c", "d"}
    assert calls[0]["Delete"]["Objects"][0] == {"Key": "base/a"}
    with pytest.raises(ValueError):
        store.delete_objects(["k"] * 1001)


def _rest(handler: Any) -> SupabaseSweepIndex:
    client = httpx.Client(base_url="https://example", transport=httpx.MockTransport(handler))
    return SupabaseSweepIndex(client, page_size=1000)


def test_rest_listing_survives_short_pages() -> None:
    data = [{"id": str(i)} for i in range(5)]

    def handler(request: httpx.Request) -> httpx.Response:
        after = request.url.params.get("id", "gt.").removeprefix("gt.")
        return httpx.Response(200, json=[r for r in data if r["id"] > after][:2])

    assert _rest(handler).list_rows() == data


def test_rest_missing_rpc_and_ambiguous_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("stockradar.storage.derived_orphan_sweep.time.sleep", lambda _s: None)
    with pytest.raises(SweepError, match="migration 030"):
        _rest(lambda _r: httpx.Response(404, json={})).delete_rows([])

    posts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        posts.append(1)
        return httpx.Response(504) if len(posts) == 1 else httpx.Response(200, json=0)

    assert _rest(handler).delete_rows(["a", "b"]) == 2


def test_migration_030_contract() -> None:
    sql = (_REPO / "supabase/migrations/030_derived_orphan_sweep_by_id.sql").read_text(
        encoding="utf-8"
    )
    assert sql.count("WHERE id = ANY (p_object_ids)\n    AND status = 'orphan'") == 2
    assert sql.count(f"cardinality(p_object_ids) > {DB_BATCH_MAX}") == 2
    for signature in (
        "delete_orphan_derived_objects_by_id(uuid[])",
        "mark_orphan_derived_objects_purged(uuid[])",
        "derived_storage_capacity()",
    ):
        assert f"REVOKE ALL ON FUNCTION public.{signature}\n  FROM PUBLIC, anon, authenticated;" in sql
        assert f"GRANT EXECUTE ON FUNCTION public.{signature} TO service_role;" in sql
    assert sql.count("GRANT ") == 3
