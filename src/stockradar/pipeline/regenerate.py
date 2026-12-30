"""過去分の再生成、単日の訂正、shadow セットへの backfill。

いずれも確定済みの内容を置き換える入口。入力を先に置換し、続けて snapshot・公開物・ミラー・
バンドルを揃える。途中で止まった日は再実行で残りだけを揃える。
"""
from __future__ import annotations

from datetime import date, time
from typing import Any

import pandas as pd

from stockradar.core import calendar
from stockradar.core.codec import csv_bytes, digest, gunz, read_csv, sha256
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.pipeline import daily, inputs
from stockradar.pipeline.context import (
    BUNDLE, SNAPSHOT, Deps, aggregate, cfg, flag_date, in_bundle_window, in_publish_window, jsonable, require, stage,
)
from stockradar.store.api import StoredObject

REGEN = "regenerate"


def candidate_days(deps: Deps) -> list[date]:
    """入力台帳と派生台帳にある全日（固定の除外日や件数上限を持たない）。"""
    ms = deps.store.active_set()
    days = {date.fromisoformat(o.slot) for k in ("legacy_input", "daily_input") for o in deps.store.list(k)}
    for p in (SNAPSHOT, BUNDLE):
        days |= {g.trade_date for g in deps.store.generations(ms.id, p)}
    return sorted(days)


def pending_days(deps: Deps) -> list[date]:
    """再生成が終わっていない日。別の指標セットで作った入力も対象にする。"""
    ms = deps.store.active_set()
    inputs = {o.slot: o for o in deps.store.list("daily_input")}
    gens = {p: {g.trade_date: g for g in deps.store.generations(ms.id, p)} for p in (SNAPSHOT, BUNDLE)}
    pub = published_index(deps)
    out = []
    for d in candidate_days(deps):
        inp = inputs.get(d.isoformat())
        if inp is None or _other_catalog(inp, ms.fingerprint):
            out.append(d)
        elif daily.is_replacement(inp) and incomplete(deps, inp, gens, pub):
            out.append(d)
    return out


def _other_catalog(inp: StoredObject, fingerprint: str) -> bool:
    return inp.meta.get("catalog", fingerprint) != fingerprint


PUBLISHED = ("published_csv", "published_xlsx")


def published_index(deps: Deps) -> dict[str, dict[str, StoredObject]]:
    return {k: {o.slot: o for o in deps.store.list(k)} for k in PUBLISHED}


def incomplete(deps: Deps, inp: StoredObject, gens: dict[str, dict[date, Any]],
               published: dict[str, dict[str, StoredObject]] | None = None) -> list[str]:
    """入力に揃っていない成果物。"""
    day = date.fromisoformat(inp.slot)
    strict = daily.is_replacement(inp)
    missing = []
    for p, need in ((SNAPSHOT, True), (BUNDLE, in_bundle_window(day, deps.today))):
        g = gens[p].get(day)
        if need and (g is None or (strict and g.input_id != inp.id)):
            missing.append(p)
    if in_publish_window(day, deps.today):
        published = published if published is not None else published_index(deps)
        for k in PUBLISHED:
            o = published[k].get(inp.slot)
            if o is None or (o.meta.get("input_id") != inp.id and not _same_csv(deps, o, inp)):
                missing.append(k)
            elif not any(deps.store.mirrors(o.id).values()):
                missing.append(f"mirror:{k}")
    return missing


def _same_csv(deps: Deps, o: StoredObject, inp: StoredObject) -> bool:
    """内容が同じ置換では保存層が結び付きを更新しない。CSV は内容の一致で揃ったとみなす。"""
    return o.kind == "published_csv" and o.sha256 == sha256(gunz(deps.store.read(inp)))


def check_blackout(deps: Deps) -> None:
    now = deps.now().astimezone(calendar.JST)
    a, b = (time.fromisoformat(x) for x in cfg()["regenerate"]["blackout_jst"])
    if calendar.is_session(now.date()) and a <= now.time() < b:
        raise PipelineError("invalid_request", f"bulk regeneration is blocked between {a} and {b} JST")


