"""イベント付与の公開 API。契約は docs/contracts/adr006_events.md。"""
from __future__ import annotations

import json
import logging
import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import pandas as pd

from stockradar.core.calendar import today_jst
from stockradar.core.codec import canonical_json, csv_bytes, digest
from stockradar.core.links import safe_url
from stockradar.core.outcome import Outcome, PipelineError, severity
from stockradar.event_causes.scoring import ScoreWeights
from stockradar.events.cache import EventCache
from stockradar.events.config import EventsConfig, ScoringConfig, load_events_config
from stockradar.events.factory import build_sources, clients_of
from stockradar.events.fake import DisabledSource
from stockradar.events.model import (REASON_BY_STATUS, Event, EventSource, FetchRequest, FetchStatus, RowStatus,
                                     SourceResult, to_record)
from stockradar.events.ranking import (CAUSE_NOT_COLLECTED, CAUSE_UNAVAILABLE, EVENT_COLUMNS, LEGACY_COLUMNS,
                                       SCORE_COLUMNS, UNKNOWN_CAUSE_TEXT, URL_COLUMNS, Ranked, Target, assemble,
                                       build_row, candidates_frame, cell, check_frame, dedupe, frame_codes,
                                       missing_row, number, priority, rank, sanitize, select_targets,
                                       summary_frame)
from stockradar.events.registry import Registry, load_registry

log = logging.getLogger(__name__)

__all__ = ["EVENT_COLUMNS", "EventResult", "enrich", "fallback", "carry_over", "coverage", "preflight",
           "open_sources"]

MANIFEST_VERSION = 1


@dataclass
class EventResult:
    frame: pd.DataFrame
    outcome: Outcome
    manifest: dict[str, Any]
    cache: bytes | None
    # 監査用の中間成果物。0 件でもヘッダー付きで入る。
    artifacts: dict[str, bytes] = field(default_factory=dict)


def _day(v: Any, name: str) -> date:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    raise PipelineError("invalid_request", f"{name} must be a date")


def preflight(*, today: date | None = None, config: EventsConfig | None = None,
              registry: Registry | None = None, env: Mapping[str, str] | None = None) -> Outcome:
    """設定・台帳・環境変数を通信なしで検査する。"""
    try:
        build_sources(config or load_events_config(), registry or load_registry(), today=today, env=env)
    except PipelineError as e:
        return Outcome.of([e.code], events_preflight=e.detail)
    return Outcome.of()


def open_sources(*, today: date | None = None, config: EventsConfig | None = None,
                 registry: Registry | None = None, env: Mapping[str, str] | None = None) -> list[EventSource]:
    """複数回の呼び出しで共有できる提供元一式。遮断状態は共有される。"""
    return build_sources(config or load_events_config(), registry or load_registry(), today=today, env=env)


def _resolve(sources: Sequence[EventSource] | Mapping[str, EventSource] | None, cfg: EventsConfig,
             registry: Registry | None, today: date) -> list[EventSource]:
    reg = registry or load_registry()
    if sources is None:
        return build_sources(cfg, reg, today=today)
    items = list(sources.values()) if isinstance(sources, Mapping) else list(sources)
    names = [s.name for s in items]
    if len(set(names)) != len(names):
        raise PipelineError("preflight_failed", "events: duplicate source names")
    for s in items:
        if not isinstance(s, DisabledSource):
            reg.require(s.name, today)
    return items


def _fetch(src: EventSource, req: FetchRequest, cache: EventCache) -> SourceResult:
    if isinstance(src, DisabledSource):
        return src.fetch(req, cache)
    if not req.codes:
        return SourceResult(src.name, FetchStatus.COMPLETE, extra={"skipped": "no_targets"})
    try:
        res = src.fetch(req, cache)
    except MemoryError:
        raise  # メモリ上限の超過は処理全体の異常終了として扱う
    except Exception as e:  # 1 提供元の異常で全体を止めない
        log.exception("events: source %s raised", src.name)
        return SourceResult(src.name, FetchStatus.FAILED, attempts=1, failures=1,
                            details=[f"unexpected {type(e).__name__}"])
    if not isinstance(res, SourceResult) or res.source != src.name:
        raise PipelineError("events_contract_violation", f"{src.name}: invalid result")
    if any(e.source != src.name for e in res.events):
        raise PipelineError("events_contract_violation", f"{src.name}: event from another source")
    return res


