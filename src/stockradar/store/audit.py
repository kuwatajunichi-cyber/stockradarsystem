"""週次の双方向照合と日次の容量集計。照合は何も消さない。"""
from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from stockradar.core.outcome import Outcome, PipelineError
from stockradar.store import lifecycle
from stockradar.store.backend import SHRINK, Backend, backend_for
from stockradar.store.blobs import BlobInfo
from stockradar.store.ledger import parse_ts

log = logging.getLogger("stockradar.store")
SAMPLE = 20


def as_utc(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise PipelineError("invalid_request", "now must be a timezone-aware datetime")
    return now.astimezone(timezone.utc)


def failure(exc: BaseException) -> Outcome:
    if isinstance(exc, PipelineError):
        return Outcome.of([exc.code], error=exc.detail)
    log.exception("storage maintenance failed")
    return Outcome.of(["maintenance_task_failed"], error=f"{type(exc).__name__}: {exc}"[:300])


# ---------------------------------------------------------------- 照合

@dataclass
class AuditReport:
    total_bytes: int = 0
    unindexed_bytes: int = 0
    count: int = 0
    missing: list[str] = field(default_factory=list)
    size_mismatch: list[str] = field(default_factory=list)
    unowned: list[str] = field(default_factory=list)
    unregistered: list[str] = field(default_factory=list)
    outside: list[str] = field(default_factory=list)
    legacy_missing: int = 0
    by_prefix: dict[str, int] = field(default_factory=dict)
    legacy_actual: dict[str, int] = field(default_factory=dict)  # 旧索引の記録と食い違う実測値

    def summary(self) -> dict[str, Any]:
        groups = Counter("/".join(k.split("/")[:2]) for k in self.unowned)
        return {
            "count": self.count, "total_bytes": self.total_bytes, "unindexed_bytes": self.unindexed_bytes,
            "missing": len(self.missing), "size_mismatch": len(self.size_mismatch),
            "unowned": len(self.unowned), "unregistered": len(self.unregistered), "outside": len(self.outside),
            "legacy_missing": self.legacy_missing, "unowned_groups": dict(groups.most_common(SAMPLE)),
            "by_prefix": self.by_prefix,
            "samples": {n: getattr(self, n)[:SAMPLE]
                        for n in ("missing", "size_mismatch", "unowned", "unregistered", "outside")},
        }


def compare(index: Iterable[list[Any]], blobs: Iterable[BlobInfo], outside: Iterable[BlobInfo] = (),
            *, cfg: Mapping[str, Any] | None = None) -> AuditReport:
    """index の各行は [id, key | [keys], size, status, 'managed' | 'legacy']。"""
    owners = lifecycle.owners(cfg or lifecycle.load())
    rep = AuditReport()
    actual: dict[str, BlobInfo] = {}
    per: dict[str, int] = defaultdict(int)
    by_root: dict[str, list[lifecycle.Owner]] = defaultdict(list)
    for o in owners:
        by_root[o.prefix.split("/")[0]].append(o)
    owner_of: dict[str, lifecycle.Owner | None] = {}
    for b in blobs:
        actual[b.key] = b
        rep.total_bytes += b.size
        rep.count += 1
        found = next((o for o in by_root.get(b.key.split("/", 1)[0], ()) if b.key.startswith(o.prefix)), None)
        owner_of[b.key] = found
        per[found.name if found else "unregistered"] += b.size
    rep.by_prefix = dict(sorted(per.items()))

    owned: set[str] = set()
    for ident, keys, size, status, cls in index:
        ks = [keys] if isinstance(keys, str) else list(keys or [])
        owned.update(ks)
        if cls == "legacy" and not isinstance(keys, str):
            real = sum(actual[k].size for k in ks if k in actual)
            if real != int(size or 0):
                rep.legacy_actual[ident] = real
        if status not in ("committed", "superseded", "legacy"):
            continue  # pending / orphan / purging は実体が無くてよい
        for k in ks[:1] if cls == "legacy" else ks:
            b2 = actual.get(k)
            if b2 is None:
                if cls == "legacy":
                    rep.legacy_missing += 1
                else:
                    rep.missing.append(k)
            elif cls == "managed" and size is not None and b2.size != int(size):
                rep.size_mismatch.append(k)

    for k, b in actual.items():
        if k in owned:
            continue
        rep.unindexed_bytes += b.size
        found = owner_of[k]
        if found is None:
            rep.unregistered.append(k)
        elif found.section != "mirrors":
            rep.unowned.append(k)
    for b in outside:
        rep.outside.append(b.key)
        rep.total_bytes += b.size
        rep.unindexed_bytes += b.size
        rep.count += 1
    return rep


def scan(blobs: Any) -> tuple[list[BlobInfo], list[BlobInfo]]:
    fn = getattr(blobs, "scan_bucket", None)
    return fn() if fn else (list(blobs.list("")), [])


def run_audit(store: Any, now: datetime, *, dry_run: bool = False,
              cfg: Mapping[str, Any] | None = None) -> Outcome:
    """索引と実体を双方向に照合し、実測値を記録する。"""
    try:
        t = as_utc(now)
        be = backend_for(store)
        before = be.audit_keys()
        blobs, outside = scan(be.blobs)
        after = be.audit_keys()
        # 走査中に状態が変わった行は、所有だけ認めて存在は問わない。
        prev = {r[0]: r[3] for r in before}
        cur = {r[0]: r[3] for r in after}
        rows = [r if prev.get(r[0]) == r[3] else [*r[:3], "changing", r[4]] for r in after]
        rows += [[*r[:3], "changing", r[4]] for r in before if r[0] not in cur]
        rep = compare(rows, blobs, outside, cfg=cfg)
        summary = rep.summary()
        if not dry_run:
            be.record_audit(t, rep.total_bytes, rep.unindexed_bytes, rep.count, summary, rep.legacy_actual)
    except Exception as exc:
        return failure(exc)
    codes = []
    if rep.missing or rep.size_mismatch:
        codes.append("audit_mismatch")
    if rep.unowned or rep.unregistered or rep.outside:
        codes.append("audit_unowned")
    return Outcome.of(codes, **summary)


# ---------------------------------------------------------------- 容量

def estimate(cap: Mapping[str, Any]) -> int:
    """索引の合計に、直近の実測で分かった索引外の量を足す。"""
    audit = cap.get("audit") or {}
    return int(cap["indexed_bytes"]) + int(audit.get("unindexed_bytes") or 0)


def measure(be: Backend, now: datetime, cfg: Mapping[str, Any], *, record: bool = True) -> tuple[int, dict[str, Any]]:
    """使用量。新しい実測が無ければその場で照合して測る。"""
    cap = be.capacity()
    audit = cap.get("audit")
    at = parse_ts(audit["measured_at"]) if audit else None
    if at is None or now - at > timedelta(days=int(cfg["capacity"]["audit_max_age_days"])):
        index = be.audit_keys()
        blobs, outside = scan(be.blobs)
        rep = compare(index, blobs, outside, cfg=cfg)
        if not record:
            return rep.total_bytes, cap
        be.record_audit(now, rep.total_bytes, rep.unindexed_bytes, rep.count,
                        {**rep.summary(), "trigger": "capacity"}, rep.legacy_actual)
        cap = be.capacity()
    return estimate(cap), cap


def judge_capacity(used: int, cfg: Mapping[str, Any]) -> tuple[str, list[str]]:
    c = cfg["capacity"]
    if used >= c["shrink_gb"] * lifecycle.GB:
        return "critical", ["storage_capacity_warning"]
    if used >= c["warn_gb"] * lifecycle.GB:
        return "warning", ["storage_capacity_warning"]
    return "ok", []


def check_capacity(store: Any, now: datetime, *, dry_run: bool = False,
                   cfg: Mapping[str, Any] | None = None) -> Outcome:
    """8GB で警告。9GB でバンドル保持の短縮を指示し、8GB を下回ったら解除する。"""
    c = cfg or lifecycle.load()
    try:
        t = as_utc(now)
        be = backend_for(store)
        used, cap = measure(be, t, c, record=not dry_run)
        level, codes = judge_capacity(used, c)
        shrinking = SHRINK in (cap.get("markers") or {})
        keep = int(c["derived"]["web_asof"]["retention"]["shrink_sessions"])
        if level == "critical" and not shrinking:
            shrinking = True
            if not dry_run:
                be.set_marker(SHRINK, {"sessions": keep, "used_bytes": used, "since": t.isoformat()})
        elif level == "ok" and shrinking:
            shrinking = False
            if not dry_run:
                be.set_marker(SHRINK, None)
    except Exception as exc:
        return failure(exc)
    return Outcome.of(codes, level=level, used_bytes=used, used_gb=round(used / lifecycle.GB, 3),
                      indexed_bytes=int(cap["indexed_bytes"]), database_bytes=int(cap.get("database_bytes") or 0),
                      bundle_shrink=shrinking, warn_gb=c["capacity"]["warn_gb"], shrink_gb=c["capacity"]["shrink_gb"])


def capacity_headroom(store: Any, *, now: datetime | None = None, cfg: Mapping[str, Any] | None = None) -> int:
    """上限（通常 8GB）までの残りバイト数。超えていれば 0。測れなければ例外。"""
    c = cfg or lifecycle.load()
    used, cap = measure(backend_for(store), as_utc(now or datetime.now(timezone.utc)), c)
    lim = c["capacity"]["headroom_limit_before_cleanup_gb" if cap.get("old_caches_pending") else "headroom_limit_gb"]
    return max(0, int(lim * lifecycle.GB) - used)