def check_capacity(deps: Deps, n: int) -> None:
    if deps.headroom is None:
        return
    need = n * int(cfg()["regenerate"]["bytes_per_day"])
    free = deps.headroom()
    if free < need:
        raise PipelineError("storage_capacity_exceeded", f"need {need} bytes, headroom {free}")


def select_days(deps: Deps, start: date | None, end: date | None, limit: int | None) -> list[date]:
    cap = int(cfg()["regenerate"]["max_days"])
    limit = cap if limit is None else limit
    if not 1 <= limit <= cap:
        raise PipelineError("invalid_request", f"limit must be 1..{cap}")
    if start and end and start > end:
        raise PipelineError("invalid_request", "start is after end")
    return [d for d in pending_days(deps) if (not start or d >= start) and (not end or d <= end)][:limit]


class _Batch:
    """複数日で共有する価格ストアと事前計算。"""

    def __init__(self, deps: Deps, catalog: Any, days: list[date], codes: set[str]):
        self.deps, self.catalog = deps, catalog
        self.pobj, self.iobj = daily.current_stores(deps)
        self.pstore, self.istore = inputs.load_prices(deps, self.pobj), inputs.load_index(deps, self.iobj)
        self.src = inputs.Batch(deps, catalog, self.pstore, self.istore, days, codes)

    def compute(self, day: date, names: dict[str, str], *, enforce_quality: bool
                ) -> tuple[Any, dict[str, str], Outcome | None]:
        """1 日分を計算し、原本から欠けた行を検査する。(計算結果, 欠落と理由, 失敗)。"""
        got = self.src.load(names, day)
        if not got.series:
            lost, over = inputs.check_loss(got, names, (), {})
            return None, lost, over or Outcome.of(["input_invalid"], error="no series for this day",
                                                  lost_reasons=lost)
        res = self.deps.engine.compute_daily(got.series, got.benchmarks, self.catalog, day, names,
                                             enforce_quality=enforce_quality, precomputed=self.src.cache(day))
        if res.outcome.failed:
            return res, {}, res.outcome
        lost, over = inputs.check_loss(got, names, res.frame["code"], res.report)
        return res, lost, over


def _names(frame: pd.DataFrame) -> dict[str, str]:
    return {str(c): str(n) for c, n in zip(frame["code"], frame["name"], strict=True)}


def _rebuild(deps: Deps, batch: _Batch, day: date, original: pd.DataFrame, origin: str,
             source: StoredObject, *, expected: str | None, dry_run: bool) -> Outcome:
    ms = deps.store.active_set()
    res, reasons, failure = batch.compute(day, _names(original),
                                          enforce_quality=day >= flag_date("quality_gate_enforce_from"))
    if failure is not None:
        return failure
    frame = read_csv(csv_bytes(res.frame))
    lost = sorted(reasons)
    if dry_run:
        return Outcome.of(["replay_only"], rows=len(frame), lost=lost, lost_reasons=reasons)

    base, cache = daily.event_cache(deps)
    ev = deps.events.carry_over(frame, original, day, sources=deps.sources, cache=cache, today=deps.today)
    if ev.outcome.failed:
        return ev.outcome
    daily.save_event_cache(deps, base, ev.cache)
    events = daily.Events(read_csv(csv_bytes(ev.frame)), ev.outcome, jsonable(ev.manifest))
    used = list(frame["code"])
    meta = jsonable({
        "version": daily.INPUT_VERSION, "origin": origin, "set_id": ms.id, "catalog": batch.catalog.fingerprint,
        "price_store_id": batch.pobj.id, "index_store_id": batch.iobj.id,
        "input_fingerprint": daily.fingerprint(deps, batch.pstore, batch.istore, used, day, batch.catalog),
        "rows": len(used), "market_context": deps.engine.market_surge(frame),
        "reasons": list(res.outcome.reasons), "replaces": {"kind": source.kind, "id": source.id,
                                                           "sha256": source.sha256},
    })
    quality = jsonable({"day": day, "mode": origin, "lost_rows": lost, "lost_reasons": reasons,
                        "metrics": res.report, "market_context": meta["market_context"],
                        "replaces": meta["replaces"]})
    daily.pin_stores(deps, day, batch.pobj.id, batch.iobj.id)
    inp = daily.commit_input(deps, day, frame, meta, quality, events, batch.catalog, expected=expected,
                             idempotency_key=f"{origin}:{day}:{source.id}:{deps.run_key}")
    return _finish(deps, inp, batch, ev.outcome)