@dataclass
class _Collected:
    rows: dict[int, dict[str, Any]]
    results: list[SourceResult]
    events: list[Event]
    ranked: list[tuple[Ranked, str]]
    stats: dict[str, Any]


def _collect(targets: list[Target], run_date: date, today: date, sources: list[EventSource],
             cache: EventCache, cfg: EventsConfig, *, regen: bool = False) -> _Collected:
    req = cfg.request(priority(targets), run_date, today, require_full_window=regen)
    clients = clients_of(sources)
    shared = cache.shared_for(today) if regen and targets else None
    before = [c.total_requests for c in clients]
    for c in clients:
        if shared is not None:
            for host, (kind, detail) in shared.get("stopped", {}).items():
                c.stop(host, kind, detail)
            c.start_run(max(0, cfg.regeneration_max_requests - int(shared.get("requests", 0))))
        else:
            c.start_run()
    results = [_fetch(s, req, cache) for s in sources]
    if shared is not None:
        for c, b in zip(clients, before, strict=True):
            shared["requests"] = int(shared.get("requests", 0)) + c.total_requests - b
            shared.setdefault("stopped", {}).update(c.stopped_hosts())

    active = [r for r in results if r.status != FetchStatus.DISABLED]
    if not active:
        rows = {t.pos: missing_row(t.prompt, RowStatus.NOT_COLLECTED) for t in targets}
        return _Collected(rows, results, [], [], {"events": 0, "candidates": 0})

    wanted = set(req.codes)
    raw: list[Event] = []
    excluded = 0
    for r in sorted(active, key=lambda r: r.source):
        drop = cfg.excluded(r.source)
        for ev in r.events:
            if ev.code not in wanted or not req.contains(ev):
                continue
            if ev.source_category in drop:
                excluded += 1
                continue
            raw.append(ev)
    events, removed = dedupe(raw)
    events, rejected = sanitize(events)
    ranked = rank(targets, events, run_date, cfg.scoring)
    rows = {}
    pairs = []
    for item in ranked:
        complete = all(s.status_for(item.target.code) == FetchStatus.COMPLETE for s in active)
        row = build_row(item, complete)
        rows[item.target.pos] = row
        pairs.append((item, row["event_status"]))
    stats = {"events": len(events), "candidates": sum(len(r.candidates) for r in ranked),
             "excluded_by_category": excluded, "duplicates_removed": removed, "urls_rejected": rejected}
    if stats["candidates"] != stats["events"]:
        raise PipelineError("events_contract_violation", "candidate count mismatch")
    return _Collected(rows, results, events, pairs, stats)


def _reasons(results: Iterable[SourceResult]) -> list[str]:
    results = list(results)
    if all(r.status == FetchStatus.DISABLED for r in results):
        return ["events_disabled"]
    return [REASON_BY_STATUS[r.status] for r in results if r.status in REASON_BY_STATUS]


