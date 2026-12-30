"""履歴投影（全日付 × 全銘柄）とその品質記録。"""
from __future__ import annotations

import hashlib
import math
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from stockradar.core.outcome import Outcome, PipelineError
from stockradar.engine.catalog import Catalog, all_catalogs
from stockradar.engine.compute import compute, day_num, day_nums, prepare, prepare_benchmarks, to_date, typed_column
from stockradar.engine.frames import close_enough, codes_of, missing_rates, numeric, settings
from stockradar.prices.series import PriceSeries

PRE_LISTING = "pre_listing"
SUSPENDED = "suspended"
NO_DATA = "no_data"
BLOCKED = ("quarantined", "unverified")  # 価格ストアが読み出しを止めた日
REASON_CODES = (PRE_LISTING, SUSPENDED, NO_DATA, *BLOCKED)
KEY_COLUMNS = ("date", "code")
META_COLUMNS = ("reason", "perfect_order_censored")
_SAMPLE = 20


def _iso(d: int) -> str:
    return str(np.datetime64(int(d), "D"))


def _reason_column(codes: np.ndarray) -> pd.Categorical:
    return pd.Categorical.from_codes(codes.astype("int8"), categories=list(REASON_CODES))


def build_projection(series: dict[str, PriceSeries], benchmarks: dict[str, PriceSeries], catalog: Catalog,
                     dates: list[date], *,
                     blocked: dict[str, tuple[tuple[date, str], ...]] | None = None) -> pd.DataFrame:
    """dates × series の全組合せ。並びは (date, code) の昇順。

    列: date, code, カタログの指標, reason, perfect_order_censored。
    足のない行は指標が null で reason に理由が入る。
    blocked: 銘柄 -> ((開始日, 理由), ...)。開始日以降の行は空にし、先に挙げた理由を優先する。
    """
    days = sorted({to_date(d) for d in dates})
    nums = day_nums(days)
    benches = prepare_benchmarks(benchmarks, catalog, nums.tolist())
    if not days:
        raise PipelineError("invalid_request", "dates is empty")
    stops = {str(c): [(day_num(to_date(d)), why) for d, why in v] for c, v in (blocked or {}).items() if v}
    for c, v in stops.items():
        if any(why not in BLOCKED for _, why in v):
            raise PipelineError("invalid_request", f"{c}: unknown block reason")
    src = {str(c): s for c, s in (series or {}).items()}
    codes = sorted(set(src) | set(stops))
    if not codes:
        raise PipelineError("input_invalid", "series is empty")
    nd, nc, nm = len(days), len(codes), len(catalog.metrics)

    values = np.full((nd, nc, nm), np.nan)
    reason = np.full((nd, nc), -1, dtype="int8")
    censored = np.zeros((nd, nc), dtype=bool)
    warmup = 0
    for j, code in enumerate(codes):
        stop = np.full(nd, -1, dtype="int8")
        last = int(nums[-1])
        for since, why in reversed(stops.get(code, [])):
            stop[nums >= since] = REASON_CODES.index(why)
            last = min(last, since - 1)
        b = prepare(src[code]) if code in src else None
        if b is None or len(b) == 0:
            reason[:, j] = REASON_CODES.index(NO_DATA)
        else:
            lo = int(np.searchsorted(b.days, nums[0], side="left"))
            warmup = max(warmup, lo)
            pos = np.searchsorted(b.days, nums)
            hit = (b.days[np.minimum(pos, len(b) - 1)] == nums) & (stop < 0)
            if hit.any():
                h = compute(b.head(b.upto(last)), benches, catalog.metrics, lo)
                values[hit, j] = h.values[pos[hit]]
                censored[hit, j] = h.censored[pos[hit]]
            reason[~hit, j] = REASON_CODES.index(SUSPENDED)
            reason[(~hit) & (pos == 0), j] = REASON_CODES.index(PRE_LISTING)
        reason[stop >= 0, j] = stop[stop >= 0]

    flat = values.reshape(nd * nc, nm)
    data: dict[str, Any] = {
        "date": np.repeat(nums.astype("datetime64[D]").astype("datetime64[ns]"), nc),
        "code": pd.Categorical.from_codes(np.tile(np.arange(nc, dtype="int32"), nd), categories=codes),
    }
    for i, m in enumerate(catalog.metrics):
        data[m.key] = typed_column(np.ascontiguousarray(flat[:, i]), m.value_type)
    data["reason"] = _reason_column(reason.reshape(-1))
    data["perfect_order_censored"] = censored.reshape(-1)
    out = pd.DataFrame(data)
    out.attrs["catalog"] = catalog.fingerprint
    out.attrs["warmup_bars"] = int(warmup)
    return out


