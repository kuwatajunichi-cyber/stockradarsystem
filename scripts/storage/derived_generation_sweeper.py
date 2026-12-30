"""Derived orphan sweeper CLI.

Deletes R2 objects and derived_object_index rows for status=orphan rows past
the ADR-005 retention window, in batches. Contract: docs/contracts/derived_orphan_sweep.md
Does not delete derived-inputs objects or any key held by a live row.
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from stockradar.storage.derived_orphan_sweep import (  # noqa: E402
    DEFAULT_CONCURRENCY,
    EXIT_INVALID,
    EXIT_OVER_CAPACITY,
    LIVE_NON_ORPHAN_STATUSES,
    MAX_CONCURRENCY,
    SupabaseSweepIndex,
    SweepOptions,
    run_sweep,
    should_delete_orphan_object_key,
)
from stockradar.storage.r2_object_store import DELETE_OBJECTS_MAX, S3R2ObjectStore  # noqa: E402
from stockradar.storage.r2_staging import _load_dotenv  # noqa: E402

__all__ = ["LIVE_NON_ORPHAN_STATUSES", "main", "should_delete_orphan_object_key"]


def _archiver(path: Path) -> Callable[[list[dict[str, Any]]], None]:
    path.parent.mkdir(parents=True, exist_ok=True)

    def write(rows: list[dict[str, Any]]) -> None:
        with gzip.open(path, "at", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    return write


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sweep derived orphans past retention.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json-summary", default=None)
    parser.add_argument(
        "--delete-orphan-rows",
        action="store_true",
        help="Physically DELETE swept rows. Without it, rows are only marked purged_at.",
    )
    parser.add_argument(
        "--include-web-asof",
        action="store_true",
        help="Also sweep replaced derived-web-asof bundles (kept by default).",
    )
    parser.add_argument("--batch-size", type=int, default=DELETE_OBJECTS_MAX)
    parser.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help=f"Parallel R2 batches (1..{MAX_CONCURRENCY}).",
    )
    parser.add_argument("--max-objects", type=int, default=None)
    parser.add_argument("--max-seconds", type=float, default=None)
    parser.add_argument(
        "--archive",
        type=Path,
        default=None,
        help="Append swept index rows to this .jsonl.gz before deleting them.",
    )
    args = parser.parse_args(argv)
    options = SweepOptions(
        dry_run=args.dry_run,
        delete_rows=args.delete_orphan_rows,
        include_web_asof=args.include_web_asof,
        batch_size=args.batch_size,
        concurrency=args.concurrency,
        max_objects=args.max_objects,
        max_seconds=args.max_seconds,
    )
    try:
        options.validate()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_INVALID

    _load_dotenv()
    try:
        index = SupabaseSweepIndex.from_env()
        blobs = S3R2ObjectStore.from_env()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_INVALID
    blobs.warm_client()

    code, summary = run_sweep(
        index,
        blobs,
        options,
        archive=_archiver(args.archive) if args.archive else None,
        progress=lambda message: print(f"[sweep] {message}", file=sys.stderr, flush=True),
    )
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    print(text)
    if args.json_summary:
        Path(args.json_summary).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_summary).write_text(text + "\n", encoding="utf-8")
    level = (summary.get("capacity_after") or summary.get("capacity_before") or {}).get("level")
    if level in {"warning", "cleanup"} and code != EXIT_OVER_CAPACITY:
        print(f"warning: database size level is {level}", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
