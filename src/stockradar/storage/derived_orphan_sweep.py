"""Retention-aware, batched cleanup of orphan derived objects.

Contract: docs/contracts/derived_orphan_sweep.md
Retention: ADR-005 section 6.1.
"""
from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from stockradar.storage.phase4_5_rollout import DerivedArtifact, object_key_for, prefix_for
from stockradar.storage.phase45_budget import SUPABASE_CLEANUP_BYTES, SUPABASE_WARN_BYTES
from stockradar.storage.r2_object_store import DELETE_OBJECTS_MAX
from stockradar.storage.web_asof_bundle import (
    physical_bundle_object_key,
    physical_manifest_object_key,
)

# ADR-005 6.1: delete a replaced generation only when distance > 1 and age > 3 days.
REPLACED_KEEP_GENERATIONS = 1
REPLACED_KEEP_DAYS = 3
# ADR-005 6.1: never-committed orphans are kept for 7 days.
UNCOMMITTED_KEEP_DAYS = 7
# A pending generation older than this is treated as abandoned.
ACTIVE_WRITER_WINDOW = timedelta(hours=6)

DB_BATCH_MAX = 5000
DEFAULT_CONCURRENCY = 4
MAX_CONCURRENCY = DB_BATCH_MAX // DELETE_OBJECTS_MAX

LIVE_NON_ORPHAN_STATUSES = frozenset({"committed", "superseded", "pending"})
DEFAULT_SWEEP_KINDS = frozenset({"series", "series_manifest", "snapshot", "snapshot_manifest"})
WEB_ASOF_KINDS = frozenset({"web_asof_bundle", "web_asof_manifest"})

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INVALID = 2
EXIT_WRITER_ACTIVE = 3
EXIT_OVER_CAPACITY = 4

_KEY_DIGEST = re.compile(r"-sha256=([a-f0-9]{64})\.")
_MAX_REPORTED_ERRORS = 20


class SweepError(RuntimeError):
    """Preflight or I/O failure that stops the sweep."""


class WriterActiveError(SweepError):
    """A derived writer is in progress."""


