"""Web バンドル（web_asof_bundle_v1）の組み立て。"""
from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from stockradar.core import bundle_codec, calendar
from stockradar.core.codec import digest, sha256
from stockradar.core.links import safe_url
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.engine.catalog import BENCHMARK_ORDER, Catalog
from stockradar.engine.compute import compute, day_num, day_nums, prepare, prepare_benchmarks, to_date
from stockradar.engine.daily import LINK_COLUMNS, market_surge
from stockradar.engine.frames import codes_of, numeric, require_columns, require_day, settings, text
from stockradar.engine.history import PrecomputedHistory
from stockradar.prices.series import PriceSeries
from stockradar.storage import web_asof_bundle as wb
from stockradar.store.api import DerivedPart

_LOCAL = frozenset({"z_turnover_60", "turnover_ma_ratio_60", "price_change_pct", "perfect_order_days"})
_NEWS = tuple((f"event_news_{i}_title", f"event_news_{i}_url") for i in (1, 2, 3))
_IDENTITY = ("price_text", "research_prompt_block", "candle_labels", "link_kabutan", "link_kabutan_chart",
             "link_kabutan_news", "link_buffett", "link_minkabu", "link_yahoo")
_ROW_METRICS = (*wb.ROW_METRIC_KEYS, *wb.OPTIONAL_LAST_BAR_KEYS)
_EVENT_COLUMNS = ("research_prompt_block", *(c for pair in _NEWS for c in pair))
_CAUSE_STATUS = {"C": "none", "U": "unavailable", "N": "not_collected"}
_UNKNOWN_CAUSE = "材料不明・需給起因疑い"


def _src(key: str, bench: str) -> str:
    return key if key in _LOCAL else f"{key}_{bench}"