def _finish(frame: pd.DataFrame, run_date: date, mode: str, cfg: EventsConfig, col: _Collected,
            rows: dict[int, dict[str, Any]], reasons: list[str], cache: bytes | None,
            extra: dict[str, Any]) -> EventResult:
    out = assemble(frame, rows)
    counts = Counter(out["event_status"].tolist())
    req = cfg.request((), run_date, run_date)
    sources = {r.source: r.summary() for r in col.results}
    manifest = {
        "version": MANIFEST_VERSION, "mode": mode, "run_date": run_date.isoformat(),
        "window": {"start": req.start.isoformat(), "cutoff": req.cutoff.isoformat()},
        "lookback_days": cfg.lookback_days, "cutoff": cfg.cutoff,
        "rows": len(out), "targets": len(rows),
        "status_counts": {s.value: counts.get(s.value, 0) for s in RowStatus},
        "sources": sources, **col.stats,
        "input_sha256": digest([[r.target.code, r.target.name, r.target.z] for r, _ in col.ranked]),
        **extra,
    }
    outcome = Outcome.of(reasons, event_sources={k: v["status"] for k, v in sources.items()})
    manifest["outcome"] = {"status": outcome.status, "reasons": list(outcome.reasons)}
    jsonl = b"".join(json.dumps(to_record(e), ensure_ascii=False).encode("utf-8") + b"\n" for e in col.events)
    artifacts = {
        "events.jsonl": jsonl,
        "event_cause_summary.csv": csv_bytes(summary_frame(col.ranked, run_date, cfg.scoring.mode)),
        "event_cause_candidates.csv": csv_bytes(candidates_frame((r for r, _ in col.ranked), run_date)),
        "event_manifest.json": canonical_json(manifest),
    }
    return EventResult(out, outcome, manifest, cache, artifacts)


def _dump(cache: EventCache, cfg: EventsConfig, registry: Registry, today: date) -> bytes:
    return cache.dump(today, cfg.retention_days, cfg.cache_max_bytes,
                      {n: s.retention_days for n, s in registry.sources.items()})


def enrich(frame: pd.DataFrame, run_date: date, *, sources: Sequence[EventSource] | None = None,
           cache: bytes | None = None, today: date | None = None, config: EventsConfig | None = None,
           registry: Registry | None = None) -> EventResult:
    """指標表にイベント列を付ける。提供元の障害は degraded。入力・設定の不正は PipelineError。"""
    run_date = _day(run_date, "run_date")
    today = _day(today, "today") if today is not None else today_jst()
    cfg = config or load_events_config()
    reg = registry or load_registry()
    codes = check_frame(frame, cfg.scoring)
    srcs = _resolve(sources, cfg, reg, today)
    store = EventCache.from_bytes(cache)
    col = _collect(select_targets(frame, codes, cfg.scoring), run_date, today, srcs, store, cfg)
    return _finish(frame, run_date, "enrich", cfg, col, col.rows, _reasons(col.results),
                   _dump(store, cfg, reg, today), {"cache_status": store.load_status})


def fallback(frame: pd.DataFrame, run_date: date, reason: str = "events_job_failed", *,
             config: EventsConfig | None = None) -> EventResult:
    """イベント処理自体が失敗したとき、対象行を unavailable にする。通信しない。"""
    severity(reason)
    run_date = _day(run_date, "run_date")
    try:
        cfg = config or load_events_config()
    except PipelineError:
        log.warning("events: fallback without valid config")
        cfg = None
    try:
        if cfg is None:
            raise PipelineError("input_invalid", "no config")
        targets = select_targets(frame, check_frame(frame, cfg.scoring), cfg.scoring)
        rows = {t.pos: missing_row(t.prompt, RowStatus.UNAVAILABLE) for t in targets}
    except PipelineError as e:
        # 対象を判定できない場合は全行を unavailable とする。
        log.warning("events: fallback cannot select targets (%s)", e.detail)
        rows = {i: missing_row("", RowStatus.UNAVAILABLE) for i in range(len(frame))}
    names = list(cfg.sources) if cfg else ["tdnet", "kabutan"]
    col = _Collected(rows, [SourceResult(n, FetchStatus.FAILED, details=[reason]) for n in names], [], [],
                     {"events": 0, "candidates": 0})
    if cfg is None:
        cfg = EventsConfig(ScoringConfig({"any_of": []}, ScoreWeights()), {})
    return _finish(frame, run_date, "fallback", cfg, col, rows, [reason], None, {})


