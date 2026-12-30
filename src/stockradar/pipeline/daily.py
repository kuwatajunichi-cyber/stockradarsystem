"""日次の唯一の処理経路。

prepare（ユニバース・価格・指標）→ events → finalize（入力確定 → 各成果物）。
本番・手元・テストのいずれも run_daily が 3 段を続けて呼ぶ。本番ではイベント段だけを子プロセスで動かす。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace as _replace
from datetime import date, timedelta
from typing import Any

import pandas as pd

from stockradar.core import calendar, interrupt
from stockradar.core.codec import csv_bytes, digest, gunz, gz, read_csv, sha256
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.core.settings import flag
from stockradar.ops.dist import default_filename
from stockradar.pipeline import limits
from stockradar.pipeline.context import (
    BUNDLE, SNAPSHOT, Deps, aggregate, cfg, error_outcome, flag_date, in_bundle_window, in_publish_window, jsonable,
    pack_json, put_current, require, save_run_artifact, stage,
)
from stockradar.pipeline.events_exec import EventsFailed, InProcess
from stockradar.pipeline.inputs import load_day, load_for_input, load_index, load_prices
from stockradar.pipeline.render import stamp_xlsx
from stockradar.store.api import ConflictError, MetricSet, StoredObject

log = logging.getLogger("stockradar.pipeline")

INPUT_VERSION = 1
ARTIFACT_STAGES = ("quality", "snapshot", "publish", "mirrors", "bundle")


@dataclass
class Prepared:
    day: date
    mode: str
    outcome: Outcome
    frame: pd.DataFrame | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    quality: dict[str, Any] = field(default_factory=dict)
    resume: bool = False  # 入力が確定済み

    @property
    def needs_events(self) -> bool:
        return self.frame is not None and not self.outcome.failed


@dataclass
class Events:
    frame: pd.DataFrame
    outcome: Outcome
    manifest: dict[str, Any]


# ---- 共通

def active(deps: Deps) -> tuple[MetricSet, Any]:
    ms = deps.store.active_set()
    return ms, deps.engine.resolve_catalog(ms.fingerprint)


def current_stores(deps: Deps) -> tuple[StoredObject, StoredObject]:
    return (require(deps.store, "price_store", "current", "preflight_failed"),
            require(deps.store, "index_store", "current", "preflight_failed"))


def fingerprint(deps: Deps, pstore: Any, istore: Any, codes: list[str], day: date, catalog: Any) -> str:
    return digest({"prices": pstore.fingerprint(codes, day),
                   "index": istore.fingerprint(sorted(catalog.benchmarks), day),
                   "catalog": catalog.fingerprint, "day": day.isoformat()})


def validate_input(frame: pd.DataFrame, day: date, catalog: Any, event_columns: list[str]) -> None:
    need = ["date", "code", "name", *catalog.metric_keys, *event_columns]
    missing = [c for c in need if c not in frame.columns]
    if missing:
        raise PipelineError("input_invalid", f"missing columns: {missing[:10]}")
    if frame.empty:
        raise PipelineError("input_invalid", "empty input")
    if set(frame["date"].astype(str)) != {day.isoformat()}:
        raise PipelineError("input_invalid", f"input rows are not all dated {day}")
    codes = frame["code"].astype(str)
    if codes.duplicated().any() or (codes.str.strip() == "").any():
        raise PipelineError("input_invalid", "duplicate or empty codes")
    if (frame["name"].fillna("").astype(str).str.strip() == "").any():
        raise PipelineError("input_invalid", "empty names")


def _existing_outputs(deps: Deps, ms: MetricSet, day: date) -> list[str]:
    s = day.isoformat()
    found = [k for k in ("legacy_input", "published_csv", "published_xlsx") if deps.store.get(k, s)]
    found += [p for p in (SNAPSHOT, BUNDLE) if deps.store.generation(ms.id, day, p)]
    return found


def _holder(day: date) -> str:
    return f"daily:{day.isoformat()}"


def pin_stores(deps: Deps, day: date, *ids: str) -> None:
    until = deps.now() + timedelta(days=int(cfg()["pin_days"]))
    for i in ids:
        deps.store.pin(i, _holder(day), until)


# ---- prepare

def prepare_for_correction(deps: Deps, day: date, *, approval: dict[str, Any] | None = None) -> Prepared:
    return prepare(deps, day, "recover", approval=approval, _correction=True)


def prepare(deps: Deps, day: date, mode: str, *, approval: dict[str, Any] | None = None,
            _correction: bool = False) -> Prepared:
    if not calendar.is_session(day):
        return Prepared(day, mode, Outcome.of(["market_closed"]))
    ms, catalog = active(deps)
    if mode != "replay" and not _correction:
        if deps.store.get("daily_input", day.isoformat()):
            return Prepared(day, mode, Outcome.of(), resume=True)
        existing = _existing_outputs(deps, ms, day)
        if existing:
            raise PipelineError("invalid_request", f"{day} has outputs without an input: {existing}")

    uni = deps.selection.resolve_universe(deps.store, day)
    if uni.outcome.failed:
        return Prepared(day, mode, uni.outcome)
    names = {str(c): str(n) for c, n in zip(uni.frame["code"], uni.frame["name"], strict=True)}
    if not names:
        raise PipelineError("monthly_missing", "empty universe")
    codes = sorted(names)

    pobj, iobj = current_stores(deps)
    now = deps.now()
    attempt = mode if _correction else (deps.price_attempt or mode)
    ires = deps.prices.update_index(load_index(deps, iobj), day, deps.provider, now=now, attempt=attempt)
    if ires.outcome.failed:
        save_run_artifact(deps, "index-report", pack_json(ires.report), ".json.gz")
        return Prepared(day, mode, ires.outcome)
    pres = deps.prices.update_prices(load_prices(deps, pobj), codes, day, deps.provider, now=now,
                                     attempt=attempt, approval=approval)
    if pres.outcome.failed:
        save_run_artifact(deps, "price-report", pack_json({"excluded": pres.excluded, "report": pres.report}),
                          ".json.gz")
        return Prepared(day, mode, pres.outcome)

    if mode == "replay":
        # 共有領域には書かない。後段は runs/ に置いた世代を ID で読む。
        pobj = _replay_store(deps, "price-store", pobj, pres.store)
        iobj = _replay_store(deps, "index-store", iobj, ires.store)
    else:
        iobj = _commit_store(deps, "index_store", iobj, ires.store, day)
        pobj = _commit_store(deps, "price_store", pobj, pres.store, day)
        pin_stores(deps, day, pobj.id, iobj.id)

    inputs = load_day(pres.store, ires.store, [c for c in codes if c not in pres.excluded], day)
    res = deps.engine.compute_daily(inputs.series, inputs.benchmarks, catalog, day, names,
                                    enforce_quality=day >= flag_date("quality_gate_enforce_from"))
    if res.outcome.failed:
        save_run_artifact(deps, "metrics-report", pack_json(res.report), ".json.gz")
        return Prepared(day, mode, res.outcome)

    price_out = pres.outcome
    if "long_hold_weekly" in (price_out.detail.get("notices") or []):
        price_out = price_out.merge(Outcome.of(["price_long_hold_weekly"]))  # 週次の確認依頼を通知に載せる
    stages = {"universe": uni.outcome, "index": ires.outcome, "prices": price_out, "metrics": res.outcome}
    outcome = aggregate(stages)
    used = [str(c) for c in res.frame["code"]]
    meta = jsonable({
        "version": INPUT_VERSION, "origin": mode, "set_id": ms.id, "catalog": catalog.fingerprint,
        "price_store_id": pobj.id, "index_store_id": iobj.id,
        "input_fingerprint": fingerprint(deps, pres.store, ires.store, used, day, catalog),
        "rows": len(used), "market_context": deps.engine.market_surge(res.frame),
        "reasons": list(outcome.reasons),
    })
    quality = jsonable({"day": day, "mode": mode, "universe": uni.meta, "excluded": pres.excluded,
                        **({"unavailable": inputs.unavailable} if inputs.unavailable else {}),
                        "index": ires.report, "prices": pres.report, "metrics": res.report,
                        "market_context": meta["market_context"], "outcome": outcome})
    # 後段は常に CSV を読み直した形で扱う（イベント段の実行形態で結果を変えない）
    return Prepared(day, mode, outcome, read_csv(csv_bytes(res.frame)), meta, quality)


def _commit_store(deps: Deps, kind: str, base: StoredObject, new: Any, day: date) -> StoredObject:
    data = new.to_bytes()
    obj = put_current(deps.store, kind, data, {"last_date": new.last_date(), "run_date": day}, base)
    deps.cache[f"obj:{obj.sha256}"] = new
    return obj


def _replay_store(deps: Deps, name: str, base: StoredObject, new: Any) -> StoredObject:
    data = new.to_bytes()
    obj = base if sha256(data) == base.sha256 else save_run_artifact(deps, name, data, ".zip")
    deps.cache[f"obj:{obj.sha256}"] = new
    return obj


# ---- events

def event_cache(deps: Deps) -> tuple[StoredObject | None, bytes | None]:
    obj = deps.store.get("event_cache", "current")
    return obj, (deps.store.read(obj) if obj else None)


def save_event_cache(deps: Deps, base: StoredObject | None, data: bytes | None) -> None:
    if data is None or (base is not None and sha256(data) == base.sha256):
        return
    try:
        put_current(deps.store, "event_cache", data, {}, base)
    except ConflictError:
        log.warning("event cache was updated concurrently; keeping the newer one")


def run_events(deps: Deps, prep: Prepared) -> Events:
    """実行器の異常終了と時間切れは EventsFailed。読み書きはすべてこのプロセスで行う。"""
    assert prep.frame is not None
    base, cache = event_cache(deps)
    executor = deps.events_executor or InProcess()
    res = executor.run(deps, prep.frame, prep.day, cache, limits.seconds("daily", "events"))
    interrupt.checkpoint()
    frame, manifest = read_csv(csv_bytes(res.frame)), jsonable(res.manifest)
    if prep.mode != "replay":
        save_event_cache(deps, base, res.cache)
    for name, data in (getattr(res, "artifacts", None) or {}).items():
        save_run_artifact(deps, f"events/{name}", gz(data), ".gz")
    return Events(frame, res.outcome, manifest)


def fallback_events(deps: Deps, prep: Prepared, cause: str = "") -> Events:
    res = deps.events.fallback(prep.frame, prep.day, reason="events_job_failed")
    extra = {"events_failure": cause} if cause else {}
    return Events(read_csv(csv_bytes(res.frame)), res.outcome.merge(Outcome.of(["events_job_failed"], **extra)),
                  jsonable({**res.manifest, **extra}))


# ---- 入力の確定

def commit_input(deps: Deps, day: date, frame: pd.DataFrame, meta: dict[str, Any], quality: dict[str, Any],
                 events: Events, catalog: Any, *, expected: str | None = None,
                 idempotency_key: str | None = None) -> StoredObject:
    validate_input(events.frame, day, catalog, list(deps.events.EVENT_COLUMNS))
    if sorted(events.frame["code"]) != sorted(frame["code"]):
        raise PipelineError("events_contract_violation", "event stage changed the set of codes")
    reasons = Outcome.of([*meta.get("reasons", []), *events.outcome.reasons]).reasons
    full = jsonable({**meta, "reasons": list(reasons), "event_coverage": deps.events.coverage(events.manifest)})
    data = gz(csv_bytes(events.frame))
    cur = deps.store.get("daily_input", day.isoformat())
    if cur is not None and (expected is None or cur.sha256 != expected):
        raise ConflictError(f"daily_input/{day} changed or already exists")
    # 品質記録を先に置き、入力の内容ハッシュで結び付ける。入力の確定に失敗した記録は次回置き換える。
    h = sha256(data)
    if cur is not None and cur.sha256 == h:
        return cur  # 内容が同じ訂正は何も変えない
    q = deps.store.get("quality", day.isoformat())
    body = pack_json({**quality, "events": events.manifest, "events_outcome": events.outcome,
                      "input_sha256": h, "input_fingerprint": full["input_fingerprint"]})
    deps.store.put("quality", day.isoformat(), body, meta={"input_sha256": h}, expected=q.sha256 if q else None)
    return deps.store.put("daily_input", day.isoformat(), data, meta=full,
                          expected=expected, idempotency_key=idempotency_key)


# ---- 成果物

def _write_gen(deps: Deps, ms: MetricSet, day: date, profile: str, parts: list[Any], inp: StoredObject,
               replace: bool) -> None:
    cur = deps.store.generation(ms.id, day, profile)
    if cur is not None and (cur.input_id == inp.id or not replace):
        return
    # 指標が同じ訂正（イベントだけが変わる場合など）でも、世代を新しい入力に結び付ける。
    parts = [_replace(p, logical_digest=digest([p.logical_digest, inp.id]))
             if p.object_kind == "snapshot_manifest" else p for p in parts]
    deps.store.write_generation(
        set_id=ms.id, day=day, profile=profile, mode="reconcile" if cur else "normal", parts=parts,
        input_fingerprint=inp.meta["input_fingerprint"], input_id=inp.id,
        idempotency_key=f"{profile}:{ms.id}:{day}:{inp.id}:{cur.id if cur else 'new'}:{deps.run_key}",
        expected_digest=cur.digest if cur else None)


def _publish(deps: Deps, kind: str, day: date, inp: StoredObject, build: Any, replace: bool) -> StoredObject:
    cur = deps.store.get(kind, day.isoformat())
    if cur is not None:
        if cur.meta.get("input_id") == inp.id:
            return cur
        if kind == "published_csv" and sha256(build()) == cur.sha256:
            return cur
        if not replace:
            raise ConflictError(f"{kind}/{day} belongs to another input")
    data = build()
    if cur is not None and sha256(data) == cur.sha256 and kind == "published_xlsx":
        data = stamp_xlsx(data, inp.id)  # 同じ内容では保存層が結び付きを更新しないため
    return deps.store.put(kind, day.isoformat(), data, meta={"input_id": inp.id},
                          expected=cur.sha256 if cur else None)


def _extras(meta: dict[str, Any]) -> dict[str, Any]:
    return {k: meta[k] for k in ("event_coverage", "market_context") if meta.get(k) is not None}


def materialize(deps: Deps, inp: StoredObject, *, replace: bool = False) -> dict[str, Outcome | None]:
    """確定済みの入力から、欠けている成果物だけを作る。replace は訂正入口だけが使う。"""
    day = date.fromisoformat(inp.slot)
    ms, catalog = active(deps)
    if inp.meta.get("catalog") != catalog.fingerprint:
        raise PipelineError("catalog_mismatch", f"input {day} was built with another catalog")
    raw = gunz(deps.store.read(inp))
    frame = read_csv(raw)
    res: dict[str, Outcome | None] = {}
    today = deps.today

    with stage(res, "quality", "storage_error"):
        cur = deps.store.get("quality", inp.slot)
        if cur is None:
            body = {"input_sha256": inp.sha256, "input_fingerprint": inp.meta["input_fingerprint"],
                    "reasons": inp.meta.get("reasons", []), "reconstructed": True}
            deps.store.put("quality", inp.slot, pack_json(body), meta={"input_sha256": inp.sha256})
            res["quality"] = Outcome.of(["audit_mismatch"], quality="reconstructed")
        else:
            res["quality"] = Outcome.of()

    with stage(res, "snapshot", "snapshot_failed"):
        cur_g = deps.store.generation(ms.id, day, SNAPSHOT)
        if cur_g is None or (replace and cur_g.input_id != inp.id):
            parts = deps.engine.build_snapshot_parts(frame, catalog, set_id=ms.id, run_date=day,
                                                     input_fingerprint=inp.meta["input_fingerprint"],
                                                     input_id=inp.id)
            _write_gen(deps, ms, day, SNAPSHOT, parts, inp, replace)
        res["snapshot"] = Outcome.of()

    if in_publish_window(day, today):
        published: list[tuple[StoredObject, str, bytes]] = []
        with stage(res, "publish", "publish_failed"):
            c = _publish(deps, "published_csv", day, inp, lambda: raw, replace)
            x = _publish(deps, "published_xlsx", day, inp, lambda: deps.render(raw, day), replace)
            published = [(c, default_filename(c.kind, day), raw),
                         (x, default_filename(x.kind, day), deps.store.read(x))]
            res["publish"] = Outcome.of()
        if published:
            with stage(res, "mirrors", "mirrors_all_failed"):
                sent = {obj.kind: deps.distribute(deps.store, obj, {name: data}, day)
                        for obj, name, data in published}
                res["mirrors"] = Outcome.of([r for o in sent.values() for r in o.reasons],
                                            **{k: o.detail for k, o in sent.items()})
        else:
            res["mirrors"] = Outcome.of(["check_skipped"])
    else:
        res["publish"] = res["mirrors"] = Outcome.of(["check_skipped"], outside_window=True)

    with stage(res, "bundle", "bundle_failed"):
        cur_g = deps.store.generation(ms.id, day, BUNDLE)
        out = Outcome.of()
        if not in_bundle_window(day, today):
            out = Outcome.of(["check_skipped"], outside_window=True)
        elif cur_g is None or (replace and cur_g.input_id != inp.id):
            src = load_for_input(deps, inp, frame["code"])
            parts, out = deps.engine.build_bundle_parts(
                frame, src.series, src.benchmarks, catalog, set_id=ms.id, run_date=day, input_id=inp.id,
                input_sha256=inp.sha256, columnar=bool(flag("bundle_columnar_encoding")),
                extra=_extras(inp.meta), precomputed=deps.history_cache)
            if not out.failed:
                _write_gen(deps, ms, day, BUNDLE, parts, inp, replace)
        res["bundle"] = out

    if not any(o is None or o.failed for o in res.values()):
        deps.store.unpin(_holder(day))
    return res


def is_replacement(inp: StoredObject) -> bool:
    return bool(inp.meta.get("replaces"))


# ---- finalize

def finalize(deps: Deps, prep: Prepared, events: Events | None) -> Outcome:
    if prep.outcome.failed or "market_closed" in prep.outcome.reasons:
        return prep.outcome
    results: dict[str, Outcome | None] = {"prepare": prep.outcome}
    if prep.resume:
        inp = require(deps.store, "daily_input", prep.day.isoformat(), "input_invalid")
        # 前回までに確定した入力の縮退は引き継ぐ
        results["prepare"] = Outcome.of(inp.meta.get("reasons", []), resumed=True)
        results["events"] = Outcome.of(["already_complete"])
    else:
        assert prep.frame is not None
        events = events or fallback_events(deps, prep)
        results["events"] = events.outcome
        if events.outcome.failed:
            return aggregate(results, ("prepare", "events"))
        ms, catalog = active(deps)
        if prep.mode == "replay":
            return _finalize_replay(deps, prep, events, ms, catalog, results)
        inp = commit_input(deps, prep.day, prep.frame, prep.meta, prep.quality, events, catalog,
                           idempotency_key=f"input:{prep.day}:{deps.run_key}")
    results.update(materialize(deps, inp, replace=is_replacement(inp)))
    return aggregate(results, ("prepare", "events", *ARTIFACT_STAGES))


def _finalize_replay(deps: Deps, prep: Prepared, events: Events, ms: MetricSet, catalog: Any,
                     results: dict[str, Outcome | None]) -> Outcome:
    validate_input(events.frame, prep.day, catalog, list(deps.events.EVENT_COLUMNS))
    raw = csv_bytes(events.frame)
    save_run_artifact(deps, "input", gz(raw), ".csv.gz")
    save_run_artifact(deps, "quality", pack_json({**prep.quality, "events": events.manifest}), ".json.gz")
    with stage(results, "snapshot", "snapshot_failed"):
        parts = deps.engine.build_snapshot_parts(events.frame, catalog, set_id=ms.id, run_date=prep.day,
                                                 input_fingerprint=prep.meta["input_fingerprint"], input_id=None)
        for p in parts:
            save_run_artifact(deps, p.object_kind, p.data)
        results["snapshot"] = Outcome.of()
    with stage(results, "publish", "publish_failed"):
        save_run_artifact(deps, "xlsx", deps.render(raw, prep.day), ".xlsx")
        results["publish"] = Outcome.of()
    with stage(results, "bundle", "bundle_failed"):
        fake = StoredObject("replay", "daily_input", prep.day.isoformat(), "", sha256(raw), len(raw),
                            "pending", prep.meta)
        src = load_for_input(deps, fake, events.frame["code"])
        meta = {**prep.meta, "event_coverage": deps.events.coverage(events.manifest)}
        parts, out = deps.engine.build_bundle_parts(
            events.frame, src.series, src.benchmarks, catalog, set_id=ms.id, run_date=prep.day, input_id=None,
            input_sha256=None, columnar=bool(flag("bundle_columnar_encoding")), extra=_extras(meta))
        for p in parts:
            save_run_artifact(deps, f"{p.object_kind}-{p.benchmark or 'all'}", p.data)
        results["bundle"] = out
    out = aggregate(results, ("prepare", "events", "snapshot", "publish", "bundle"))
    return out.merge(Outcome.of(["replay_only"]))


def run_daily(deps: Deps, day: date, mode: str, *, approval: dict[str, Any] | None = None) -> Outcome:
    """3 段を続けて実行する。中断（interrupt.Interrupted）は結果に変えずに外へ出す。"""
    try:
        limits.enter("prepare")
        prep = prepare(deps, day, mode, approval=approval)
        events = None
        if prep.needs_events:
            limits.enter("events")
            try:
                events = run_events(deps, prep)
            except EventsFailed as exc:  # イベント処理自体の異常終了と時間切れだけは止めない
                interrupt.checkpoint()
                log.error("events stage failed: %s", exc)
                events = fallback_events(deps, prep, str(exc)[:300])
        limits.enter("finalize")
        return finalize(deps, prep, events)
    except Exception as exc:
        return error_outcome(exc)