def _catalog_for(proj: pd.DataFrame, keys: list[str]) -> Catalog | None:
    fp = proj.attrs.get("catalog")
    cats = all_catalogs()
    for c in cats:
        if c.fingerprint == fp:
            return c
    return next((c for c in cats if c.metric_keys == keys), None)


def _validate(proj: pd.DataFrame) -> tuple[list[str], list[str], Catalog | None]:
    errors: list[str] = []
    lacking = [c for c in (*KEY_COLUMNS, *META_COLUMNS) if c not in proj.columns]
    if lacking:
        return [f"missing columns: {lacking}"], [], None
    keys = [str(c) for c in proj.columns if c not in (*KEY_COLUMNS, *META_COLUMNS)]
    cat = _catalog_for(proj, keys)
    if cat is None or list(proj.columns) != [*KEY_COLUMNS, *cat.metric_keys, *META_COLUMNS]:
        return ["columns do not match any catalog"], keys, cat
    if len(proj) == 0:
        return ["empty projection"], keys, cat
    if not pd.api.types.is_datetime64_any_dtype(proj["date"]):
        errors.append("date must be datetime")
    if not isinstance(proj["code"].dtype, pd.CategoricalDtype):
        errors.append("code must be categorical")
    if not isinstance(proj["reason"].dtype, pd.CategoricalDtype) or \
            list(proj["reason"].cat.categories) != list(REASON_CODES):
        errors.append("reason must be categorical with known codes")
    if proj["perfect_order_censored"].dtype != bool:
        errors.append("perfect_order_censored must be bool")
    for m in cat.metrics:
        want = "Int64" if m.value_type == "int" else "float64"
        if str(proj[m.key].dtype) != want:
            errors.append(f"{m.key} must be {want}")
    return errors, keys, cat


def _digest(nums: np.ndarray, code_idx: np.ndarray, codes: list[str], keys: list[str], values: np.ndarray,
            reason: np.ndarray, censored: np.ndarray) -> str:
    h = hashlib.sha256()
    h.update("\x1f".join(keys).encode() + b"\n" + "\x1f".join(codes).encode() + b"\n")
    h.update(nums.astype("<i8").tobytes())
    h.update(code_idx.astype("<i4").tobytes())
    h.update(reason.astype("i1").tobytes())
    h.update(censored.astype("u1").tobytes())
    canon = np.where(np.isnan(values), np.nan, values + 0.0)
    h.update(np.ascontiguousarray(canon, dtype="<f8").tobytes())
    return h.hexdigest()


