"""月次選定の純粋な判定規則。"""
from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from stockradar.core.codec import csv_bytes, read_csv
from stockradar.core.outcome import PipelineError
from stockradar.selection.common import exceeds
from stockradar.selection.config import GateConfig, SelectionConfig

EXCLUDED = "excluded"
NONE = "none"
EVIDENCE_COLUMNS = ["code", "name", "membership", "prev_membership", "change", "reason", "median_turnover",
                    "prev_median_turnover", "threshold", "n_bars", "last_bar", "fetch_status", "fetch_detail",
                    "fail_months", "gate_exempt"]


@dataclass(frozen=True)
class Observation:
    ok: bool
    n_bars: int = 0
    median: float | None = None
    last_bar: date | None = None
    detail: str = ""
    no_data: bool = False  # 取得は成功したが提供元に履歴がない


@dataclass(frozen=True)
class Prior:
    membership: str
    name: str = ""
    median: float | None = None
    fail_months: int = 0
    maybe_failed: bool = False  # 根拠のない旧月次で ipo だった（旧方式は失敗を ipo に入れていた）


@dataclass
class Decision:
    code: str
    name: str
    membership: str
    prev_membership: str
    reason: str
    change: str = ""
    median_turnover: float | None = None
    prev_median_turnover: float | None = None
    threshold: float | None = None
    n_bars: int | None = None
    last_bar: date | None = None
    fetch_status: str = "skipped"
    fetch_detail: str = ""
    fail_months: int = 0
    gate_exempt: str = ""

    @property
    def failed(self) -> bool:
        return self.fetch_status == "error"


def observe(result: Any, asof: date, cfg: SelectionConfig) -> Observation:
    """取得結果 1 件を判定値にする。"""
    if result is None:
        return Observation(False, detail="missing_result")
    status = getattr(result, "status", None)
    if status not in ("ok", "error"):
        raise PipelineError("internal_error", f"unexpected fetch status {status!r}")
    detail = " ".join(str(getattr(result, "detail", "") or "").split())[:200].lstrip("=+-@")
    if status == "error":
        return Observation(False, detail=detail or "error")
    series = getattr(result, "series", None)
    if series is None:
        return Observation(False, detail=detail or "empty_series")
    if len(series.bars) and series.bars.index[-1] > pd.Timestamp(asof):
        series = series.at(asof)
    n = len(series.bars)
    if n == 0:
        return Observation(True, detail=detail or "no_data", no_data=True)
    last = series.bars.index[-1].date()
    if n < cfg.turnover_window:
        return Observation(True, n, None, last, detail)
    tail = np.asarray(series.turnover_at_each_day(), dtype=float)[-cfg.turnover_window:]
    if not np.isfinite(tail).all() or (tail < 0).any():
        return Observation(False, n, None, last, "invalid_turnover")
    # 記録した値で判定を再現できるよう、丸めてから比べる
    return Observation(True, n, round(float(np.median(tail)), 2), last, detail)


def _change(prev: str, now: str) -> str:
    if now == "core":
        return "kept" if prev == "core" else "added"
    return "removed" if prev == "core" else ""


def decide(code: str, name: str, obs: Observation, prior: Prior | None, gap: int,
           cfg: SelectionConfig) -> Decision:
    prev = prior.membership if prior else NONE
    d = Decision(code, name, EXCLUDED, prev, "", prev_median_turnover=prior.median if prior else None,
                 n_bars=obs.n_bars, last_bar=obs.last_bar, median_turnover=obs.median,
                 fetch_status="ok" if obs.ok else "error", fetch_detail=obs.detail)
    if obs.ok and obs.n_bars < cfg.min_history_bars and prev in ("core", "illiquid"):
        # 十分な履歴があった銘柄の本数減少は、提供元の応答の欠けとみなす
        d.fetch_status = "error"
        d.fetch_detail = obs.detail if obs.no_data else f"history_regressed(n={obs.n_bars})"

    if d.failed:
        d.fail_months = prior.fail_months + gap if prior and prior.fail_months else 1
        if prev in (NONE, EXCLUDED):
            d.reason = "fetch_failed_excluded"
        elif d.fail_months <= cfg.max_carry_months:
            d.membership, d.reason = prev, "fetch_failed_carried"
        else:
            d.reason = "fetch_failed_expired"
    elif obs.no_data:
        d.membership, d.reason, d.fetch_status = "ipo", "no_data", "no_data"
    elif obs.n_bars < cfg.min_history_bars or obs.median is None:
        d.membership, d.reason = "ipo", "short_history"
    elif prev == "core":
        d.threshold = cfg.exit_turnover_yen
        d.membership, d.reason = (("core", "retained") if obs.median >= d.threshold
                                  else ("illiquid", "below_exit"))
    else:
        d.threshold = cfg.enter_turnover_yen
        d.membership, d.reason = (("core", "entered") if obs.median >= d.threshold
                                  else ("illiquid", "below_entry"))
    d.change = _change(prev, d.membership)
    return d