def _dumps(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _round(values: list[float]) -> list[float | None]:
    dec = wb.BUNDLE_FLOAT_DECIMALS
    return [round(v, dec) if math.isfinite(v) else None for v in values]


def _round_grid(grid: np.ndarray) -> list[list[float | None]]:
    """(行, 日) をまとめて丸める。結果は Python の round と同じ。"""
    flat = _round(grid.ravel().tolist())
    w = grid.shape[1]
    return [flat[i:i + w] for i in range(0, len(flat), w)]


def bundle_axis(run_date: date) -> list[date]:
    day = to_date(run_date)
    try:
        if not calendar.is_session(day):
            raise PipelineError("invalid_request", f"{day} is not a trading session")
        return calendar.sessions(calendar.shift(day, -(wb.AXIS_LEN - 1)), day)
    except ValueError as exc:
        raise PipelineError("invalid_request", str(exc)) from exc


def _texts(frame: pd.DataFrame, key: str) -> list[str | None]:
    if key not in frame.columns:
        return [None] * len(frame)
    return [text(v) for v in frame[key].tolist()]


def _news(frame: pd.DataFrame) -> tuple[list[list[dict[str, str]] | None], int]:
    """(ニュース, 拒否した URL 数)。拒否した URL は項目から外す。"""
    slots = [(_texts(frame, t), _texts(frame, u)) for t, u in _NEWS]
    out: list[list[dict[str, str]] | None] = []
    rejected = 0
    for i in range(len(frame)):
        items: list[dict[str, str]] = []
        for titles, urls in slots:
            title, url = titles[i], urls[i]
            if title is None:
                continue
            item = {"title": title.strip()}
            if url is not None:
                ok = safe_url(url)
                if ok is None:
                    rejected += 1
                else:
                    item["url"] = ok
            items.append(item)
        out.append(items or None)
    return out, rejected


def _statuses(frame: pd.DataFrame, has_events: bool) -> list[str]:
    if "event_status" in frame.columns:
        got = [(s or "").strip() for s in _texts(frame, "event_status")]
        bad = sorted({s for s in got if s not in wb.EVENT_STATUS_VALUES})
        if bad:
            raise PipelineError("input_invalid", f"invalid event_status: {bad[:5]}")
        return got
    if not has_events:
        return ["not_collected"] * len(frame)
    # event_status 列のない旧 CSV からの推定（イベント処理の引き継ぎと同じ規則）
    out: list[str] = []
    for cause, title in zip(_texts(frame, "event_cause_type"), _texts(frame, "event_news_1_title"),
                            strict=True):
        c, t = (cause or "").strip().upper(), (title or "").strip()
        if c in _CAUSE_STATUS:
            out.append(_CAUSE_STATUS[c])
        elif t == _UNKNOWN_CAUSE:
            out.append("none")
        elif t:
            out.append("found")
        else:
            out.append("none" if c else "not_target")
    return out


def _extras(frame: pd.DataFrame, extra: Mapping[str, Any] | None, input_id: str | None,
            input_sha256: str | None) -> dict[str, Any]:
    given = dict(extra or {})
    unknown = sorted(set(given) - set(wb.OPTIONAL_TOP_KEYS))
    if unknown:
        raise PipelineError("invalid_request", f"unknown bundle extras: {unknown}")
    if given.get("market_context") is None:
        given["market_context"] = market_surge(frame)
    if given.get("input") is None and input_id is not None and input_sha256 is not None:
        given["input"] = {"id": str(input_id), "sha256": str(input_sha256)}
    out = {k: dict(given[k]) if isinstance(given.get(k), Mapping) else given[k]
           for k in wb.OPTIONAL_TOP_KEYS if given.get(k) is not None}
    try:
        wb.validate_bundle_extensions(out)
        return json.loads(_dumps(out))
    except (ValueError, TypeError) as exc:
        raise PipelineError("input_invalid", f"invalid bundle extras: {exc}") from exc


def build_bundle_parts(frame: pd.DataFrame, series: dict[str, PriceSeries], benchmarks: dict[str, PriceSeries],
                       catalog: Catalog, *, set_id: str, run_date: date, input_id: str | None,
                       input_sha256: str | None, columnar: bool = True, extra: dict | None = None,
                       precomputed: PrecomputedHistory | None = None) -> tuple[list[DerivedPart], Outcome]:
    """topix・nikkei のバンドルと manifest。入力不正は例外、品質不足は ([], failed)。"""
    day = to_date(run_date)
    d = day_num(day)
    benches = prepare_benchmarks(benchmarks, catalog, [d])
    axis = bundle_axis(day)
    axis_n = day_nums(axis)
    first = int(axis_n[0])
    if precomputed is not None and not precomputed.usable(catalog, first, d, benches):
        precomputed = None
    if not set_id or not str(set_id).strip():
        raise PipelineError("invalid_request", "set_id is required")

    needed = list(dict.fromkeys(_src(k, b) for b in BENCHMARK_ORDER for k in wb.SERIES_METRIC_KEYS))
    lacking = [k for k in needed if k not in catalog.metric_keys]
    if lacking:
        raise PipelineError("catalog_mismatch", f"catalog lacks bundle metrics: {lacking[:5]}")
    require_columns(frame, ["date", "code", "name", "candle_labels", "price_text", *LINK_COLUMNS,
                            *catalog.metric_keys])
    has_events = any(c in frame.columns for c in (*_EVENT_COLUMNS, "event_status"))
    if has_events:
        require_columns(frame, _EVENT_COLUMNS)
    if len(frame) == 0:
        raise PipelineError("input_invalid", "empty frame")
    require_day(frame, day)
    codes = codes_of(frame)
    order = sorted(range(len(codes)), key=codes.__getitem__)
    frame = frame.iloc[order]
    codes = [codes[i] for i in order]
    names = _texts(frame, "name")
    unnamed = [c for c, n in zip(codes, names, strict=True) if n is None]
    if unnamed:
        raise PipelineError("input_invalid", f"empty names: {unnamed[:10]}", {"codes": unnamed[:50]})
    extras = _extras(frame, extra, input_id, input_sha256)

    # 履歴
    metrics = tuple(m for m in catalog.metrics if m.key in needed)
    pick = [catalog.metric_keys.index(m.key) for m in metrics] if precomputed is not None else []
    col = {m.key: i for i, m in enumerate(metrics)}
    need_bars = catalog.required_bars
    bench_bars = {b: benches[b].upto(d) for b in BENCHMARK_ORDER}
    hist = np.full((len(codes), len(axis), len(metrics)), np.nan)
    n_bars = np.zeros(len(codes), dtype=int)
    absent: list[str] = []
    off_axis = 0
    for i, code in enumerate(codes):
        given = (series or {}).get(code)
        if given is None:
            absent.append(code)
            continue
        b = prepare(given)
        n = b.upto(d)
        if n == 0 or int(b.days[n - 1]) != d:
            absent.append(code)
            continue
        lo = int(np.searchsorted(b.days, first, side="left"))
        hit = precomputed.lookup(code, b, d) if precomputed is not None else None
        vals = hit.history().values[lo:n][:, pick] if hit is not None else \
            compute(b.head(n), benches, metrics, lo).values[lo:n]
        days = b.days[lo:n]
        pos = np.searchsorted(axis_n, days)
        on = axis_n[pos] == days  # 営業日でない足は軸に載せない
        off_axis += int((~on).sum())
        hist[i, pos[on]] = vals[on]
        n_bars[i] = n
    if absent:
        raise PipelineError("input_invalid", f"no bar on {day} for {len(absent)} codes: {absent[:10]}",
                            {"codes": absent[:50]})

    csv = {k: numeric(frame, k) for k in catalog.metric_keys}
    tol = float(settings("bundle")["mismatch_abs_tol"])
    mismatched: set[str] = set()
    for k in needed:
        a, c = hist[:, -1, col[k]], csv[k]
        with np.errstate(invalid="ignore"):
            same = (np.isnan(a) & np.isnan(c)) | (np.abs(a - c) <= np.maximum(tol, np.abs(c) * 1e-8))
        mismatched.update(codes[i] for i in np.nonzero(~same)[0].tolist())
        hist[:, -1, col[k]] = c  # 最終足は CSV の値

    news, rejected = _news(frame)
    ident = {k: _texts(frame, k) for k in _IDENTITY}
    status = _statuses(frame, has_events)

    iso = day.isoformat()
    uid = str(set_id).strip().lower()
    detail: dict[str, Any] = {"rows": len(codes), "rejected_urls": rejected,
                              "last_bar_mismatches": len(mismatched),
                              "last_bar_mismatch_codes": sorted(mismatched)[:20]}
    if off_axis:
        detail["off_calendar_bars"] = off_axis
    if not has_events:
        detail["event_columns_absent"] = True

    parts: list[DerivedPart] = []
    objects: list[dict[str, Any]] = []
    fallback: list[str] = []
    rounded: dict[str, list[float | None]] = {}
    grids: dict[str, list[list[float | None]]] = {}
    for bench in BENCHMARK_ORDER:
        row_vals: dict[str, list[float | None]] = {}
        for k in _ROW_METRICS:
            src = _src(k, bench)
            if src not in rounded:
                rounded[src] = _round(csv[src].tolist()) if src in csv else [None] * len(codes)
            row_vals[k] = rounded[src]
        sma_need = need_bars[_src("rs_sma75", bench)]
        eligible = ((n_bars >= sma_need) & (bench_bars[bench] >= sma_need)).tolist()
        if not wb.sma75_cas_allowed(row_vals["rs_sma75"], eligible=eligible):
            return [], Outcome.of(["bundle_failed"], **detail,
                                  error=f"{bench}: rs_sma75 non-null rate below {wb.SMA75_NON_NULL_RATE_MIN}")
        rows: list[dict[str, Any]] = []
        ser: dict[str, dict[str, list[float | None]]] = {}
        cols: dict[str, list[list[float | None]]] = {}
        for k in wb.SERIES_METRIC_KEYS:
            src = _src(k, bench)
            if src not in grids:
                grids[src] = _round_grid(hist[:, :, col[src]])
            cols[k] = grids[src]
        for i, code in enumerate(codes):
            row: dict[str, Any] = {"code": code, "name": names[i]}
            for k in _ROW_METRICS:
                row[k] = row_vals[k][i]
            row["event_news_bundle"] = news[i]
            for k in _IDENTITY:
                row[k] = ident[k][i]
            row["event_status"] = status[i]
            rows.append(row)
            ser[code] = {k: cols[k][i] for k in wb.SERIES_METRIC_KEYS}
        payload: dict[str, Any] = {
            "schema_id": wb.SCHEMA_ID, "as_of": iso, "benchmark": bench, "metric_set_version_id": uid,
            "set_fingerprint": catalog.fingerprint, "axis_dates": [a.isoformat() for a in axis],
            "rows": rows, "series": ser, "csv_source": wb.CSV_SOURCE_ENRICHED, **extras,
        }
        try:
            wb.validate_web_asof_bundle(payload)
            wb.validate_bundle_extensions(payload)
        except wb.WebAsofBundleError as exc:
            raise PipelineError("input_invalid", str(exc)) from exc
        logical = sha256(_dumps(payload))
        blob, encoding = bundle_codec.pack(payload, columnar=columnar)
        if columnar and encoding != bundle_codec.ENCODING:
            fallback.append(bench)
        if len(blob) >= wb.GZIP_MAX_BYTES:
            return [], Outcome.of(["bundle_failed"], **detail,
                                  error=f"{bench}: bundle size {len(blob)} >= {wb.GZIP_MAX_BYTES}")
        parts.append(DerivedPart("web_asof_bundle", blob, logical, "application/gzip", bench))
        objects.append({"benchmark": bench, "byte_sha256": sha256(blob), "size_bytes": len(blob),
                        "schema_id": wb.SCHEMA_ID, "logical_digest": logical, "encoding": encoding})

    manifest = _dumps({
        "schema_id": "web_asof_manifest_v1", "as_of": iso, "metric_set_version_id": uid,
        "set_fingerprint": catalog.fingerprint, "objects": objects,
        "input_id": None if input_id is None else str(input_id), "input_sha256": input_sha256,
        "row_count": len(codes), "rejected_urls": rejected, "last_bar_mismatches": len(mismatched),
    })
    # 物理表現に依存しない digest
    manifest_digest = digest({
        "as_of": iso, "set_id": uid, "fingerprint": catalog.fingerprint, "input_id": input_id,
        "input_sha256": input_sha256, "bundles": [[p.benchmark, p.logical_digest] for p in parts]})
    parts.append(DerivedPart("web_asof_manifest", manifest, manifest_digest, "application/json"))
    detail["encoding"] = {o["benchmark"]: o["encoding"] for o in objects}
    detail["sizes"] = {o["benchmark"]: o["size_bytes"] for o in objects}
    reasons = ["bundle_encoding_fallback"] if fallback else ["ok"]
    return parts, Outcome.of(reasons, **detail)