def _compare(snapshots: dict[date, pd.DataFrame], cat: Catalog, uniq: np.ndarray, codes: list[str],
             values: np.ndarray, reason: np.ndarray) -> dict[str, Any]:
    nc = len(codes)
    where = {c: j for j, c in enumerate(codes)}
    total = {"dates": 0, "rows": 0, "rows_changed": 0, "cells_changed": 0,
             "only_in_snapshot": 0, "only_in_projection": 0}
    by_col = dict.fromkeys(cat.metric_keys, 0)
    max_diff = dict.fromkeys(cat.metric_keys, 0.0)
    changed_codes: set[str] = set()
    outside: list[str] = []
    for d in sorted(snapshots, key=to_date):
        day = to_date(d)
        n = day_num(day)
        i = int(np.searchsorted(uniq, n))
        if i >= len(uniq) or uniq[i] != n:
            outside.append(day.isoformat())
            continue
        snap = snapshots[d]
        snap_codes = codes_of(snap if "code" in snap.columns else pd.DataFrame({"code": list(snap.index)}))
        block = values[i * nc:(i + 1) * nc]
        present = reason[i * nc:(i + 1) * nc] < 0
        pairs = [(r, where[c]) for r, c in enumerate(snap_codes) if c in where]
        total["dates"] += 1
        total["rows"] += len(pairs)
        total["only_in_snapshot"] += len(snap_codes) - len(pairs)
        total["only_in_projection"] += int(present.sum()) - sum(1 for _, j in pairs if present[j])
        if not pairs:
            continue
        r_idx, j_idx = (np.array(x) for x in zip(*pairs, strict=True))
        changed = np.zeros(len(pairs), dtype=bool)
        for k, m in enumerate(cat.metrics):
            if m.key not in snap.columns:
                continue
            a, b = block[j_idx, k], numeric(snap, m.key)[r_idx]
            diff = ~close_enough(a, b, integer=m.value_type == "int")
            if diff.any():
                changed |= diff
                by_col[m.key] += int(diff.sum())
                total["cells_changed"] += int(diff.sum())
                gap = np.abs(a[diff] - b[diff])
                if np.isfinite(gap).any():
                    max_diff[m.key] = max(max_diff[m.key], float(np.nanmax(gap)))
        total["rows_changed"] += int(changed.sum())
        changed_codes.update(codes[j] for j in j_idx[changed].tolist())
    return {
        **total,
        "rows_changed_rate": total["rows_changed"] / total["rows"] if total["rows"] else 0.0,
        "cells_changed_by_column": {k: v for k, v in by_col.items() if v},
        "max_abs_diff": {k: v for k, v in max_diff.items() if v},
        "codes_changed": len(changed_codes),
        "codes_changed_sample": sorted(changed_codes)[:_SAMPLE],
        "dates_outside_projection": outside,
    }


