"""日次フレームの読み取り。型付きでも CSV 由来の文字列でも同じ結果にする。"""
from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd

from stockradar.core.outcome import PipelineError
from stockradar.core.settings import load_config
from stockradar.metrics.normalize_instrument_code import normalize_instrument_code


def settings(section: str) -> dict[str, Any]:
    return load_config("engine.yaml")[section]


def require_columns(frame: pd.DataFrame, columns: Iterable[str]) -> None:
    missing = [c for c in columns if c not in frame.columns]
    if missing:
        raise PipelineError("input_invalid", f"missing columns: {missing[:10]}", {"missing_columns": missing})


def text(v: Any) -> str | None:
    """空欄・欠損は None。"""
    if v is None:
        return None
    if isinstance(v, str):
        return v if v.strip() else None
    if v is pd.NA or v is pd.NaT or (isinstance(v, float) and math.isnan(v)):
        return None
    return str(v)


def numeric(frame: pd.DataFrame, key: str) -> np.ndarray:
    """数値列を float 配列にする。空欄は NaN、数値でない値は input_invalid。"""
    col = frame[key]
    if pd.api.types.is_numeric_dtype(col.dtype) and not pd.api.types.is_bool_dtype(col.dtype):
        return col.to_numpy(dtype=float, na_value=np.nan)
    out = np.full(len(col), np.nan)
    for i, v in enumerate(col.tolist()):
        t = text(v)
        if t is None:
            continue
        if isinstance(v, bool):
            raise PipelineError("input_invalid", f"{key}: boolean is not a number")
        try:
            out[i] = float(t)
        except ValueError:
            raise PipelineError("input_invalid", f"{key}: not a number: {t[:40]!r}") from None
    return out


def codes_of(frame: pd.DataFrame) -> list[str]:
    require_columns(frame, ["code"])
    codes = [normalize_instrument_code(text(v) or "") for v in frame["code"].tolist()]
    if any(not c for c in codes):
        raise PipelineError("input_invalid", "empty code")
    if len(set(codes)) != len(codes):
        raise PipelineError("input_invalid", "duplicate codes")
    return codes


def require_day(frame: pd.DataFrame, day: date) -> None:
    if "date" not in frame.columns:
        return
    want = day.isoformat()
    for v in frame["date"].unique().tolist():
        got = v.date().isoformat() if isinstance(v, datetime) else str(v)[:10]
        if got != want:
            raise PipelineError("input_invalid", f"frame date {got} != {want}")


def check_int(values: np.ndarray, key: str) -> np.ndarray:
    ok = values[~np.isnan(values)]
    if not (np.isfinite(ok).all() and (ok == np.round(ok)).all()):
        raise PipelineError("input_invalid", f"{key}: non-integer value")
    return values


def missing_rates(values: np.ndarray, keys: list[str]) -> tuple[float, dict[str, float]]:
    """(全体の欠損率, 列ごとの欠損率)。分母は行数 × 指標数。"""
    if values.size == 0:
        return 0.0, {k: 0.0 for k in keys}
    per = np.isnan(values).mean(axis=0)
    return float(per.mean()), {k: float(r) for k, r in zip(keys, per.tolist(), strict=True)}


def close_enough(a: np.ndarray, b: np.ndarray, *, integer: bool = False) -> np.ndarray:
    """許容誤差 max(1e-9, |x|*1e-8) 以内か。両方欠損は一致。"""
    cfg = settings("comparison")
    both_nan = np.isnan(a) & np.isnan(b)
    with np.errstate(invalid="ignore"):
        diff = np.abs(a - b)
        tol = 0.0 if integer else np.maximum(float(cfg["abs_tol"]), np.abs(b) * float(cfg["rel_tol"]))
        return both_nan | (diff <= tol)