def _finish(deps: Deps, inp: StoredObject, batch: _Batch | None, ev: Outcome | None = None) -> Outcome:
    if batch is not None and inp.meta.get("price_store_id") == batch.pobj.id \
            and inp.meta.get("index_store_id") == batch.iobj.id:
        deps.history_cache = batch.src.cache(date.fromisoformat(inp.slot))
    try:
        res = daily.materialize(deps, inp, replace=True)
    finally:
        deps.history_cache = None
    if ev is not None:
        res["events"] = ev
    return aggregate(res)


def regenerate(deps: Deps, start: date | None = None, end: date | None = None, limit: int | None = None,
               *, dry_run: bool = True) -> Outcome:
    days = select_days(deps, start, end, limit)
    if not days:
        return Outcome.of(["already_complete"])
    if not dry_run:
        check_blackout(deps)
        check_capacity(deps, len(days))
    _, catalog = daily.active(deps)
    work: list[tuple[date, StoredObject, pd.DataFrame]] = []
    for d in days:
        src = deps.store.get("daily_input", d.isoformat()) or deps.store.get("legacy_input", d.isoformat())
        if src is None:
            raise PipelineError("input_invalid", f"no source input for {d}; run migration import first")
        work.append((d, src, read_csv(deps.store.read(src))))
    batch = _Batch(deps, catalog, days, {c for _, _, f in work for c in f["code"]})
    if deps.sources is None and not dry_run:
        deps.sources = deps.events.open_sources(today=deps.today)  # 遮断状態を日をまたいで共有する
    results: dict[str, Outcome | None] = {}
    for d, src, frame in work:
        key = d.isoformat()
        with stage(results, key):
            if src.kind != "daily_input":
                results[key] = _rebuild(deps, batch, d, frame, REGEN, src, expected=None, dry_run=dry_run)
            elif _other_catalog(src, catalog.fingerprint):
                results[key] = _rebuild(deps, batch, d, frame, REGEN, src, expected=src.sha256, dry_run=dry_run)
            else:
                results[key] = Outcome.of(["replay_only"]) if dry_run else _finish(deps, src, batch)
        if results[key].failed:  # type: ignore[union-attr]
            break  # 失敗した日で止め、再実行に委ねる
    out = aggregate(results)
    return Outcome.of(out.reasons, days=[d.isoformat() for d in days], **out.detail)


def correct(deps: Deps, day: date, expected: str, *, approval: dict[str, Any] | None = None,
            refresh_prices: bool = True) -> Outcome:
    """確定済みの 1 日を作り直す。expected は現行入力の sha256。"""
    if not expected:
        raise PipelineError("invalid_request", "expected digest is required")
    cur = require(deps.store, "daily_input", day.isoformat(), "invalid_request")
    if cur.sha256 != expected:
        if (cur.meta.get("replaces") or {}).get("sha256") == expected and cur.meta.get("origin") == "correct":
            return _finish(deps, cur, None)  # 中断した同じ訂正の再開
        raise PipelineError("storage_conflict", "expected digest does not match the current input")
    _, catalog = daily.active(deps)
    original = read_csv(deps.store.read(cur))
    if refresh_prices:
        # 除外されていた銘柄も戻せるよう、その日のユニバースから取り直す
        prep = daily.prepare_for_correction(deps, day, approval=approval)
        if prep.outcome.failed or prep.frame is None:
            return prep.outcome
        base, cache = daily.event_cache(deps)
        ev = deps.events.carry_over(prep.frame, original, day, sources=deps.sources, cache=cache,
                                    today=deps.today)
        if ev.outcome.failed:
            return ev.outcome
        daily.save_event_cache(deps, base, ev.cache)
        events = daily.Events(read_csv(csv_bytes(ev.frame)), ev.outcome, jsonable(ev.manifest))
        meta = {**prep.meta, "origin": "correct",
                "replaces": {"kind": cur.kind, "id": cur.id, "sha256": cur.sha256}}
        inp = daily.commit_input(deps, day, prep.frame, meta, {**prep.quality, "replaces": meta["replaces"]},
                                 events, catalog, expected=expected,
                                 idempotency_key=f"correct:{day}:{cur.id}:{deps.run_key}")
        return _finish(deps, inp, None, ev.outcome)
    batch = _Batch(deps, catalog, [day], set(original["code"]))
    return _rebuild(deps, batch, day, original, "correct", cur, expected=expected, dry_run=False)


