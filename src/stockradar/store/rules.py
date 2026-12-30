"""保存層の純粋な規則（本番と Fake で共有）。"""
from __future__ import annotations

from datetime import date

from stockradar.core.codec import digest, sha256
from stockradar.store.api import ConflictError, DerivedPart

# kind -> (prefix, 既定の拡張子)
KINDS: dict[str, tuple[str, str]] = {
    "price_store": ("cache/ohlc-store-v3/", ".zip"),
    "index_store": ("cache/index-store-v2/", ".zip"),
    "daily_input": ("derived-inputs/daily/", ".csv.gz"),
    "quality": ("quality/daily/", ".json.gz"),
    "history_quality": ("quality/history/", ".json.gz"),
    "universe_daily": ("cache/universe-daily/", ".csv.gz"),
    "delisted_list": ("cache/delisted/", ".json.gz"),
    "event_cache": ("cache/events/", ".json.gz"),
    "monthly": ("monthly/", ".zip"),
    "monthly_candidate": ("monthly-candidates/", ".zip"),
    "published_csv": ("published/csv/", ".csv"),
    "published_xlsx": ("published/xlsx/", ".xlsx"),
    "archive": ("archive/originals/", ""),
    "legacy_input": ("derived-inputs/snapshots/", ""),
    "run_artifact": ("runs/", ""),
}

# (profile, mode) -> 必要な lifecycle
WRITE_POLICY: dict[tuple[str, str], str] = {
    ("snapshot_only", "normal"): "active",
    ("snapshot_only", "reconcile"): "active",
    ("snapshot_only", "backfill"): "shadow",
    ("web_asof", "normal"): "active",
    ("web_asof", "reconcile"): "active",
}

PROFILE_PARTS: dict[str, frozenset[tuple[str, str | None]]] = {
    "snapshot_only": frozenset({("snapshot", None), ("snapshot_manifest", None)}),
    "web_asof": frozenset({("web_asof_bundle", "topix"), ("web_asof_bundle", "nikkei"), ("web_asof_manifest", None)}),
}


def object_key(kind: str, slot: str, object_id: str, content_sha: str, suffix: str = "") -> str:
    if kind not in KINDS:
        raise ValueError(f"unregistered storage kind: {kind}")
    if not slot or ".." in slot or slot.startswith("/"):
        raise ValueError(f"invalid slot: {slot!r}")
    prefix, default = KINDS[kind]
    return f"{prefix}{slot}/{object_id}-{content_sha[:16]}{suffix or default}"


def check_put(current_sha: str | None, new_sha: str, expected: str | None) -> str:
    """'noop' | 'create' | 'replace'。"""
    if current_sha == new_sha:
        return "noop"
    if expected is None:
        if current_sha is not None:
            raise ConflictError("slot already committed with different content")
        return "create"
    if current_sha != expected:
        raise ConflictError("expected digest mismatch")
    return "replace"


def generation_digest(parts: list[DerivedPart]) -> str:
    return digest(sorted([p.object_kind, p.benchmark or "", p.logical_digest] for p in parts))


def check_generation(profile: str, mode: str, lifecycle: str, parts: list[DerivedPart],
                     current: str | None, expected: str | None) -> str:
    need = WRITE_POLICY.get((profile, mode))
    if need is None or need != lifecycle:
        raise ConflictError(f"write not allowed: {profile}/{mode}/{lifecycle}")
    if sorted((p.object_kind, p.benchmark or "") for p in parts) != sorted(
        (k, b or "") for k, b in PROFILE_PARTS[profile]
    ):
        raise ConflictError(f"unexpected parts for {profile}")
    if (mode == "reconcile") != (expected is not None):
        raise ConflictError("expected digest is required for reconcile and forbidden otherwise")
    return check_put(current, generation_digest(parts), expected)


def part_key(set_id: str, day: date, gen_id: str, part: DerivedPart) -> str:
    h = sha256(part.data)
    d = day.isoformat()
    if part.object_kind == "snapshot":
        return f"derived-snapshots/metric-set={set_id}/trade-date={d}/generation={gen_id}/indicators-sha256={h}.parquet"
    if part.object_kind == "snapshot_manifest":
        return f"derived-snapshots/metric-set={set_id}/trade-date={d}/generation={gen_id}/manifest-sha256={h}.json"
    if part.object_kind == "web_asof_bundle":
        return (f"derived-web-asof/metric-set={set_id}/benchmark={part.benchmark}/as-of={d}/"
                f"generation={gen_id}/bundle-sha256={h}.json.gz")
    if part.object_kind == "web_asof_manifest":
        return f"derived-web-asof/metric-set={set_id}/as-of={d}/generation={gen_id}/manifest-sha256={h}.json"
    raise ValueError(part.object_kind)
