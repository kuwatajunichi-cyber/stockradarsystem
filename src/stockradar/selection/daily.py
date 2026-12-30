"""日次の上場廃止除外と、日次処理が使う銘柄一覧の解決。"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import pandas as pd

from stockradar.core import calendar as cal
from stockradar.core.codec import csv_bytes, gz, sha256
from stockradar.core.outcome import REASONS, Outcome, PipelineError
from stockradar.selection.bundle import (
    jpx_as_of, list_monthly, load_bundle, load_core, member_frame, parse_members, require_id,
)
from stockradar.selection.common import (
    add_months, check_calendar, error_outcome, exceeds, month_of_slot, parse_day, slot_of,
)
from stockradar.selection.config import FreshnessConfig, Override, UniverseConfig, load_universe_config, parse_override
from stockradar.selection.delisted_source import DelistedSource, commit_delisted, resolve_delisted
from stockradar.store.api import Store, StoredObject

KIND = "universe_daily"
_FRESHNESS = {"monthly_stale", "monthly_override", "monthly_expired"}
_PATCH_REASONS = {"delisted_source_stale", "delisted_unavailable"}


@dataclass
class UniverseResult:
    frame: pd.DataFrame
    outcome: Outcome
    meta: dict[str, Any] = field(default_factory=dict)


def judge_freshness(monthly_slot: str, run_date: date, cfg: FreshnessConfig,
                    override: Override | None = None) -> tuple[str, str | None, int]:
    """(freshness, 理由コード, 欠落してからの営業日数)。"""
    have = month_of_slot(monthly_slot)
    if have >= run_date.replace(day=1):
        return "fresh", None, 0
    # 2 か月以上欠けた場合に月初で猶予が戻らないよう、最初に欠けた月から数える
    n = cal.sessions_between(add_months(have, 1) - timedelta(days=1), run_date)
    if n <= cfg.grace_sessions:
        return "stale", "monthly_stale", n
    ov = override or cfg.override
    if ov is not None and ov.start <= run_date <= ov.end:
        return "override", "monthly_override", n
    return "expired", "monthly_expired", n


@dataclass
class _Base:
    obj: StoredObject
    core: pd.DataFrame
    as_of: date
    reasons: list[str]
    meta: dict[str, Any]


def _base(store: Store, run_date: date, cfg: UniverseConfig, override: Any) -> _Base:
    ov = parse_override(override) or cfg.freshness.override
    objs = list_monthly(store, slot_of(run_date))
    if not objs:
        raise PipelineError("monthly_missing", f"no committed monthly on or before {slot_of(run_date)}")
    obj = objs[-1]
    require_id(obj)
    state, reason, n = judge_freshness(obj.slot, run_date, cfg.freshness, ov)
    meta: dict[str, Any] = {"monthly_slot": obj.slot, "monthly_id": obj.id, "freshness": state,
                            "stale_sessions": n}
    if state == "override" and ov is not None:
        meta["override"] = {"start": ov.start.isoformat(), "end": ov.end.isoformat(), "reason": ov.reason}
    if state == "expired":
        raise PipelineError("monthly_expired", f"latest monthly is {obj.slot} ({n} sessions overdue)", meta)
    bundle = load_bundle(store, obj)
    core = load_core(bundle)
    as_of, inferred = jpx_as_of(obj, bundle.manifest, cfg.listing.publish_session)
    meta.update(jpx_as_of=as_of.isoformat(), jpx_as_of_inferred=inferred)
    return _Base(obj, core, as_of, [reason] if reason else [], meta)


def _patch_reasons(obj: StoredObject) -> list[str]:
    reasons = (obj.meta or {}).get("reasons")
    if not isinstance(reasons, list) or any(r not in REASONS for r in reasons):
        raise PipelineError("input_invalid", f"universe_daily {obj.slot} has invalid reasons")
    return [r for r in reasons if r not in _FRESHNESS and r != "ok"]


def _stamp(data: bytes, rev: int) -> bytes:
    return data[:4] + rev.to_bytes(4, "little") + data[8:] if rev else data


def _removals(base: _Base, src: DelistedSource, day: date, cfg: UniverseConfig) -> tuple[pd.DataFrame, list[str]]:
    """(廃止銘柄を除いた一覧, 除いた銘柄)。"""
    mask = base.core["code"].isin(list(src.between(base.as_of, day)))
    removed = sorted(base.core.loc[mask, "code"])
    if exceeds(len(removed), len(base.core), cfg.delisted.max_removal_ratio) or len(removed) == len(base.core):
        raise PipelineError("delisted_excess_removal", f"{len(removed)} of {len(base.core)} codes would be removed",
                            {**base.meta, "removed": removed})
    return base.core.loc[~mask], removed


def _run_patch(store: Store, run_date: Any, fetcher: Any, config: Any, override: Any, force: bool) -> Outcome:
    day = parse_day(run_date, "run_date")
    check_calendar(day)
    cfg = load_universe_config(config)
    if not cal.is_session(day):
        return Outcome.of(["market_closed"], run_date=day.isoformat())
    base = _base(store, day, cfg, override)
    slot = day.isoformat()

    existing = store.get(KIND, slot)
    if (existing is not None and not force and existing.meta.get("monthly_id") == base.obj.id
            and not _PATCH_REASONS & set(_patch_reasons(existing))):
        return Outcome.of(["already_complete", *base.reasons], patch_id=existing.id, **base.meta,
                          removed=existing.meta.get("removed", []))

    src = resolve_delisted(store, base.as_of, day, cfg, fetcher=fetcher)
    kept, removed = _removals(base, src, day, cfg)
    commit_delisted(store, src)

    outcome = Outcome.of([*base.reasons, *src.reasons])
    meta = {**base.meta, "reasons": list(outcome.reasons), "removed": removed, "count": len(base.core) - len(removed),
            "delisted": src.info}
    data = gz(csv_bytes(kept))
    if existing is not None:
        # 保存層は同じ内容の書き込みでは meta を更新しない。
        # CSV を変えずに置換できるよう、gzip ヘッダーの MTIME 欄に版番号を入れる。
        rev = int(existing.meta.get("revision") or 0)
        if existing.sha256 == sha256(_stamp(data, rev)) and any(
                existing.meta.get(k) != meta[k] for k in ("monthly_id", "reasons", "removed")):
            rev += 1
        if rev:
            meta["revision"] = rev
            data = _stamp(data, rev)
    obj = store.put(KIND, slot, data, meta=meta, expected=existing.sha256 if existing else None)
    return Outcome.of(outcome.reasons, patch_id=obj.id, **{k: v for k, v in meta.items() if k != "reasons"})


def run_patch(store: Store, run_date: date, *, fetcher: Any = None, force: bool = False,
              override: Override | Mapping[str, Any] | None = None,
              config: UniverseConfig | Mapping[str, Any] | None = None) -> Outcome:
    """月次 Core から上場廃止銘柄を除いて universe_daily に保存する。"""
    try:
        return _run_patch(store, run_date, fetcher, config, override, force)
    except PipelineError as e:
        return error_outcome(e)


def _find_patch(store: Store, base: _Base, day: date) -> StoredObject | None:
    today = store.get(KIND, day.isoformat())
    if today is not None and (today.meta or {}).get("monthly_id") == base.obj.id:
        return today
    start = month_of_slot(base.obj.slot).isoformat()
    for o in reversed(store.list(KIND, start=start, end=day.isoformat())):
        if (o.meta or {}).get("monthly_id") == base.obj.id:
            return o
    return None


def _resolve(store: Store, run_date: Any, config: Any, override: Any) -> UniverseResult:
    day = parse_day(run_date, "run_date")
    check_calendar(day)
    cfg = load_universe_config(config)
    base = _base(store, day, cfg, override)
    reasons = list(base.reasons)
    patch = _find_patch(store, base, day)
    meta = {**base.meta, "run_date": day.isoformat(), "patch_date": None, "patch_id": None,
            "patch_reasons": [], "removed": []}
    frame = base.core
    if patch is None or patch.slot != day.isoformat():
        reasons.append("patch_stale")
    if patch is not None:
        frame = parse_members(store.read(patch), f"{KIND} {patch.slot}")
        if frame.empty:
            raise PipelineError("monthly_missing", f"{KIND} {patch.slot} is empty")
        if not set(frame["code"]) <= set(base.core["code"]):
            raise PipelineError("input_invalid", f"{KIND} {patch.slot} has codes outside its monthly")
        reasons += _patch_reasons(patch)
        meta.update(patch_date=patch.slot, patch_id=patch.id, patch_reasons=list(patch.meta["reasons"]),
                    removed=list(patch.meta.get("removed") or []), delisted=patch.meta.get("delisted"))
    meta["count"] = len(frame)
    return UniverseResult(frame.reset_index(drop=True), Outcome.of(reasons, **meta), meta)


def resolve_universe(store: Store, run_date: date, *,
                     override: Override | Mapping[str, Any] | None = None,
                     config: UniverseConfig | Mapping[str, Any] | None = None) -> UniverseResult:
    """run_date に使う銘柄一覧。失敗時は空の表と failed を返す。書き込まない。"""
    try:
        return _resolve(store, run_date, config, override)
    except PipelineError as e:
        return UniverseResult(member_frame({}), error_outcome(e), dict(e.data))


def preview_patch(store: Store, run_date: date, *,
                  config: UniverseConfig | Mapping[str, Any] | None = None) -> UniverseResult:
    """保存済みの上場廃止一覧で run_date のパッチを作った場合の銘柄一覧。通信も書き込みもしない。"""
    try:
        day = parse_day(run_date, "run_date")
        check_calendar(day)
        cfg = load_universe_config(config)
        base = _base(store, day, cfg, None)
        kept, removed = _removals(base, resolve_delisted(store, base.as_of, day, cfg, offline=True), day, cfg)
        meta = {**base.meta, "run_date": day.isoformat(), "removed": removed, "count": len(kept)}
        return UniverseResult(kept.reset_index(drop=True), Outcome.of(base.reasons, **meta), meta)
    except PipelineError as e:
        return UniverseResult(member_frame({}), error_outcome(e), dict(e.data))
