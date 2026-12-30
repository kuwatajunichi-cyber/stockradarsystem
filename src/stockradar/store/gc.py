"""単一の削除処理。計画（純関数 plan）と実行（run_gc）。

実行順: 期限切れ pending の回収 → purging へ遷移 → 実体削除 → 成功分だけ purged → 行の整理。
"""
from __future__ import annotations

import logging
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from stockradar.core import calendar, interrupt
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.core.settings import flag
from stockradar.store import lifecycle
from stockradar.store.audit import as_utc, estimate, failure
from stockradar.store.backend import LIVE, MIGRATED, SHRINK, Backend, backend_for
from stockradar.store.ledger import parse_ts

log = logging.getLogger("stockradar.store")
LEGACY_GC_TABLES = ("artifact_index", "publish_status")


@dataclass(frozen=True)
class Item:
    section: str
    id: str
    kind: str
    slot: str
    keys: tuple[str, ...]
    size: int
    status: str
    created_at: datetime
    committed_at: datetime | None = None
    ended_at: datetime | None = None
    purging_at: datetime | None = None
    refs: tuple[str, ...] = ()
    soft_refs: tuple[str, ...] = ()
    run_id: str | None = None
    group: str = ""
    legacy: bool = False
    complete: bool = True
    blocked: bool = False

    @classmethod
    def of(cls, r: Mapping[str, Any]) -> "Item":
        created = parse_ts(r.get("created_at"))
        if created is None:
            raise PipelineError("storage_error", f"inventory row without timestamp: {r.get('id')}")
        return cls(r["section"], r["id"], r["kind"], r.get("slot") or "", tuple(r.get("keys") or ()),
                   int(r.get("size") or 0), r["status"], created, parse_ts(r.get("committed_at")),
                   parse_ts(r.get("ended_at")), parse_ts(r.get("purging_at")), tuple(r.get("refs") or ()),
                   tuple(r.get("soft_refs") or ()), r.get("run_id"), r.get("group") or "",
                   bool(r.get("legacy")), r.get("complete", True) is not False, bool(r.get("blocked")))

    @property
    def born(self) -> datetime:
        return self.committed_at or self.created_at

    def ref(self) -> dict[str, str]:
        return {"section": self.section, "id": self.id, "status": self.status}


@dataclass(frozen=True)
class Context:
    pins: frozenset[str] = frozenset()
    running: frozenset[str] = frozenset()  # 実行中の run を指す識別子
    migrated: bool = False
    shrink: bool = False
    retired: Mapping[str, datetime] = field(default_factory=dict)

    @classmethod
    def of(cls, c: Mapping[str, Any], now: datetime, cfg: Mapping[str, Any]) -> "Context":
        horizon = now - timedelta(hours=int(cfg["gc"]["running_protect_hours"]))
        running: set[str] = set()
        for r in c.get("running") or []:
            started = parse_ts(r.get("started_at"))
            if started is None or started > horizon:
                wf = str(r.get("workflow") or "").removesuffix(".yml")
                running |= {str(r["id"]), str(r.get("github_run_id")),
                            f"{wf}-{r.get('github_run_id')}-{r.get('attempt', 1)}"}
        markers = c.get("markers") or {}
        retired = {k: t for k, v in (c.get("retired_sets") or {}).items() if (t := parse_ts(v)) is not None}
        return cls(frozenset(c.get("pins") or ()), frozenset(running), MIGRATED in markers, SHRINK in markers, retired)


@dataclass(frozen=True)
class Target:
    item: Item
    reason: str  # expired | superseded | orphan | legacy | shrink | retired | resume
    due: datetime
    drain: bool = False


@dataclass
class Plan:
    targets: list[Target] = field(default_factory=list)
    expire_pending: int = 0
    backlog: int = 0
    backlog_bytes: int = 0
    protected: Counter[str] = field(default_factory=Counter)
    violations: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {"planned": len(self.targets), "planned_bytes": sum(t.item.size for t in self.targets),
                "by_kind": dict(Counter(f"{t.item.kind}:{t.reason}" for t in self.targets)),
                "expired_pending": self.expire_pending, "backlog": self.backlog,
                "backlog_bytes": self.backlog_bytes, "protected": dict(self.protected),
                "violations": self.violations, "unknown": self.unknown[:10]}


# ---------------------------------------------------------------- 計画

def _slot_day(slot: str) -> date | None:
    try:
        return date.fromisoformat(slot + "-01" if len(slot) == 7 else slot)
    except ValueError:
        return None