def projection_quality(proj: pd.DataFrame, *, elapsed: float,
                       snapshots: dict[date, pd.DataFrame] | None) -> tuple[dict[str, Any], Outcome]:
    """品質記録と判定。スキーマ違反は failed、欠損過多と予算超過は degraded。"""
    cfg = settings("projection")
    budget = float(cfg["budget_seconds"])
    elapsed = float(elapsed)
    if not math.isfinite(elapsed) or elapsed < 0:
        raise PipelineError("invalid_request", "elapsed must be a non-negative number")
    rec: dict[str, Any] = {"version": 1, "rows": len(proj), "elapsed_seconds": round(elapsed, 3),
                           "budget_seconds": budget}

    def invalid(errors: list[str]) -> tuple[dict[str, Any], Outcome]:
        rec["errors"] = errors[:_SAMPLE]
        return rec, Outcome.of(["projection_invalid"], errors=errors[:5])

    errors, keys, cat = _validate(proj)
    if errors or cat is None:
        return invalid(errors)
    rec["catalog"] = cat.fingerprint

    nums = proj["date"].to_numpy().astype("datetime64[D]").astype("int64")
    codes = [str(c) for c in proj["code"].cat.categories]
    code_idx = proj["code"].cat.codes.to_numpy().astype("int64")
    reason = proj["reason"].cat.codes.to_numpy()
    censored = proj["perfect_order_censored"].to_numpy(dtype=bool)
    values = np.column_stack([proj[k].to_numpy(dtype=float, na_value=np.nan) for k in keys])

    uniq = np.unique(nums)
    nc = len(codes)
    if proj["date"].isna().any() or (code_idx < 0).any():
        return invalid(["null key"])
    if codes != sorted(codes):
        return invalid(["codes are not ascending"])
    step = np.diff(nums) * (nc + 1) + np.diff(code_idx)
    if (step == 0).any():
        return invalid(["duplicate (date, code)"])
    if (step < 0).any():
        return invalid(["rows are not ascending"])
    if len(proj) != len(uniq) * nc:
        return invalid(["projection is not a full dates x codes grid"])
    nan = np.isnan(values)
    absent = reason >= 0
    if (~nan[absent]).any() or censored[absent].any():
        return invalid(["rows with a reason must have null metrics"])
    if np.isinf(values).any():
        return invalid(["non-finite metric"])

    present = ~absent
    overall, per_col = missing_rates(values[present], keys)
    # 日ごとの欠損率（1 日だけの欠落を全体平均で薄めない）
    grid = nan.reshape(len(uniq), nc, len(keys))
    rows_per_day = present.reshape(len(uniq), nc).sum(axis=1)
    miss_per_day = (grid & present.reshape(len(uniq), nc, 1)).sum(axis=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        col_day = np.where(rows_per_day[:, None] > 0, miss_per_day / rows_per_day[:, None], 0.0)
    day_rate = col_day.mean(axis=1)
    worst = int(np.argmax(day_rate))
    counts = {r: int((reason == i).sum()) for i, r in enumerate(REASON_CODES)}
    held = sum(counts[r] for r in BLOCKED)
    listed = len(proj) - counts[PRE_LISTING] - held
    held_codes = sorted({codes[j] for j in np.unique(code_idx[np.isin(reason, [REASON_CODES.index(r)
                                                                                for r in BLOCKED])])})
    suspended_rate = (counts[SUSPENDED] + counts[NO_DATA]) / listed if listed else 0.0

    rec.update({
        "dates": len(uniq), "codes": nc, "first_date": _iso(uniq[0]), "last_date": _iso(uniq[-1]),
        "metrics": len(keys), "rows_with_bar": int(present.sum()), "rows_by_reason": counts,
        "missing_cells": int(miss_per_day.sum()), "missing_rate": overall,
        "missing_rate_by_column": per_col,
        "worst_day": {"date": _iso(uniq[worst]), "missing_rate": float(day_rate[worst]),
                      "column": keys[int(np.argmax(col_day[worst]))],
                      "column_missing_rate": float(col_day[worst].max())},
        "max_daily_missing_rate_by_column": dict(zip(keys, col_day.max(axis=0).tolist(), strict=True)),
        "suspended_rate": suspended_rate,
        "blocked": {"rows": held, "codes": len(held_codes), "codes_sample": held_codes[:_SAMPLE]},
        "perfect_order_censored_rows": int(censored.sum()),
        "perfect_order_censored_codes": len(np.unique(code_idx[censored])),
        "digest": _digest(nums, code_idx, codes, keys, values, reason, censored),
        "snapshot_diff": None if snapshots is None else _compare(snapshots, cat, uniq, codes, values, reason),
    })
    if "warmup_bars" in proj.attrs:
        w = int(proj.attrs["warmup_bars"])
        rec["warmup"] = {"bars": w, "target": int(cfg["warmup_bars"]),
                         "sufficient": w >= max(cat.required_bars.values())}

    reasons: list[str] = []
    if (not present.any() or float(day_rate.max()) > cfg["missing_degraded_above"]
            or float(col_day.max()) > cfg["column_missing_degraded_above"]
            or suspended_rate > cfg["suspended_degraded_above"]):
        reasons.append("projection_missing")
    if elapsed > budget:
        reasons.append("projection_over_budget")
    out = Outcome.of(reasons, rows=len(proj), missing_rate=round(overall, 6),
                     worst_day=rec["worst_day"], suspended_rate=round(suspended_rate, 6),
                     elapsed_seconds=rec["elapsed_seconds"], digest=rec["digest"])
    rec["status"], rec["reasons"] = out.status, list(out.reasons)
    return rec, out
