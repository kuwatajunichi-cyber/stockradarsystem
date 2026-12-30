"""移行処理（pipeline.migrate.LegacySource）向けの旧データ読取口。"""
from __future__ import annotations

from typing import Any

from stockradar.store import lifecycle
from stockradar.store.api import StorageError
from stockradar.store.backend import MIGRATED
from stockradar.store.ledger import LedgerStore

LEGACY_TABLES = ("artifact_index", "cache_index", "cache_pointers", "monthly_snapshots", "publish_status")


def is_legacy_key(key: str) -> bool:
    o = lifecycle.classify(key)
    return o is not None and o.section == "legacy"


class LedgerLegacySource:
    def __init__(self, store: LedgerStore):
        self.store = store

    def rows(self, table: str) -> list[dict[str, Any]]:
        """削除に入っていない旧索引の行。"""
        if table not in LEGACY_TABLES:
            raise StorageError(f"not a legacy table: {table}")
        return self.store.select(table, purge_state=None)

    def keys(self, prefix: str) -> list[tuple[str, str]]:
        """旧領域の (キー, 更新日時 ISO)。"""
        if not prefix:
            raise StorageError("prefix is required")
        return [(b.key, b.modified.isoformat() if b.modified else "")
                for b in self.store.blobs.list(prefix) if is_legacy_key(b.key)]

    def read(self, key: str) -> bytes:
        if not is_legacy_key(key):
            raise StorageError(f"not a legacy key: {key[:120]}")
        return self.store.blobs.get(key)

    def mark_complete(self, detail: dict[str, Any]) -> None:
        self.store.set_marker(MIGRATED, dict(detail))

    def is_complete(self) -> bool:
        return MIGRATED in self.store.markers()