def parse_utc(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        parsed = raw
    else:
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError as exc:
            raise SweepError(f"invalid timestamp: {raw!r}") from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def should_delete_orphan_object_key(
    *,
    object_key: str,
    object_kind: str | None,
    committed_object_keys: set[str],
) -> bool:
    """Do not delete derived-inputs objects, deltas, or keys held by live rows."""
    key = str(object_key or "").strip()
    if not key or key.startswith("derived-inputs/"):
        return False
    if str(object_kind or "") in {"series_seed_delta", "series_repair_delta"}:
        return False
    return key not in committed_object_keys


def _text(row: Mapping[str, Any], name: str) -> str:
    value = row.get(name)
    return "" if value is None else str(value).strip()


def _coordinate(row: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(
        _text(row, name)
        for name in (
            "metric_set_version_id",
            "object_kind",
            "trade_date",
            "instrument_code",
            "series_year",
            "benchmark",
        )
    )


def key_matches_row(row: Mapping[str, Any]) -> bool:
    """True when object_key is exactly the immutable key for this row's generation."""
    key = _text(row, "object_key")
    kind = _text(row, "object_kind")
    set_id = _text(row, "metric_set_version_id")
    gen = _text(row, "generation_id")
    match = _KEY_DIGEST.search(key)
    if not (set_id and gen and match):
        return False
    digest = match.group(1)
    recorded = _text(row, "byte_sha256").lower()
    if recorded and recorded != digest:
        return False
    try:
        if kind == "web_asof_bundle":
            expected = physical_bundle_object_key(
                metric_set_version_id=set_id,
                benchmark=_text(row, "benchmark"),
                as_of=_text(row, "trade_date"),
                generation_id=gen,
                digest=digest,
            )
        elif kind == "web_asof_manifest":
            expected = physical_manifest_object_key(
                metric_set_version_id=set_id,
                as_of=_text(row, "trade_date"),
                generation_id=gen,
                digest=digest,
            )
        elif kind in DEFAULT_SWEEP_KINDS:
            is_series = kind.startswith("series")
            expected = object_key_for(
                prefixes=prefix_for(set_id),
                object_kind=DerivedArtifact.SERIES if is_series else DerivedArtifact.SNAPSHOT,
                trade_date=_text(row, "trade_date"),
                instrument_code=_text(row, "instrument_code"),
                year=int(row["series_year"]) if is_series else None,
                generation_uuid=gen,
                object_sha256=digest,
                manifest=kind.endswith("_manifest"),
            )
        else:
            return False
    except (KeyError, TypeError, ValueError):
        return False
    return key == expected


@dataclass
class SweepPlan:
    orphan_rows: int = 0
    candidates: list[dict[str, Any]] = field(default_factory=list)
    retained: Counter[str] = field(default_factory=Counter)
    probe_key: str = ""

    @property
    def candidate_bytes(self) -> int:
        return sum(int(row.get("size_bytes") or 0) for row in self.candidates)


def plan_sweep(
    rows: Iterable[Mapping[str, Any]],
    *,
    now: datetime,
    delete_rows: bool,
    include_web_asof: bool = False,
    latest_refs: set[tuple[str, str]] | None = None,
) -> SweepPlan:
    """Select orphan rows that are past retention. Pure and deterministic."""
    all_rows = [dict(row) for row in rows]
    kinds = DEFAULT_SWEEP_KINDS | (WEB_ASOF_KINDS if include_web_asof else frozenset())
    refs = latest_refs or set()
    plan = SweepPlan()

    live_keys: set[str] = set()
    history: dict[tuple[str, ...], list[tuple[datetime, str, dict[str, Any]]]] = {}
    probe: tuple[datetime, str] | None = None
    for row in all_rows:
        status = _text(row, "status")
        if status != "orphan":
            live_keys.add(_text(row, "object_key"))
        committed_at = parse_utc(row.get("committed_at_utc"))
        if committed_at is None or _text(row, "object_kind") not in kinds:
            continue
        history.setdefault(_coordinate(row), []).append((committed_at, _text(row, "id"), row))
        if status == "committed" and (probe is None or committed_at > probe[0]):
            probe = (committed_at, _text(row, "object_key"))
    plan.probe_key = probe[1] if probe else ""

    # id -> (distance from the committed head, time it was replaced)
    position: dict[str, tuple[int, datetime]] = {}
    for chain in history.values():
        chain.sort(key=lambda item: (item[0], item[1]), reverse=True)
        if _text(chain[0][2], "status") != "committed":
            continue
        for distance in range(1, len(chain)):
            position[chain[distance][1]] = (distance, chain[distance - 1][0])

    replaced_cutoff = now - timedelta(days=REPLACED_KEEP_DAYS)
    uncommitted_cutoff = now - timedelta(days=UNCOMMITTED_KEEP_DAYS)
    selected: list[tuple[datetime, str, dict[str, Any]]] = []
    for row in all_rows:
        if _text(row, "status") != "orphan":
            continue
        plan.orphan_rows += 1
        row_id = _text(row, "id")
        kind = _text(row, "object_kind")
        reason = ""
        expired_from: datetime | None = None
        if not should_delete_orphan_object_key(
            object_key=_text(row, "object_key"),
            object_kind=kind,
            committed_object_keys=live_keys,
        ):
            reason = "protected"
        elif kind not in kinds:
            reason = "kind_excluded"
        elif not row_id or not key_matches_row(row):
            reason = "unexpected_key"
        elif (_text(row, "generation_id"), _text(row, "instrument_code")) in refs:
            reason = "latest_observation"
        elif row.get("purged_at") and not delete_rows:
            reason = "already_purged"
        elif row.get("committed_at_utc"):
            if row_id not in position:
                reason = "no_committed_successor"
            else:
                distance, expired_from = position[row_id]
                if distance <= REPLACED_KEEP_GENERATIONS:
                    reason = "previous_generation"
                elif expired_from >= replaced_cutoff:
                    reason = "recently_replaced"
        else:
            expired_from = parse_utc(row.get("created_at_utc"))
            if expired_from is None or expired_from >= uncommitted_cutoff:
                reason = "recent_uncommitted"
        if reason or expired_from is None:
            plan.retained[reason or "unknown"] += 1
            continue
        selected.append((expired_from, row_id, row))

    selected.sort(key=lambda item: (item[0], item[1]))
    plan.candidates = [item[2] for item in selected]
    return plan


def capacity_level(database_bytes: int) -> str:
    if database_bytes >= SUPABASE_CLEANUP_BYTES:
        return "cleanup"
    if database_bytes >= SUPABASE_WARN_BYTES:
        return "warning"
    return "ok"


class SweepIndexPort(Protocol):
    def list_rows(self) -> list[dict[str, Any]]: ...

    def list_latest_refs(self) -> set[tuple[str, str]]: ...

    def list_pending_generations(self) -> list[dict[str, Any]]: ...

    def delete_rows(self, ids: list[str]) -> int: ...

    def mark_purged(self, ids: list[str]) -> int: ...

    def capacity(self) -> dict[str, int]: ...


class SweepBlobPort(Protocol):
    def head_object(self, object_key: str) -> Any: ...

    def delete_objects(self, object_keys: list[str]) -> dict[str, str]: ...


@dataclass
class FakeSweepIndex:
    rows: list[dict[str, Any]] = field(default_factory=list)
    latest_refs: set[tuple[str, str]] = field(default_factory=set)
    pending_generations: list[dict[str, Any]] = field(default_factory=list)
    database_bytes: int = 100 * 1024 * 1024
    rpc_available: bool = True

    def list_rows(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.rows]

    def list_latest_refs(self) -> set[tuple[str, str]]:
        return set(self.latest_refs)

    def list_pending_generations(self) -> list[dict[str, Any]]:
        return list(self.pending_generations)

    def _targets(self, ids: list[str]) -> list[dict[str, Any]]:
        if not self.rpc_available:
            raise SweepError("sweep RPC unavailable (migration 030 required)")
        if len(ids) > DB_BATCH_MAX:
            raise SweepError("too many ids")
        wanted = set(ids)
        return [row for row in self.rows if row["id"] in wanted and row["status"] == "orphan"]

    def delete_rows(self, ids: list[str]) -> int:
        gone = {row["id"] for row in self._targets(ids)}
        self.rows = [row for row in self.rows if row["id"] not in gone]
        return len(gone)

    def mark_purged(self, ids: list[str]) -> int:
        targets = [row for row in self._targets(ids) if not row.get("purged_at")]
        for row in targets:
            row["purged_at"] = "2026-01-01T00:00:00+00:00"
        return len(targets)

    def capacity(self) -> dict[str, int]:
        return {"database_bytes": self.database_bytes, "derived_object_index_bytes": 0}


def active_writers(pending: Iterable[Mapping[str, Any]], now: datetime) -> list[str]:
    active: list[str] = []
    for gen in pending:
        seen = parse_utc(gen.get("heartbeat_at")) or parse_utc(gen.get("created_at_utc"))
        if seen is None or now - seen < ACTIVE_WRITER_WINDOW:
            active.append(_text(gen, "id"))
    return sorted(active)


@dataclass(frozen=True)
class SweepOptions:
    dry_run: bool = True
    delete_rows: bool = False
    include_web_asof: bool = False
    batch_size: int = DELETE_OBJECTS_MAX
    concurrency: int = DEFAULT_CONCURRENCY
    max_objects: int | None = None
    max_seconds: float | None = None

    def validate(self) -> None:
        if not 1 <= self.batch_size <= DELETE_OBJECTS_MAX:
            raise ValueError(f"batch_size must be 1..{DELETE_OBJECTS_MAX}")
        if not 1 <= self.concurrency <= MAX_CONCURRENCY:
            raise ValueError(f"concurrency must be 1..{MAX_CONCURRENCY}")
        if self.max_objects is not None and self.max_objects < 1:
            raise ValueError("max_objects must be >= 1")
        if self.max_seconds is not None and self.max_seconds <= 0:
            raise ValueError("max_seconds must be > 0")


def _capacity_report(index: SweepIndexPort) -> dict[str, Any]:
    measured = index.capacity()
    database_bytes = int(measured["database_bytes"])
    return {
        "database_bytes": database_bytes,
        "derived_object_index_bytes": int(measured.get("derived_object_index_bytes") or 0),
        "level": capacity_level(database_bytes),
        "warn_bytes": SUPABASE_WARN_BYTES,
        "cleanup_bytes": SUPABASE_CLEANUP_BYTES,
    }


def run_sweep(
    index: SweepIndexPort,
    blobs: SweepBlobPort,
    options: SweepOptions,
    *,
    now: datetime | None = None,
    archive: Callable[[list[dict[str, Any]]], None] | None = None,
    progress: Callable[[str], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[int, dict[str, Any]]:
    """Run one bounded sweep. Returns (exit_code, summary)."""
    options.validate()
    started = clock()
    current = now or datetime.now(timezone.utc)
    finalize = index.delete_rows if options.delete_rows else index.mark_purged
    errors: list[str] = []
    summary: dict[str, Any] = {
        "status": "ok",
        "dry_run": options.dry_run,
        "delete_orphan_rows": options.delete_rows,
        "include_web_asof": options.include_web_asof,
        "retention": {
            "replaced_keep_generations": REPLACED_KEEP_GENERATIONS,
            "replaced_keep_days": REPLACED_KEEP_DAYS,
            "uncommitted_keep_days": UNCOMMITTED_KEEP_DAYS,
        },
        "r2_object_keys_deleted": 0,
        "orphan_rows_deleted": 0,
        "purged_object_ids": 0,
        "errors": errors,
    }

    def finish(code: int, status: str) -> tuple[int, dict[str, Any]]:
        summary["status"] = status
        summary["exit_code"] = code
        summary["elapsed_seconds"] = round(clock() - started, 1)
        return code, summary

    def check_writers() -> None:
        active = active_writers(index.list_pending_generations(), current)
        if active:
            raise WriterActiveError(f"derived writer active: {', '.join(active[:5])}")

    try:
        finalize([])  # Fails before any R2 delete when migration 030 is missing.
        summary["capacity_before"] = _capacity_report(index)
        if not options.dry_run:
            check_writers()
        plan = plan_sweep(
            index.list_rows(),
            now=current,
            delete_rows=options.delete_rows,
            include_web_asof=options.include_web_asof,
            latest_refs=index.list_latest_refs(),
        )
        todo = plan.candidates[: options.max_objects]
        summary.update(
            orphan_rows=plan.orphan_rows,
            eligible_rows=len(plan.candidates),
            eligible_r2_bytes=plan.candidate_bytes,
            eligible_by_kind=dict(sorted(Counter(r["object_kind"] for r in plan.candidates).items())),
            retained=dict(sorted(plan.retained.items())),
            remaining=len(plan.candidates),
        )
        if todo:
            # A wrong bucket or base prefix would make every delete a silent no-op.
            if not plan.probe_key:
                raise SweepError("no committed object available to verify the R2 location")
            try:
                blobs.head_object(plan.probe_key)
            except Exception as exc:
                raise SweepError(f"R2 location check failed for {plan.probe_key}: {exc}") from exc
    except WriterActiveError as exc:
        errors.append(str(exc))
        return finish(EXIT_WRITER_ACTIVE, "writer_active")
    except Exception as exc:
        errors.append(f"preflight failed: {exc}")
        return finish(EXIT_FAILED, "preflight_failed")

    if options.dry_run:
        summary["capacity_after"] = summary["capacity_before"]
        return finish(EXIT_OK, "dry_run")

    def delete_batch(batch: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
        keys = [_text(row, "object_key") for row in batch]
        try:
            failed = blobs.delete_objects(keys)
        except Exception as exc:
            return [], [f"r2 batch delete failed ({len(keys)} keys): {exc}"]
        done = [_text(row, "id") for row in batch if _text(row, "object_key") not in failed]
        return done, [f"r2 delete failed {key}: {msg}" for key, msg in failed.items()]

    counter = "orphan_rows_deleted" if options.delete_rows else "purged_object_ids"
    wave_size = options.batch_size * options.concurrency
    stop = ""
    with ThreadPoolExecutor(max_workers=options.concurrency) as pool:
        for offset in range(0, len(todo), wave_size):
            if options.max_seconds is not None and clock() - started >= options.max_seconds:
                stop = "time_limit"
                break
            wave = todo[offset : offset + wave_size]
            try:
                check_writers()
                if archive is not None:
                    archive(wave)
            except WriterActiveError as exc:
                errors.append(str(exc))
                return finish(EXIT_WRITER_ACTIVE, "writer_active")
            except Exception as exc:
                errors.append(f"stopped before delete: {exc}")
                return finish(EXIT_FAILED, "failed")
            batches = [
                wave[i : i + options.batch_size] for i in range(0, len(wave), options.batch_size)
            ]
            done: list[str] = []
            for ids, batch_errors in pool.map(delete_batch, batches):
                done.extend(ids)
                errors.extend(batch_errors[: max(0, _MAX_REPORTED_ERRORS - len(errors))])
            summary["r2_object_keys_deleted"] += len(done)
            if done:
                try:
                    count = finalize(done)
                except Exception as exc:
                    errors.append(f"db finalize failed: {exc}")
                    return finish(EXIT_FAILED, "failed")
                summary[counter] += count
                summary["remaining"] -= count
                if count != len(done):
                    errors.append(f"db finalize touched {count} of {len(done)} rows")
            if errors:
                return finish(EXIT_FAILED, "failed")
            if progress is not None:
                progress(f"swept {summary[counter]}/{len(todo)} remaining={summary['remaining']}")

    try:
        summary["capacity_after"] = _capacity_report(index)
    except Exception as exc:
        errors.append(f"capacity check failed: {exc}")
        return finish(EXIT_FAILED, "failed")
    if summary["capacity_after"]["level"] == "cleanup":
        errors.append(
            "database size is at or above the ADR-004 cleanup threshold; "
            "run VACUUM (FULL, ANALYZE) public.derived_object_index"
        )
        return finish(EXIT_OVER_CAPACITY, "over_capacity")
    if summary["remaining"] > 0:
        return finish(EXIT_OK, stop or "object_limit")
    return finish(EXIT_OK, "ok")


_ROW_COLUMNS = (
    "id,object_kind,metric_set_version_id,trade_date,instrument_code,series_year,"
    "benchmark,object_key,byte_sha256,size_bytes,status,committed_at_utc,"
    "created_at_utc,generation_id,purged_at"
)
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504, 520, 522, 524})


class SupabaseSweepIndex:
    """PostgREST adapter. Needs migration 030."""

    def __init__(self, client: Any, *, page_size: int = 1000, attempts: int = 4) -> None:
        self._client = client
        self._page_size = page_size
        self._attempts = attempts

    @classmethod
    def from_env(cls) -> SupabaseSweepIndex:
        import httpx

        from stockradar.storage.supabase_client import SupabaseRestAdapter, _auth_headers

        base = SupabaseRestAdapter.from_env()
        return cls(
            httpx.Client(
                base_url=base.base_url,
                headers=_auth_headers(base.secret_key),
                timeout=90.0,
            )
        )

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> tuple[Any, bool]:
        """Return (payload, retried)."""
        import httpx

        last = ""
        for attempt in range(self._attempts):
            if attempt:
                time.sleep(2.0 * attempt)
            try:
                resp = self._client.request(method, path, params=params, json=body)
            except httpx.TransportError as exc:
                last = f"{type(exc).__name__}: {exc}"
                continue
            if resp.status_code in _RETRY_STATUS:
                last = f"HTTP {resp.status_code}: {resp.text[:300]}"
                continue
            if resp.status_code == 404 and "/rpc/" in path:
                raise SweepError(f"sweep RPC unavailable (migration 030 required): {path}")
            if resp.status_code >= 400:
                raise SweepError(f"{method} {path} HTTP {resp.status_code}: {resp.text[:300]}")
            return resp.json(), attempt > 0
        raise SweepError(f"{method} {path} failed after {self._attempts} attempts: {last}")

    def _get(self, table: str, params: dict[str, str]) -> list[dict[str, Any]]:
        payload, _ = self._call("GET", f"/rest/v1/{table}", params=params)
        if not isinstance(payload, list):
            raise SweepError(f"unexpected payload from {table}")
        return payload

    def _rpc(self, name: str, body: dict[str, Any]) -> tuple[Any, bool]:
        return self._call("POST", f"/rest/v1/rpc/{name}", body=body)

    def list_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        after = ""
        while True:
            params = {"select": _ROW_COLUMNS, "order": "id.asc", "limit": str(self._page_size)}
            if after:
                params["id"] = f"gt.{after}"
            page = self._get("derived_object_index", params)
            if not page:
                return rows
            rows.extend(page)
            after = str(page[-1]["id"])

    def list_latest_refs(self) -> set[tuple[str, str]]:
        refs: set[tuple[str, str]] = set()
        offset = 0
        while True:
            page = self._get(
                "latest_derived_observations",
                {
                    "select": "generation_id,instrument_code",
                    "generation_id": "not.is.null",
                    "order": "metric_set_version_id.asc,instrument_code.asc",
                    "limit": str(self._page_size),
                    "offset": str(offset),
                },
            )
            if not page:
                return refs
            refs.update((str(r["generation_id"]), str(r["instrument_code"])) for r in page)
            offset += len(page)

    def list_pending_generations(self) -> list[dict[str, Any]]:
        return self._get(
            "derived_generation_runs",
            {
                "status": "eq.pending",
                "select": "id,heartbeat_at,created_at_utc",
                "order": "created_at_utc.desc",
                "limit": "100",
            },
        )

    def _finalize(self, name: str, ids: list[str], leftover: dict[str, str]) -> int:
        payload, retried = self._rpc(name, {"p_object_ids": ids})
        count = int(payload)
        if not retried or count == len(ids):
            return count
        # An earlier attempt may have committed before its response was lost.
        for i in range(0, len(ids), 100):
            chunk = ",".join(ids[i : i + 100])
            if self._get(
                "derived_object_index",
                {"id": f"in.({chunk})", "select": "id", "limit": "1", **leftover},
            ):
                return count
        return len(ids)

    def delete_rows(self, ids: list[str]) -> int:
        return self._finalize("delete_orphan_derived_objects_by_id", ids, {})

    def mark_purged(self, ids: list[str]) -> int:
        return self._finalize("mark_orphan_derived_objects_purged", ids, {"purged_at": "is.null"})

    def capacity(self) -> dict[str, int]:
        payload, _ = self._rpc("derived_storage_capacity", {})
        if not isinstance(payload, dict) or not payload.get("database_bytes"):
            raise SweepError("unexpected payload from derived_storage_capacity")
        return {key: int(value) for key, value in payload.items()}
