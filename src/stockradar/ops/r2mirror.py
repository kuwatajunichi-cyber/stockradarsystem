"""R2 ミラー。stockradar.store.blobs への依存をここに閉じ込める。"""
from __future__ import annotations

import importlib
import os
from collections.abc import Mapping
from typing import Any

from stockradar.ops.mirror import MONTH_RE, MirrorError, MonthEntry, physical


class R2Mirror:
    def __init__(self, blobs: Any, cfg: Mapping[str, Any]):
        self.blobs, self.cfg = blobs, cfg

    @classmethod
    def open(cls, cfg: Mapping[str, Any], env: Mapping[str, str] | None = None) -> "R2Mirror":
        mod = importlib.import_module("stockradar.store.blobs")
        return cls(mod.open_blobs(None if env is os.environ else env), cfg)

    def put(self, directory: str, name: str, data: bytes, content_type: str) -> None:
        self.blobs.mirror_put(physical(directory, self.cfg) + name, data, content_type)

    def list_months(self, root: str) -> list[MonthEntry]:
        prefix = physical(root + "/", self.cfg)
        groups: dict[str, list[str]] = {}
        for info in self.blobs.list(prefix):
            month, sep, _ = info.key[len(prefix):].partition("/")
            if sep and MONTH_RE.match(month):
                groups.setdefault(month, []).append(info.key)
        return [MonthEntry(root, m, tuple(sorted(ks))) for m, ks in sorted(groups.items())]

    def delete_month(self, entry: MonthEntry) -> None:
        keys = list(entry.handle)
        res = self.blobs.delete(keys)
        missing = len(set(keys) - set(res.deleted))
        if res.failed or missing:
            sample = next(iter(res.failed.values()), "delete not confirmed")
            raise MirrorError(f"r2 delete failed for {max(len(res.failed), missing)} of {len(keys)} objects: {sample}")