def _skipped(code: str, name: str, prior: Prior | None, reason: str, detail: str = "") -> Decision:
    prev = prior.membership if prior else NONE
    return Decision(code, name, EXCLUDED, prev, reason, _change(prev, EXCLUDED),
                    prev_median_turnover=prior.median if prior else None, fetch_detail=detail)


def select(names: Mapping[str, str], obs: Mapping[str, Observation], priors: Mapping[str, Prior],
           delisted: Mapping[str, date], later_delisted: Mapping[str, date], gap: int,
           cfg: SelectionConfig, gates: GateConfig) -> list[Decision]:
    """一覧の全銘柄と、一覧から消えた前回の所属銘柄について 1 行ずつ返す。"""
    out: list[Decision] = []
    for code in sorted(names):
        prior = priors.get(code)
        if code in delisted:
            out.append(_skipped(code, names[code], prior, "delisted", delisted[code].isoformat()))
        else:
            out.append(decide(code, names[code], obs.get(code) or observe(None, date.min, cfg), prior, gap, cfg))
    for code in sorted(set(priors) - set(names)):
        if priors[code].membership != EXCLUDED:
            out.append(_skipped(code, priors[code].name, priors[code], "not_listed"))
    out.sort(key=lambda d: d.code)

    evaluated = sum(d.fetch_status != "skipped" for d in out)
    budget = math.floor(gates.max_persistent_exempt_ratio * evaluated + 1e-9)
    no_data_budget = math.floor(gates.max_no_data_ratio * evaluated + 1e-9)
    for d in out:
        if d.fetch_status == "no_data":
            if d.code in later_delisted:
                d.gate_exempt = "delisted_after_asof"
            elif no_data_budget > 0:
                d.gate_exempt = "no_data"
                no_data_budget -= 1
            continue
        if not d.failed:
            continue
        prior = priors.get(d.code)
        if d.code in later_delisted:
            d.gate_exempt = "delisted_after_asof"
        elif prior and (prior.fail_months or prior.maybe_failed) and budget > 0:
            d.gate_exempt = "persistent"
            budget -= 1
    return out


def summarize(decisions: list[Decision]) -> dict[str, Any]:
    counts = Counter(d.membership for d in decisions)
    added = Counter(d.reason for d in decisions if d.change == "added")
    removed = Counter(d.reason for d in decisions if d.change == "removed")
    failed = [d for d in decisions if d.failed]
    no_data = [d for d in decisions if d.fetch_status == "no_data"]
    return {
        "counts": {m: counts.get(m, 0) for m in ("core", "ipo", "illiquid", EXCLUDED)},
        "evaluated": sum(d.fetch_status != "skipped" for d in decisions),
        "prev_core": sum(d.prev_membership == "core" for d in decisions),
        "added": sum(added.values()),
        "removed": sum(removed.values()),
        "added_by_reason": dict(sorted(added.items())),
        "removed_by_reason": dict(sorted(removed.items())),
        "by_reason": dict(sorted(Counter(d.reason for d in decisions).items())),
        "fetch_failed": len(failed),
        "no_data": len(no_data),
        "fetch_failed_counted": sum(not d.gate_exempt for d in failed + no_data),
        "fetch_failed_exempt": dict(sorted(Counter(d.gate_exempt for d in failed if d.gate_exempt).items())),
    }


def check_gates(summary: Mapping[str, Any], has_prior: bool, gates: GateConfig) -> list[dict[str, Any]]:
    checks = [("fetch_failure", summary["fetch_failed_counted"], summary["evaluated"],
               gates.max_fetch_failure_ratio)]
    if has_prior:
        prev = summary["prev_core"]
        checks += [("net_change", abs(summary["added"] - summary["removed"]), prev, gates.max_net_change_ratio),
                   ("gross_churn", summary["added"] + summary["removed"], prev, gates.max_gross_churn_ratio)]
    return [{"gate": g, "count": c, "base": b, "ratio": round(c / b, 6) if b else None, "limit": lim,
             "passed": not exceeds(c, b, lim)} for g, c, b, lim in checks]


def _cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.2f}"
    if isinstance(v, date):
        return v.isoformat()
    return str(v)


def evidence_csv(decisions: list[Decision]) -> bytes:
    rows = [{k: _cell(v) for k, v in asdict(d).items()} for d in decisions]
    return csv_bytes(pd.DataFrame(rows, columns=EVIDENCE_COLUMNS, dtype=object))


def priors_from_evidence(data: bytes) -> dict[str, Prior]:
    try:
        df = read_csv(data)
        return {r["code"]: Prior(r["membership"], r["name"],
                                 float(r["median_turnover"]) if r["median_turnover"] else None,
                                 int(r["fail_months"] or 0))
                for r in df.to_dict("records")}
    except (KeyError, ValueError) as e:
        raise PipelineError("input_invalid", f"corrupt evidence: {e}") from e
