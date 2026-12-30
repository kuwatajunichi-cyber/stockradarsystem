"""日次の指標フレームと品質判定。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from stockradar.core.outcome import Outcome, PipelineError
from stockradar.engine.catalog import Catalog
from stockradar.engine.compute import compute, day_num, prepare, prepare_benchmarks, to_date, typed_column
from stockradar.engine.frames import missing_rates, numeric, require_columns, settings, text
from stockradar.engine.history import PrecomputedHistory
from stockradar.prices.series import PriceSeries
from stockradar.utils.candle_descriptor import CandleFeatures, get_jpx_limit_table
from stockradar.utils.external_links import build_external_links

LINK_COLUMNS = tuple(build_external_links("0000", "link_prefix"))


@dataclass(frozen=True)
class DailyResult:
    frame: pd.DataFrame
    outcome: Outcome
    report: dict[str, Any]


def daily_columns(catalog: Catalog) -> list[str]:
    order = catalog.daily_metric_order()
    k = catalog.n_local()
    return ["date", "code", *order[:k], *LINK_COLUMNS, "n_bars_used", "name",
            "candle_labels", "price_text", *order[k:]]


def market_surge(frame: pd.DataFrame) -> dict[str, Any]:
    """z_turnover_60 > 2 の銘柄比率（分母は全行）。15% 超で急増日。"""
    cfg = settings("market_surge")
    key = "z_turnover_60"
    if key not in frame.columns:
        key = next((str(c) for c in frame.columns if str(c).startswith("z_turnover_")), key)
    require_columns(frame, [key])
    z = numeric(frame, key)
    with np.errstate(invalid="ignore"):
        hits = int((z > float(cfg["z_above"])).sum())
    ratio = hits / len(z) if len(z) else 0.0
    surge = ratio > float(cfg["ratio_above"])
    note = str(cfg["note"]).format(percent=round(ratio * 100)) if surge else None
    return {"ratio": float(ratio), "surge": bool(surge), "note": note}


def judge_quality(overall: float, per_column: dict[str, float], candle_errors: int) -> list[str]:
    cfg = settings("quality")
    reasons: list[str] = []
    worst = max(per_column.values(), default=0.0)
    if overall > cfg["missing_failed_above"] or worst > cfg["column_missing_failed_above"]:
        reasons.append("metrics_missing_exceeded")
    elif overall > cfg["missing_degraded_above"]:
        reasons.append("metrics_missing")
    if candle_errors >= cfg["candle_errors_failed_at"]:
        reasons.append("candle_errors_exceeded")
    elif candle_errors >= cfg["candle_errors_degraded_at"]:
        reasons.append("candle_errors")
    return reasons


def _judge_excluded(n: int) -> list[str]:
    cfg = settings("quality")
    if n >= cfg["excluded_failed_at"]:
        return ["price_exclusions_exceeded"]
    return ["price_exclusions"] if n >= cfg["excluded_degraded_at"] else []


def _candle(frame: pd.DataFrame, scale: np.ndarray) -> tuple[str, str]:
    return CandleFeatures(frame, scale).describe([len(frame) - 1])[0]


def compute_daily(series: dict[str, PriceSeries], benchmarks: dict[str, PriceSeries], catalog: Catalog,
                  run_date: date, names: dict[str, str], *, enforce_quality: bool = True,
                  precomputed: PrecomputedHistory | None = None) -> DailyResult:
    """run_date の指標フレーム。判定が failed のときはヘッダーだけの空フレームを返す。"""
    day = to_date(run_date)
    d = day_num(day)
    benches = prepare_benchmarks(benchmarks, catalog, [d])
    if precomputed is not None and not precomputed.usable(catalog, d, d, benches):
        precomputed = None

    try:
        get_jpx_limit_table()  # 設定の破損は銘柄単位の失敗に混ぜない
    except Exception as exc:
        raise PipelineError("preflight_failed", f"invalid JPX limit table: {exc}") from exc

    columns = daily_columns(catalog)
    report: dict[str, Any] = {"run_date": day.isoformat(), "catalog": catalog.fingerprint,
                              "enforce_quality": enforce_quality}

    def empty(reasons: list[str]) -> DailyResult:
        return DailyResult(pd.DataFrame({c: [] for c in columns}), Outcome.of(reasons), report)

    codes: list[str] = []
    rows: list[np.ndarray] = []
    n_bars: list[int] = []
    labels: list[str | None] = []
    texts: list[str | None] = []
    excluded: dict[str, str] = {}
    candle_errors: dict[str, str] = {}
    censored: list[str] = []
    unnamed: list[str] = []

    for code in sorted(series or {}):
        b = prepare(series[code])
        n = b.upto(d)
        if n == 0 or int(b.days[n - 1]) != d:
            excluded[code] = "no_bar_on_run_date" if n else "no_bars"
            continue
        if text(names.get(code)) is None:
            unnamed.append(code)
            continue
        hit = precomputed.lookup(code, b, d) if precomputed is not None else None
        if hit is not None:
            h = hit.history()
        else:
            b = b.head(n)
            h = compute(b, benches, catalog.metrics, n - 1)
        codes.append(code)
        rows.append(h.values[n - 1])
        n_bars.append(n)
        if h.censored[n - 1]:
            censored.append(code)
        try:
            lab, txt = hit.candle(n - 1) if hit is not None else _candle(b.frame, b.scale)
        except Exception as exc:  # 銘柄単位の失敗は集計して品質判定に回す
            candle_errors[code] = f"{type(exc).__name__}: {exc}"[:200]
            labels.append(None)
            texts.append(None)
        else:
            labels.append(lab)
            texts.append(txt)

    report["excluded"] = excluded
    reasons = _judge_excluded(len(excluded))
    if unnamed:
        report["unnamed"] = unnamed
        return empty(["input_invalid", *reasons])
    if not codes:
        report["rows"] = 0
        return empty(reasons if "price_exclusions_exceeded" in reasons else ["input_invalid", *reasons])

    values = np.vstack(rows)
    overall, per_column = missing_rates(values, catalog.metric_keys)
    gate = judge_quality(overall, per_column, len(candle_errors))
    report.update({
        "rows": len(codes),
        "missing_rate": overall,
        "missing_rate_by_column": per_column,
        "missing_cells": int(np.isnan(values).sum()),
        "candle_errors": candle_errors,
        "perfect_order_censored": {"flag": bool(censored), "count": len(censored), "codes": censored},
        "quality_gate": {"reasons": gate, "enforced": enforce_quality},
    })
    if enforce_quality:
        reasons += gate

    data: dict[str, Any] = {"date": [day.isoformat()] * len(codes), "code": codes}
    for i, m in enumerate(catalog.metrics):
        data[m.key] = typed_column(values[:, i], m.value_type)
    links = [build_external_links(c, "link_prefix") for c in codes]
    for k in LINK_COLUMNS:
        data[k] = [link[k] for link in links]
    data["n_bars_used"] = np.array(n_bars, dtype="int64")
    data["name"] = [str(names[c]) for c in codes]
    data["candle_labels"] = labels
    data["price_text"] = texts
    frame = pd.DataFrame({c: data[c] for c in columns})
    if catalog.find("z_turnover") is not None:
        report["market_surge"] = market_surge(frame)

    outcome = Outcome.of(reasons, rows=len(codes), missing_rate=round(overall, 6),
                         candle_errors=len(candle_errors), excluded=len(excluded))
    if outcome.failed:
        return DailyResult(pd.DataFrame({c: [] for c in columns}), outcome, report)
    return DailyResult(frame, outcome, report)