def restore_bundle(deps: Deps, generation_id: str, expected: str) -> Outcome:
    if not generation_id or not expected:
        raise PipelineError("invalid_request", "generation id and expected digest are required")
    g = deps.store.restore_generation(generation_id, expected)
    return Outcome.of(restored=g.id, day=g.trade_date.isoformat())


# ---- backfill（shadow セット）

def backfill_days(deps: Deps, set_id: str, start: date | None, end: date | None) -> list[date]:
    if not set_id:
        raise PipelineError("invalid_request", "set id is required")
    ms = deps.store.metric_set(set_id)
    if ms.lifecycle != "shadow":
        raise PipelineError("invalid_request", f"backfill requires a shadow set, got {ms.lifecycle}")
    deps.engine.resolve_catalog(ms.fingerprint)
    if start and end and start > end:
        raise PipelineError("invalid_request", "start is after end")
    done = {g.trade_date for g in deps.store.generations(set_id, SNAPSHOT)}
    days = [date.fromisoformat(o.slot) for o in deps.store.list(
        "daily_input", start.isoformat() if start else None, end.isoformat() if end else None)]
    return [d for d in days if d not in done][:int(cfg()["backfill"]["max_days"])]


def backfill(deps: Deps, set_id: str, start: date | None = None, end: date | None = None,
             *, dry_run: bool = True) -> Outcome:
    days = backfill_days(deps, set_id, start, end)
    if not days:
        return Outcome.of(["already_complete"])
    if not dry_run:
        check_capacity(deps, len(days))
    catalog = deps.engine.resolve_catalog(deps.store.metric_set(set_id).fingerprint)
    work = []
    for d in days:
        inp = require(deps.store, "daily_input", d.isoformat(), "input_invalid")
        work.append((d, inp, _names(read_csv(deps.store.read(inp)))))
    batch = _Batch(deps, catalog, days, {c for _, _, n in work for c in n})
    results: dict[str, Outcome | None] = {}
    for d, inp, names in work:
        with stage(results, d.isoformat(), "snapshot_failed"):
            res, lost, failure = batch.compute(d, names, enforce_quality=False)
            if failure is not None:
                results[d.isoformat()] = failure
            elif dry_run:
                results[d.isoformat()] = Outcome.of(["replay_only"], rows=len(res.frame), lost=sorted(lost),
                                                    lost_reasons=lost)
            else:
                fp = daily.fingerprint(deps, batch.pstore, batch.istore, list(res.frame["code"]), d, catalog)
                parts = deps.engine.build_snapshot_parts(res.frame, catalog, set_id=set_id, run_date=d,
                                                         input_fingerprint=fp, input_id=inp.id)
                deps.store.write_generation(set_id=set_id, day=d, profile=SNAPSHOT, mode="backfill", parts=parts,
                                            input_fingerprint=fp, input_id=inp.id,
                                            idempotency_key=f"backfill:{set_id}:{d}:{digest([fp, inp.id])}")
                results[d.isoformat()] = Outcome.of(res.outcome.reasons, **res.outcome.detail,
                                                    **({"lost": sorted(lost), "lost_reasons": lost} if lost else {}))
        if results[d.isoformat()].failed:  # type: ignore[union-attr]
            break
    out = aggregate(results)
    return Outcome.of(out.reasons, days=[d.isoformat() for d in days], **out.detail)
