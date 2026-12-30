"""読み取りは本物、書き込みはメモリに閉じる Store。replay と試行に使う。"""
from __future__ import annotations

from typing import Any

from stockradar.store.api import StoredObject
from stockradar.store.fake import FakeStore


class OverlayStore:
    def __init__(self, base: Any):
        self.base = base
        self.local = FakeStore()

    def _mine(self, kind: str, slot: str) -> StoredObject | None:
        return self.local.get(kind, slot)

    def get(self, kind: str, slot: str) -> StoredObject | None:
        return self._mine(kind, slot) or self.base.get(kind, slot)

    def get_by_id(self, object_id: str) -> StoredObject:
        return self.local.objects.get(object_id) or self.base.get_by_id(object_id)

    def list(self, kind: str, start: str | None = None, end: str | None = None) -> list[StoredObject]:
        merged = {o.slot: o for o in self.base.list(kind, start, end)}
        merged.update({o.slot: o for o in self.local.list(kind, start, end)})
        return [merged[k] for k in sorted(merged)]

    def read(self, obj: StoredObject) -> bytes:
        return (self.local if obj.id in self.local.objects else self.base).read(obj)

    def put(self, kind: str, slot: str, data: bytes, *, meta: dict[str, Any] | None = None,
            expected: str | None = None, idempotency_key: str | None = None, suffix: str = "") -> StoredObject:
        if self._mine(kind, slot) is None:
            cur = self.base.get(kind, slot)
            if cur is not None:
                self.local.put(kind, slot, self.base.read(cur), meta=cur.meta)
        return self.local.put(kind, slot, data, meta=meta, expected=expected,
                              idempotency_key=idempotency_key, suffix=suffix)

    def pin(self, object_id: str, holder: str, until: Any) -> None:
        self.local.pin(object_id, holder, until)

    def unpin(self, holder: str) -> None:
        self.local.unpin(holder)

    def __getattr__(self, name: str) -> Any:
        if name in ("active_set", "metric_set", "generation", "generations", "read_part", "mirrors"):
            return getattr(self.base, name)
        raise AttributeError(f"{name} is not available on a read-only overlay")
