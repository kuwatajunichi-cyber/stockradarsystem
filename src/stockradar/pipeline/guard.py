"""保存層と配布を包み、中断の確認を差し込む。

読取の前には中断を確かめる。書込みは 1 件ずつ保護区間で行い、中断後の書込みを始めさせない。
分類のないメソッドは書込みとして扱う。isinstance と属性の読み書きは包む前と同じに振る舞う。
"""
from __future__ import annotations

import functools
import inspect
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from stockradar.core import interrupt

STORE_READS = frozenset({"get", "get_by_id", "list", "read", "active_set", "metric_set", "generation",
                         "generation_by_id", "generations", "read_part", "running_runs", "mirrors",
                         "failed_mirrors", "select", "pages", "markers"})
STORE_PASS = frozenset({"close"})
RPC_READS = frozenset({"ops_list_slots", "store_gc_context", "store_capacity", "store_select",
                       "store_get_markers", "store_running_runs"})
BACKEND_READS = frozenset({"inventory", "context", "audit_keys", "capacity"})
BLOB_READS = frozenset({"get", "head", "list", "scan_bucket"})
LEGACY_READS = frozenset({"rows", "keys", "read", "is_complete"})


def reading(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def call(*a: Any, **k: Any) -> Any:
        interrupt.checkpoint()
        return fn(*a, **k)
    return call


def writing(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def call(*a: Any, **k: Any) -> Any:
        with interrupt.commit():
            return fn(*a, **k)
    return call


def _rpc(fn: Callable[..., Any]) -> Callable[..., Any]:
    r, w = reading(fn), writing(fn)

    @functools.wraps(fn)
    def call(name: str, *a: Any, **k: Any) -> Any:
        return (r if name in RPC_READS else w)(name, *a, **k)
    return call


class _Guard:
    __slots__ = ("_g_target", "_g_reads", "_g_cache", "_g_kind")

    def __init__(self, target: Any, reads: frozenset[str], kind: str):
        object.__setattr__(self, "_g_target", target)
        object.__setattr__(self, "_g_reads", reads)
        object.__setattr__(self, "_g_cache", {})
        object.__setattr__(self, "_g_kind", kind)

    @property  # type: ignore[misc]
    def __class__(self) -> type:  # type: ignore[override]
        return type(self._g_target)

    def __repr__(self) -> str:
        return f"<guarded {self._g_target!r}>"

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._g_target, name, value)
        self._g_cache.pop(name, None)

    def __delattr__(self, name: str) -> None:
        delattr(self._g_target, name)
        self._g_cache.pop(name, None)

    def __dir__(self) -> list[str]:
        return dir(self._g_target)

    def __getattr__(self, name: str) -> Any:
        cache = self._g_cache
        if name in cache:
            return cache[name]
        target = self._g_target
        if self._g_kind == "store":
            special = _store_attr(target, name)
            if special is not None:
                cache[name] = special
                return special
        value = getattr(target, name)
        if self._g_kind == "backend" and name == "blobs":
            cache[name] = _Guard(value, BLOB_READS, "blobs")
            return cache[name]
        if name.startswith("_") or not inspect.ismethod(value) and not inspect.isfunction(value):
            return value
        if self._g_kind == "store" and name in STORE_PASS:
            return value
        if name in ("rpc", "call"):
            wrapped = _rpc(value)
        else:
            wrapped = (reading if name in self._g_reads else writing)(value)
        cache[name] = wrapped
        return wrapped


def _store_attr(target: Any, name: str) -> Any:
    """保存層から派生する管理用の口も包む。"""
    if name == "blobs":
        b = getattr(target, "blobs", None)
        return None if b is None or isinstance(b, dict) else _Guard(b, BLOB_READS, "blobs")
    if name == "guarded_backend":
        from stockradar.store.backend import backend_for

        return lambda: _Guard(backend_for(target), BACKEND_READS, "backend")
    if name == "_ops_memory_slots":
        mem = getattr(target, name, None)
        if mem is None and not callable(getattr(target, "rpc", None)):
            from stockradar.ops.slots import attach_memory_slots
            from stockradar.store.fake import FakeStore

            if isinstance(target, FakeStore):
                mem = attach_memory_slots(target)
        return None if mem is None else _Guard(mem, frozenset(), "slots")
    return None


def is_guarded(obj: Any) -> bool:
    return type(obj) is _Guard


def guard_store(store: Any) -> Any:
    return store if is_guarded(store) else _Guard(store, STORE_READS, "store")


def guard_legacy(src: Any) -> Any:
    return src if is_guarded(src) else _Guard(src, LEGACY_READS, "legacy")


def guard_distribute(fn: Callable[..., Any]) -> Callable[..., Any]:
    """配布 1 回を 1 件の確定として扱う。"""
    return writing(fn)


@contextmanager
def guarded(deps: Any) -> Iterator[Any]:
    """Deps の保存層と配布を一時的に包む。"""
    store, dist = deps.store, deps.distribute
    deps.store, deps.distribute = guard_store(store), guard_distribute(dist)
    try:
        yield deps
    finally:
        deps.store, deps.distribute = store, dist