def _midnight(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=calendar.JST).astimezone(timezone.utc)


def _sessions_since(d: date, today: date) -> int:
    try:
        return calendar.sessions_between(d, today)
    except ValueError:  # カレンダーの範囲外は暦日から概算する
        return (today - d).days * 245 // 365


def expiry(item: Item, ret: Mapping[str, Any], today: date, sessions: int | None = None) -> datetime | None:
    """保持期間が切れる時刻。無期限なら None。日付が読めなければ ValueError。"""
    kind = ret["type"]
    if kind == "current":
        return None
    if kind == "days" and ret.get("basis") == "created":
        return item.born + timedelta(days=int(ret["days"]))
    d = _slot_day(item.slot)
    if d is None:
        raise ValueError(item.slot)
    if kind == "days":
        return _midnight(d + timedelta(days=int(ret["days"])))
    if kind == "months":
        # 対象月の m+months+1 か月目の初日に失効する。
        return _midnight(lifecycle.month_cutoff(d, -(int(ret["months"]) + 1)))
    keep = int(sessions or ret["sessions"])
    age = _sessions_since(d, today)
    if age < keep:
        return datetime.max.replace(tzinfo=timezone.utc)
    return _midnight(today - timedelta(days=(age - keep) * 365 // 245))


def _legacy_rule(item: Item, cfg: Mapping[str, Any]) -> Mapping[str, Any] | None:
    if item.kind not in LEGACY_GC_TABLES or not item.keys:
        return None
    rule = None
    for k in item.keys:
        o = lifecycle.classify(k, cfg)
        if o is None or o.section != "legacy" or cfg["legacy"][o.name]["disposal"] != "gc":
            return None
        rule = cfg["legacy"][o.name]["retention"]
    return rule


def _candidates(items: list[Item], ctx: Context, now: datetime, cfg: Mapping[str, Any],
                out: Plan) -> list[Target]:
    g = cfg["gc"]
    today = calendar.today_jst(now)
    overdue = timedelta(days=int(g["overdue_days"]))
    pending_cut = now - timedelta(hours=int(g["pending_expiry_hours"]))

    groups: dict[tuple[str, str, str], list[Item]] = defaultdict(list)
    for it in items:
        if it.section != "legacy":
            groups[(it.section, it.kind, it.group)].append(it)
    keep: set[str] = set()
    for (section, kind, _), members in groups.items():
        e = lifecycle.entry(section, kind, cfg)
        if e is None:
            continue
        ret = e["retention"]
        if ret.get("keep_latest"):
            live = sorted((m for m in members if m.status == "committed"), key=lambda m: m.slot, reverse=True)
            keep |= {m.id for m in live[:int(ret["keep_latest"])]}
        if ret.get("keep_superseded"):
            old = sorted((m for m in members if m.status == "superseded"),
                         key=lambda m: (m.ended_at or m.born, m.born, m.id), reverse=True)
            keep |= {m.id for m in old[:int(ret["keep_superseded"])]}

    cands: list[Target] = []
    for it in items:
        if it.status == "purging":
            cands.append(Target(it, "resume", it.purging_at or it.created_at, True))
            continue
        if it.section == "legacy":
            ret = _legacy_rule(it, cfg)
            if ret is None:
                continue
            try:
                due = expiry(it, ret, today)
            except ValueError:
                out.unknown.append(it.id)
                continue
            if due is not None and due <= now:
                if ctx.migrated:
                    cands.append(Target(it, "legacy", due, True))
                else:
                    out.protected["legacy_gate"] += 1
            continue
        e = lifecycle.entry(it.section, it.kind, cfg)
        if e is None:
            out.unknown.append(it.id)
            continue
        if it.status == "pending":
            out.expire_pending += it.created_at <= pending_cut
            continue
        if it.id in keep:
            continue
        ret = e["retention"]
        target: Target | None = None
        if it.status in ("superseded", "orphan"):
            grace = e["grace_days"] if it.status == "superseded" else g["orphan_grace_days"]
            due = (it.ended_at or it.born) + timedelta(days=int(grace))
            if due <= now:
                target = Target(it, it.status, due, True)
        elif it.status == "committed":
            try:
                due = expiry(it, ret, today)
                if due is not None and due <= now:
                    target = Target(it, "expired", due, bool(e.get("drain")) or now - due > overdue)
                elif ctx.shrink and ret.get("shrink_sessions"):
                    short = expiry(it, ret, today, int(ret["shrink_sessions"]))
                    if short is not None and short <= now:
                        target = Target(it, "shrink", short, True)
                if target is None and ret.get("retired_days") and it.group in ctx.retired:
                    gone = ctx.retired[it.group] + timedelta(days=int(ret["retired_days"]))
                    if gone <= now:
                        target = Target(it, "retired", gone, True)
            except ValueError:
                out.unknown.append(it.id)
                continue
        if target is None:
            continue
        if it.section == "generations" and it.legacy and it.kind == "snapshot_only" and not ctx.migrated:
            out.protected["legacy_gate"] += 1
            continue
        cands.append(target)
    return cands


def plan(items: Iterable[Item], ctx: Context, now: datetime, cfg: Mapping[str, Any]) -> Plan:
    """削除計画を作る。violations があれば何も実行してはならない。"""
    g = cfg["gc"]
    inv = list(items)
    out = Plan()
    cands = {t.item.id: t for t in _candidates(inv, ctx, now, cfg, out)}

    children: dict[str, set[str]] = defaultdict(set)
    in_use: set[str] = set()
    holders: dict[str, set[str]] = defaultdict(set)
    soft_cut = now - timedelta(days=int(g["soft_ref_days"]))
    for it in inv:
        if it.status in LIVE:
            for r in it.refs:
                children[r].add(it.id)
            if it.status == "committed" and not it.complete and it.born > soft_cut:
                in_use.update(it.soft_refs)
        if it.section != "legacy":
            for k in it.keys:
                holders[k].add(it.id)

    def protection(t: Target) -> str | None:
        it = t.item
        if t.reason == "resume":
            return None
        if it.id in ctx.pins:
            return "pinned"
        if it.run_id in ctx.running or (it.kind == "run_artifact" and it.slot.split("/")[0] in ctx.running):
            return "running"
        if it.id in in_use:
            return "in_use"
        if it.section != "legacy" and any(holders[k] - {it.id} for k in it.keys):
            return "shared_key"
        return None

    for i, t in list(cands.items()):
        why = protection(t)
        if why:
            out.protected[why] += 1
            del cands[i]

    # 子が残る親は消さない。
    def drop_parents(selected: dict[str, Target], count: bool) -> None:
        changed = True
        while changed:
            changed = False
            for i in list(selected):
                if selected[i].reason != "resume" and children.get(i, set()) - selected.keys():
                    del selected[i]
                    changed = True
                    if count:
                        out.protected["referenced"] += 1

    drop_parents(cands, True)

    regular = {i: t for i, t in cands.items() if not t.drain}
    for (section, kind), n in Counter((t.item.section, t.item.kind) for t in regular.values()).items():
        limit = int((lifecycle.entry(section, kind, cfg) or {})["max_delete"])
        if n > limit:
            out.violations.append(f"{kind}: {n} > {limit}")
    if len(regular) > g["max_items"]:
        out.violations.append(f"items: {len(regular)} > {g['max_items']}")
    used = sum(t.item.size for t in regular.values())
    if used > g["max_bytes"]:
        out.violations.append(f"bytes: {used} > {g['max_bytes']}")
    backlog = [t for t in cands.values() if t.drain]
    if len(backlog) > g["backlog_ceiling"]:
        out.violations.append(f"backlog: {len(backlog)} > {g['backlog_ceiling']}")
    if out.violations:
        return out

    def depth(i: str, seen: frozenset[str] = frozenset()) -> int:
        kids = [c for c in children.get(i, ()) if c in cands and c not in seen]
        return 1 + max((depth(c, seen | {i}) for c in kids), default=-1)

    rank = {i: depth(i) for i in cands}

    def order(t: Target) -> tuple[Any, ...]:
        return (t.reason != "resume", rank[t.item.id], t.due, t.item.id)

    chosen = dict(regular)
    room = min(int(g["backlog_batch"]), int(g["max_items"]) - len(regular))
    budget = min(int(g["backlog_max_bytes"]), int(g["max_bytes"]) - used)
    taken = spent = 0
    for t in sorted(backlog, key=order):
        if taken >= room:
            break
        if children.get(t.item.id, set()) - chosen.keys() and t.reason != "resume":
            continue
        if spent + t.item.size > budget and (taken or chosen):
            continue
        chosen[t.item.id] = t
        taken += 1
        spent += t.item.size
    drop_parents(chosen, False)
    out.targets = sorted(chosen.values(), key=order)
    left = [t for i, t in cands.items() if i not in chosen]
    out.backlog = len(left)
    out.backlog_bytes = sum(t.item.size for t in left)
    return out


# ---------------------------------------------------------------- 実行

@dataclass
class Executed:
    purged: int = 0
    bytes: int = 0
    failed: dict[str, str] = field(default_factory=dict)
    skipped: Counter[str] = field(default_factory=Counter)
    keys_targeted: int = 0
    keys_deleted: int = 0


def execute(be: Backend, run_id: str, now: datetime, items: list[Item], chunk: int = 100) -> Executed:
    """purging → 実体削除 → purged。失敗した項目は purging のまま次回に持ち越す。"""
    res = Executed()
    for i in range(0, len(items), chunk):
        with interrupt.commit():  # 1 まとまりの途中では中断しない
            _execute_chunk(be, run_id, now, items[i:i + chunk], res)
    return res


def _execute_chunk(be: Backend, run_id: str, now: datetime, part: list[Item], res: Executed) -> None:
    sizes = {it.id: it.size for it in part}
    r = be.claim(run_id, now, [it.ref() for it in part])
    for s in r["skipped"]:
        res.skipped[s["reason"]] += 1
    claimed = r["claimed"]
    keys = [k for c in claimed for k in c["keys"]]
    d = be.blobs.delete(keys) if keys else None
    bad = d.failed if d else {}
    if d:
        res.keys_targeted += len(d.targeted)
        res.keys_deleted += len(d.deleted)
    done = []
    for c in claimed:
        err = next((bad[k] for k in c["keys"] if k in bad), None)
        if err is None:
            done.append({"section": c["section"], "id": c["id"]})
        else:
            res.failed[c["id"]] = err
    if done:
        be.complete(now, done)
        res.purged += len(done)
        res.bytes += sum(sizes[c["id"]] for c in done)


def run_gc(store: Any, now: datetime, *, dry_run: bool, cfg: Mapping[str, Any] | None = None) -> Outcome:
    """日次の削除処理。dry_run は必須（X16）。機能フラグ gc_mode が apply 以外なら常に dry-run。"""
    try:
        if not isinstance(dry_run, bool):
            raise PipelineError("invalid_request", "dry_run must be given explicitly")
        t = as_utc(now)
        c = cfg or lifecycle.load()
        errs = lifecycle.validate(c)
        if errs:
            raise PipelineError("preflight_failed", "; ".join(errs[:5]))
        dry = dry_run or flag("gc_mode") != "apply"
        be = backend_for(store)
        ctx = Context.of(be.context(t), t, c)
        cap = be.capacity()
        # 実測で補正していない索引合計だけでは短縮しない（旧索引は実体より大きいことがある）。
        if not ctx.shrink and cap.get("audit") and estimate(cap) >= c["capacity"]["shrink_gb"] * lifecycle.GB:
            ctx = Context(ctx.pins, ctx.running, ctx.migrated, True, ctx.retired)
        p = plan([Item.of(r) for r in be.inventory()], ctx, t, c)
        info = {"dry_run": dry, "bundle_shrink": ctx.shrink, "legacy_migrated": ctx.migrated, **p.summary()}
        if p.violations:
            return Outcome.of(["gc_limit_exceeded"], **info)
        codes = ["gc_backlog"] if p.backlog else []
        if p.unknown:
            codes.append("config_drift")
        if dry:
            return Outcome.of(codes, **info)

        run_id = str(uuid.uuid4())
        be.start(run_id, t, "gc", len(p.targets))
        if p.expire_pending:
            info["expired_pending"] = be.expire_pending(t - timedelta(hours=int(c["gc"]["pending_expiry_hours"])), t)
        res = execute(be, run_id, t, [x.item for x in p.targets], int(c["gc"]["chunk"]))
        pruned = be.prune(t, lifecycle.prune_rules(c))
        info.update(run_id=run_id, purged=res.purged, purged_bytes=res.bytes, failed=len(res.failed),
                    failures=dict(list(res.failed.items())[:10]), skipped=dict(res.skipped),
                    targeted=res.keys_targeted, deleted=res.keys_deleted,
                    pruned={k: v for k, v in pruned.items() if v})
        be.finish(run_id, t, {"purged": res.purged, "failed": len(res.failed), "skipped": sum(res.skipped.values()),
                              "bytes": res.bytes, "detail": info})
    except Exception as exc:
        return failure(exc)
    if res.failed:
        codes.append("maintenance_task_failed" if not res.purged else "gc_partial_failure")
    if any(isinstance(v, str) and v != "absent" for v in pruned.values()):
        codes.append("gc_partial_failure")
    return Outcome.of(codes, **info)