def _original_status(rec: Mapping[str, Any]) -> RowStatus | None:
    """元の行が対象だったなら、その event_status を返す。"""
    given = cell(rec.get("event_status"))
    if given:
        try:
            st = RowStatus(given)
        except ValueError:
            raise PipelineError("input_invalid", f"unknown event_status {given!r}") from None
        return None if st == RowStatus.NOT_TARGET else st
    cause = cell(rec.get("event_cause_type")).upper()
    title = cell(rec.get("event_news_1_title"))
    if cause == CAUSE_UNAVAILABLE:
        return RowStatus.UNAVAILABLE
    if cause == CAUSE_NOT_COLLECTED:
        return RowStatus.NOT_COLLECTED
    if cause == "C" or title == UNKNOWN_CAUSE_TEXT:
        return RowStatus.NONE
    if cause or title:
        return RowStatus.FOUND if title else RowStatus.NONE
    return None


def _original_row(rec: Mapping[str, Any], status: RowStatus) -> tuple[dict[str, Any], int]:
    row: dict[str, Any] = {}
    rejected = 0
    for c in LEGACY_COLUMNS:
        v = rec.get(c)
        if c in SCORE_COLUMNS:
            f = number(v)
            row[c] = math.nan if f is None else f
        else:
            row[c] = v if isinstance(v, str) else cell(v)
    for c in URL_COLUMNS:
        if row[c].strip():
            url = safe_url(row[c])
            rejected += url is None
            row[c] = url or ""
    row["event_status"] = status.value
    return row, rejected


def carry_over(frame: pd.DataFrame, original: pd.DataFrame, run_date: date, *,
               sources: Sequence[EventSource] | None = None, cache: bytes | None = None,
               today: date | None = None, config: EventsConfig | None = None,
               registry: Registry | None = None) -> EventResult:
    """再生成用。元から対象だった行は元の値を引き継ぎ、新たな対象行だけ取得する。

    複数日を続けて処理するときは、前の結果の cache を次へ渡す。
    """
    run_date = _day(run_date, "run_date")
    today = _day(today, "today") if today is not None else today_jst()
    cfg = config or load_events_config()
    reg = registry or load_registry()
    codes = check_frame(frame, cfg.scoring)
    if not isinstance(original, pd.DataFrame) or ("code" not in original.columns and len(original)):
        raise PipelineError("input_invalid", "original must have a code column")
    kept: dict[str, tuple[Mapping[str, Any], RowStatus]] = {}
    cols = [c for c in EVENT_COLUMNS if c in original.columns]
    if len(original) and cols:
        for code, rec in zip(frame_codes(original), original[cols].to_dict("records"), strict=True):
            st = _original_status(rec)
            if st is not None:
                kept[code] = (rec, st)
    srcs = _resolve(sources, cfg, reg, today)

    rows: dict[int, dict[str, Any]] = {}
    fresh: list[Target] = []
    rejected = 0
    for t in select_targets(frame, codes, cfg.scoring):
        prev = kept.get(t.code)
        # 元が取得失敗・未収集だった行は取り直しを試みる。
        if prev and prev[1] in (RowStatus.FOUND, RowStatus.NONE):
            rows[t.pos], n = _original_row(*prev)
            rejected += n
        else:
            fresh.append(t)
    carried = len(rows)
    store = EventCache.from_bytes(cache)
    if fresh:
        col = _collect(fresh, run_date, today, srcs, store, cfg, regen=True)
        reasons = _reasons(col.results)
        blob: bytes | None = _dump(store, cfg, reg, today)
    else:
        col = _Collected({}, [], [], [], {"events": 0, "candidates": 0})
        reasons, blob = [], cache
    rows.update(col.rows)
    col.stats["urls_rejected"] = col.stats.get("urls_rejected", 0) + rejected
    return _finish(frame, run_date, "carry_over", cfg, col, rows, reasons, blob,
                   {"cache_status": store.load_status, "carried": carried, "newly_targeted": len(fresh)})


def coverage(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Web バンドル最上位の event_coverage。"""
    sources = manifest.get("sources") or {}
    return {
        "sources": {str(k): str(v.get("status") if isinstance(v, Mapping) else v) for k, v in sources.items()},
        "lookback_days": int(manifest.get("lookback_days", 20)),
        "cutoff": str(manifest.get("cutoff", "15:30")),
    }
