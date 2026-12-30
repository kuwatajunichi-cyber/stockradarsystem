"""削除・照合・容量集計が使う管理用の口。LedgerStore と FakeStore の両方を同じ形で扱う。"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timezone
from typing import Any, Protocol

from stockradar.store.api import StorageError
from stockradar.store.blobs import BlobStore, MemoryBlobs

SECTIONS = ("objects", "generations", "legacy")
MIGRATED = "legacy_migration_complete"
SHRINK = "bundle_shrink"
CURRENT_KINDS = ("price_store", "index_store", "delisted_list", "event_cache")
LIVE = ("pending", "committed", "superseded")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class Backend(Protocol):
    blobs: BlobStore

    def inventory(self) -> list[dict[str, Any]]: ...

    def context(self, now: datetime) -> dict[str, Any]: ...

    def start(self, run_id: str, now: datetime, source: str, planned: int) -> None: ...

    def finish(self, run_id: str, now: datetime, result: dict[str, Any]) -> None: ...

    def expire_pending(self, before: datetime, now: datetime) -> int: ...

    def claim(self, run_id: str, now: datetime, items: list[dict[str, str]]) -> dict[str, Any]: ...

    def complete(self, now: datetime, items: list[dict[str, str]]) -> int: ...

    def prune(self, now: datetime, rules: dict[str, int]) -> dict[str, Any]: ...

    def audit_keys(self) -> list[list[Any]]: ...

    def record_audit(self, now: datetime, total: int, unindexed: int, count: int, summary: dict[str, Any],
                     legacy: dict[str, int] | None = None) -> None: ...

    def capacity(self) -> dict[str, Any]: ...

    def set_marker(self, name: str, value: dict[str, Any] | None) -> None: ...


class LedgerBackend:
    def __init__(self, store: Any):
        self.store = store
        self.blobs: BlobStore = store.blobs

    def inventory(self) -> list[dict[str, Any]]:
        out = []
        for s in SECTIONS:
            out += [{**r, "section": s} for r in self.store.pages(
                "store_gc_inventory", lambda r: r["id"], limit=2000, p_section=s)]
        return out

    def context(self, now: datetime) -> dict[str, Any]:
        return self.store.call("store_gc_context", p_now=now.isoformat())

    def start(self, run_id: str, now: datetime, source: str, planned: int) -> None:
        self.store.call("store_gc_start", p_run_id=run_id, p_now=now.isoformat(), p_source=source, p_planned=planned)

    def finish(self, run_id: str, now: datetime, result: dict[str, Any]) -> None:
        self.store.call("store_gc_finish", p_run_id=run_id, p_now=now.isoformat(), p_result=result)

    def expire_pending(self, before: datetime, now: datetime) -> int:
        r = self.store.call("store_gc_expire_pending", p_before=before.isoformat(), p_now=now.isoformat())
        return int(r["objects"]) + int(r["generations"])

    def claim(self, run_id: str, now: datetime, items: list[dict[str, str]]) -> dict[str, Any]:
        return self.store.call("store_gc_claim", p_run_id=run_id, p_now=now.isoformat(), p_items=items)

    def complete(self, now: datetime, items: list[dict[str, str]]) -> int:
        return int(self.store.call("store_gc_complete", p_now=now.isoformat(), p_items=items)["purged"])

    def prune(self, now: datetime, rules: dict[str, int]) -> dict[str, Any]:
        return self.store.call("store_prune", p_now=now.isoformat(), p_rules=rules)

    def audit_keys(self) -> list[list[Any]]:
        out: list[list[Any]] = []
        for s in ("objects", "derived", "legacy"):
            out += self.store.pages("store_audit_keys", lambda r: r[0], limit=10000, p_section=s)
        return out

    def record_audit(self, now: datetime, total: int, unindexed: int, count: int, summary: dict[str, Any],
                     legacy: dict[str, int] | None = None) -> None:
        self.store.rpc("store_record_audit", p_now=now.isoformat(), p_total=total, p_unindexed=unindexed,
                       p_count=count, p_summary=summary, p_legacy=legacy or {})

    def capacity(self) -> dict[str, Any]:
        return self.store.call("store_capacity")

    def set_marker(self, name: str, value: dict[str, Any] | None) -> None:
        self.store.set_marker(name, value)


def meta_refs(meta: dict[str, Any], hard: bool) -> list[str]:
    """store__meta_refs と同じ規則。"""
    keys = ("input_id", "parent_id") if hard else ("price_store_id", "index_store_id", "price_store", "index_store")
    vals = [meta.get(k) for k in keys]
    more = meta.get("refs" if hard else "soft_refs")
    if isinstance(more, list):
        vals += more
    return sorted({v for v in vals if isinstance(v, str) and _UUID.match(v)})


@dataclass
class FakeBackend:
    """FakeStore 上の管理操作。FakeStore が持たない時刻と状態はここに持つ。"""

    store: Any
    blobs: BlobStore = field(init=False)
    markers: dict[str, Any] = field(default_factory=dict)
    times: dict[str, dict[str, datetime]] = field(default_factory=lambda: defaultdict(dict))
    legacy: dict[str, dict[str, Any]] = field(default_factory=dict)
    retired: dict[str, datetime] = field(default_factory=dict)
    runs: dict[str, dict[str, Any]] = field(default_factory=dict)
    audits: list[dict[str, Any]] = field(default_factory=list)
    pruned: list[dict[str, int]] = field(default_factory=list)
    old_caches_pending: bool = False
    extra_indexed: int = 0

    def __post_init__(self) -> None:
        self.blobs = MemoryBlobs(self.store.blobs, now=self.store.now)

    def add_legacy(self, table: str, ident: str, keys: list[str], *, slot: str = "",
                   created_at: datetime | None = None, size: int = 0) -> str:
        i = f"{table}:{ident}"
        self.legacy[i] = {"section": "legacy", "id": i, "kind": table, "slot": slot, "keys": keys, "size": size,
                          "status": "legacy", "created_at": created_at or self.store.now, "legacy": True}
        return i

    def _complete(self, o: Any) -> bool:
        strict = isinstance(o.meta.get("replaces"), dict)
        have = {g.profile for g in self.store.gens.values() if g.status == "committed" and g.trade_date.isoformat() == o.slot
                and (g.input_id == o.id or (not strict and g.set_id == o.meta.get("set_id")))}
        pub = {c.kind for c in self.store.objects.values() if c.slot == o.slot and c.status == "committed"
               and c.kind in ("published_csv", "published_xlsx") and c.meta.get("input_id") == o.id}
        return len(have) == 2 and len(pub) == 2

    def _ended(self, ident: str, later: list[datetime], default: datetime) -> datetime:
        return self.times[ident].get("ended_at") or (min(later) if later else default)

    def inventory(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        objs = list(self.store.objects.values())
        for n, o in enumerate(objs):
            if o.status == "purged":
                continue
            t = self.times[o.id]
            created = t.get("created_at") or o.created_at or self.store.now
            committed = t.get("committed_at") or o.committed_at
            later = [self.times[x.id].get("committed_at") or x.committed_at or self.store.now
                     for x in objs[n + 1:] if (x.kind, x.slot) == (o.kind, o.slot)]
            soft = meta_refs(o.meta, False)
            out.append({"section": "objects", "id": o.id, "kind": o.kind, "slot": o.slot, "keys": [o.key],
                        "size": o.size, "status": o.status, "created_at": created, "committed_at": committed,
                        "ended_at": self._ended(o.id, later, created) if o.status in ("superseded", "orphan") else None,
                        "purging_at": t.get("purging_at"), "refs": meta_refs(o.meta, True), "soft_refs": soft,
                        "run_id": o.meta.get("run_id"),
                        "complete": self._complete(o) if soft and o.status == "committed" else True})
        gens = list(self.store.gens.values())
        for n, g in enumerate(gens):
            if g.status == "purged":
                continue
            t = self.times[g.id]
            created = t.get("created_at") or datetime.combine(g.trade_date, time(8), timezone.utc)
            later = [self.times[x.id].get("created_at") or self.store.now for x in gens[n + 1:]
                     if (x.set_id, x.trade_date, x.profile) == (g.set_id, g.trade_date, g.profile)]
            out.append({"section": "generations", "id": g.id, "kind": g.profile, "slot": g.trade_date.isoformat(),
                        "group": g.set_id, "keys": [p["key"] for p in g.objects],
                        "size": sum(p["size"] for p in g.objects), "status": g.status, "created_at": created,
                        "committed_at": t.get("committed_at", created),
                        "ended_at": self._ended(g.id, later, created) if g.status in ("superseded", "orphan") else None,
                        "purging_at": t.get("purging_at"), "refs": [g.input_id] if g.input_id else []})
        out += [dict(r) for r in self.legacy.values() if r["status"] != "purged"]
        return out

    def context(self, now: datetime) -> dict[str, Any]:
        return {"pins": sorted({i for (i, _), u in self.store.pins.items() if u > now}),
                "running": self.store.running_runs(), "markers": dict(self.markers),
                "retired_sets": dict(self.retired)}

    def start(self, run_id: str, now: datetime, source: str, planned: int) -> None:
        self.runs[run_id] = {"source": source, "planned": planned}

    def finish(self, run_id: str, now: datetime, result: dict[str, Any]) -> None:
        self.runs[run_id].update(result)

    def _set(self, section: str, ident: str, status: str) -> None:
        if section == "legacy":
            self.legacy[ident]["status"] = status
            return
        table = self.store.objects if section == "objects" else self.store.gens
        table[ident] = replace(table[ident], status=status)

    def expire_pending(self, before: datetime, now: datetime) -> int:
        n = 0
        for r in self.inventory():
            if r["status"] == "pending" and r["created_at"] <= before:
                self._set(r["section"], r["id"], "orphan")
                self.times[r["id"]]["ended_at"] = now
                n += 1
        return n

    def claim(self, run_id: str, now: datetime, items: list[dict[str, str]]) -> dict[str, Any]:
        inv = {r["id"]: r for r in self.inventory()}
        pins = set(self.context(now)["pins"])
        claimed, skipped = [], []
        for it in items:
            r = inv.get(it["id"])
            reason = None
            if r is None:
                reason = "missing"
            elif r["status"] != "purging":
                if r["status"] != it["status"]:
                    reason = "changed"
                elif r["id"] in pins:
                    reason = "pinned"
                elif r["section"] == "legacy" and MIGRATED not in self.markers:
                    reason = "legacy_gate"
                elif r["status"] == "committed" and r["kind"] in CURRENT_KINDS:
                    reason = "current"
                elif any(r["id"] in (c.get("refs") or []) and c["status"] in LIVE for c in inv.values()):
                    reason = "referenced"
            if reason:
                skipped.append({"section": it["section"], "id": it["id"], "reason": reason})
                continue
            assert r is not None
            r["status"] = "purging"
            self._set(r["section"], r["id"], "purging")
            self.times[r["id"]].setdefault("purging_at", now)
            claimed.append({"section": r["section"], "id": r["id"], "keys": r["keys"]})
        return {"claimed": claimed, "skipped": skipped}

    def complete(self, now: datetime, items: list[dict[str, str]]) -> int:
        for it in items:
            self._set(it["section"], it["id"], "purged")
            self.times[it["id"]]["purged_at"] = now
        return len(items)

    def prune(self, now: datetime, rules: dict[str, int]) -> dict[str, Any]:
        self.pruned.append(dict(rules))
        self.store.pins = {k: u for k, u in self.store.pins.items() if u > now}
        return {}

    def audit_keys(self) -> list[list[Any]]:
        out: list[list[Any]] = []
        for r in self.inventory():
            if r["section"] == "legacy":
                out.append([r["id"], r["keys"], r["size"], r["status"], "legacy"])
            elif r["section"] == "objects":
                out.append([r["id"], r["keys"][0], r["size"], r["status"], "managed"])
            else:
                out += [[f"{r['id']}:{i}", p["key"], p["size"], r["status"], "managed"]
                        for i, p in enumerate(self.store.gens[r["id"]].objects)]
        return out

    def _indexed(self) -> int:
        fix = self.audits[-1]["legacy"] if self.audits else {}
        return self.extra_indexed + sum(fix.get(r["id"], r["size"]) for r in self.inventory())

    def record_audit(self, now: datetime, total: int, unindexed: int, count: int, summary: dict[str, Any],
                     legacy: dict[str, int] | None = None) -> None:
        self.audits.append({"legacy": dict(legacy or {}), "measured_at": now, "total_bytes": total, "indexed_bytes": self._indexed(),
                            "unindexed_bytes": unindexed, "summary": summary})

    def capacity(self) -> dict[str, Any]:
        return {"indexed_bytes": self._indexed(), "database_bytes": 0, "audit": self.audits[-1] if self.audits else None,
                "old_caches_pending": self.old_caches_pending, "markers": dict(self.markers)}

    def set_marker(self, name: str, value: dict[str, Any] | None) -> None:
        if value is None:
            self.markers.pop(name, None)
        else:
            self.markers[name] = {"value": value, "set_at": self.store.now}


def backend_for(store: Any) -> Backend:
    guarded = getattr(store, "guarded_backend", None)  # 中断を制御する包み（pipeline.guard）
    if guarded is not None:
        return guarded()
    if isinstance(store, (LedgerBackend, FakeBackend)):
        return store
    if hasattr(store, "transport") and hasattr(store, "pages"):
        return LedgerBackend(store)
    from stockradar.store.fake import FakeStore

    if isinstance(store, FakeStore):
        b = getattr(store, "_store_backend", None)
        if b is None:
            b = FakeBackend(store)
            store._store_backend = b  # type: ignore[attr-defined]
        return b
    raise StorageError(f"unsupported store for maintenance: {type(store).__name__}")
