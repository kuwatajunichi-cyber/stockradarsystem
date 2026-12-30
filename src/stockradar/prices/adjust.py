"""提供元の分割調整値と未調整値の変換、計算日時点の調整（純関数）。"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from stockradar.prices.config import days_to_index, from_day, index_to_days
from stockradar.prices.model import DIVIDEND, SPINOFF, SPLIT
from stockradar.prices.series import OHLCV, POLICY_SPLIT_AND_DIVIDEND, POLICY_SPLIT_ONLY, PriceSeries

POLICIES = (POLICY_SPLIT_AND_DIVIDEND, POLICY_SPLIT_ONLY)
FRAME_COLUMNS = (*OHLCV, "Dividends", "Stock Splits")
_ALIASES = {"Div": "Dividends", "Split": "Stock Splits", "Splits": "Stock Splits", "Dividend": "Dividends"}
_LOWER = {c.lower(): c for c in (*FRAME_COLUMNS, "Capital Gains")}


def snap(x: np.ndarray | float, grid: int = 2) -> np.ndarray:
    """float32 由来の誤差を落とす。刻みに近ければ寄せ、遠ければ 4 桁に丸める。"""
    a = np.asarray(x, dtype=np.float64)
    r = np.round(a, grid)
    with np.errstate(invalid="ignore"):
        near = np.abs(a - r) <= np.maximum(2e-4, np.abs(a) * 1e-6)
    return np.where(near, r, np.round(a, 4))


def snap_volume(x: np.ndarray) -> np.ndarray:
    a = np.asarray(x, dtype=np.float64)
    r = np.round(a)
    with np.errstate(invalid="ignore"):
        near = np.abs(a - r) <= np.maximum(1e-3, np.abs(a) * 1e-6)
    return np.where(near, r, np.round(a, 4))


def snap_value(v: float) -> float:
    return float(snap(v))


def cum_future(f: np.ndarray) -> np.ndarray:
    """各 i について f[i+1:] の積。"""
    out = np.ones(len(f))
    if len(f) > 1:
        out[:-1] = np.cumprod(f[:0:-1])[::-1]
    return out


def normalize_frame(df: pd.DataFrame) -> pd.DataFrame:
    """提供元の表を標準列・tz なし日付・float にそろえる。"""
    cols = {}
    for c in df.columns:
        name = _ALIASES.get(c, _LOWER.get(str(c).lower()))
        if name:
            cols[c] = name
    out = df[list(cols)].rename(columns=cols)
    missing = [c for c in OHLCV if c not in out.columns]
    if missing:
        raise ValueError(f"missing columns: {missing}")
    data = {}
    for c in out.columns:
        s = out[c]
        if not pd.api.types.is_float_dtype(s.dtype):
            s = pd.to_numeric(s, errors="coerce")
        data[c] = s.to_numpy(dtype=np.float64, na_value=np.nan)
    n = len(out)
    div = np.nan_to_num(data.get("Dividends", np.zeros(n)))
    if "Capital Gains" in data:
        div = div + np.nan_to_num(data["Capital Gains"])
    data["Dividends"] = div
    data["Stock Splits"] = np.nan_to_num(data.get("Stock Splits", np.zeros(n)))
    idx = days_to_index(index_to_days(out.index))
    res = pd.DataFrame({c: data[c] for c in FRAME_COLUMNS}, index=idx)
    if not res.index.is_monotonic_increasing:
        res = res.sort_index(kind="stable")
    if res.index.has_duplicates:
        res = res[~res.index.duplicated(keep="last")]
    return res


@dataclass
class Parsed:
    """提供元応答を未調整に戻したもの。invalid は不正な足の (日, 理由)。"""
    days: np.ndarray
    values: np.ndarray
    actions: dict[tuple[int, str], float]
    invalid: list[tuple[int, str]] = field(default_factory=list)


def invalid_mask(v: np.ndarray, tol: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    px = v[:, :4]
    with np.errstate(invalid="ignore"):
        nonfinite = ~np.isfinite(v).all(axis=1)
        nonpos = (px <= 0).any(axis=1) | (v[:, 4] < 0)
        o, h, lo, c = px[:, 0], px[:, 1], px[:, 2], px[:, 3]
        bad = (h < np.maximum(o, c) * (1 - tol)) | (lo > np.minimum(o, c) * (1 + tol)) | (h < lo)
    return nonfinite, nonpos & ~nonfinite, bad & ~nonfinite & ~nonpos


def split_valid(days: np.ndarray, v: np.ndarray, tol: float) -> tuple[np.ndarray, np.ndarray, list[tuple[int, str]]]:
    nf, npos, bad = invalid_mask(v, tol)
    rej = nf | npos | bad
    if not rej.any():
        return days, v, []
    inv = [(int(days[i]), "non_finite" if nf[i] else "non_positive" if npos[i] else "ohlc_inconsistent")
           for i in np.nonzero(rej)[0]]
    return days[~rej], v[~rej], inv


def parse_frame(df: pd.DataFrame, tol: float = 1e-4, *, index_mode: bool = False) -> Parsed:
    """分割調整済みの応答を未調整 OHLCV とイベントに分ける。足のない日のイベントも保つ。"""
    f = normalize_frame(df)
    days = index_to_days(f.index)
    arr = f.to_numpy(dtype=np.float64)
    sp = np.where((arr[:, 6] > 0) & np.isfinite(arr[:, 6]), arr[:, 6], 1.0)
    dv = np.where((arr[:, 5] > 0) & np.isfinite(arr[:, 5]), arr[:, 5], 0.0)
    fut = cum_future(sp)
    v = np.empty((len(days), 5))
    v[:, :4] = snap(arr[:, :4] * fut[:, None])
    vol = arr[:, 4] / fut
    if index_mode:
        vol = np.where(np.isnan(vol) & np.isfinite(v[:, 3]), 0.0, vol)
    v[:, 4] = snap_volume(vol)
    actions: dict[tuple[int, str], float] = {}
    for i in np.nonzero(sp != 1.0)[0]:
        actions[(int(days[i]), SPLIT)] = round(float(sp[i]), 8)
    for i in np.nonzero(dv > 0)[0]:
        actions[(int(days[i]), DIVIDEND)] = snap_value(dv[i] * fut[i])
    # 価格がすべて欠けた行は「足なし」。イベントだけ持つ行は不正扱いしない
    empty = np.isnan(arr[:, :4]).all(axis=1)
    days, v = days[~empty], v[~empty]
    days, v, inv = split_valid(days, v, tol)
    return Parsed(days, v, actions, inv)


def to_provider_frame(days: np.ndarray, values: np.ndarray,
                      actions: dict[tuple[int, str], float]) -> pd.DataFrame:
    """未調整値から提供元形式（分割調整済み）を作る。主に Fake と検証用。"""
    all_days = np.union1d(days, np.array([k[0] for k in actions], dtype=np.int32)).astype(np.int32)
    arr = np.full((len(all_days), 7), np.nan)
    arr[np.searchsorted(all_days, days), :5] = values
    sp = np.ones(len(all_days))
    dv = np.zeros(len(all_days))
    for (d, k), val in actions.items():
        i = int(np.searchsorted(all_days, d))
        if k == SPLIT:
            sp[i] = val
        elif k == DIVIDEND:
            dv[i] = val
    fut = cum_future(sp)
    arr[:, :4] /= fut[:, None]
    arr[:, 4] *= fut
    arr[:, 5] = dv / fut
    arr[:, 6] = np.where(sp != 1.0, sp, 0.0)
    return pd.DataFrame(arr, index=days_to_index(all_days), columns=list(FRAME_COLUMNS))


@dataclass
class Expanded:
    split: np.ndarray       # 価格・出来高の分割比
    spin: np.ndarray        # 価格のみの比率
    div: np.ndarray         # 適用する配当（その足の尺度）
    invalid_div: list[tuple[int, float]]
    has_events: bool


def expand(days: np.ndarray, close: np.ndarray, actions: dict[tuple[int, str], float],
           max_yield: float = 0.5) -> Expanded:
    """イベントを足に割り当てる。足のない日のイベントは直後の足へ寄せる。
    先頭足以前と最終足より後のイベントは適用しない。"""
    n = len(days)
    sp, spin, dv = np.ones(n), np.ones(n), np.zeros(n)
    invalid: list[tuple[int, float]] = []
    if n < 2 or not actions:
        return Expanded(sp, spin, dv, invalid, False)
    keys = list(actions)
    ad = np.array([k[0] for k in keys], dtype=np.int64)
    pos = np.searchsorted(days, ad, side="left")
    divs: list[tuple[int, int, float]] = []
    hit = False
    for (d, kind), i in zip(keys, pos.tolist()):
        if i <= 0 or i >= n:
            continue
        val = actions[(d, kind)]
        if kind == SPLIT:
            sp[i] *= val
        elif kind == SPINOFF:
            spin[i] *= val
        else:
            divs.append((i, d, val))
            continue
        hit = True
    for i, d, val in divs:
        # 同じ足に複数の配当が寄った場合は、その足の尺度にそろえる
        for (d2, k2), v2 in actions.items() if days[i] != d else ():
            if k2 != DIVIDEND and d < d2 <= days[i]:
                val /= v2
        base = close[i - 1] / (sp[i] * spin[i])
        if (dv[i] + val) / base >= max_yield:
            invalid.append((d, val))
            continue
        dv[i] += val
        hit = True
    return Expanded(sp, spin, dv, invalid, hit)


def factors(close: np.ndarray, ex: Expanded, policy: str) -> tuple[np.ndarray, np.ndarray]:
    """(scale, split_scale)。scale = 未調整価格 / 調整後価格。"""
    if policy not in POLICIES:
        raise ValueError(f"unknown policy: {policy}")
    n = len(close)
    if not ex.has_events:
        ones = np.ones(n)
        return ones, ones
    split_scale = cum_future(ex.split)
    price_scale = split_scale * cum_future(ex.spin)
    if policy == POLICY_SPLIT_ONLY:
        return price_scale, split_scale
    k = np.ones(n)
    adj = close / price_scale
    k[1:] = 1.0 - (ex.div[1:] / price_scale[1:]) / adj[:-1]
    return price_scale / cum_future(k), split_scale


def apply_factors(values: np.ndarray, scale: np.ndarray, split_scale: np.ndarray) -> np.ndarray:
    out = np.empty_like(values)
    out[:, :4] = values[:, :4] / scale[:, None]
    out[:, 4] = values[:, 4] * split_scale
    return out


_COLS = pd.Index(list(OHLCV))


def frame(days: np.ndarray, values: np.ndarray) -> pd.DataFrame:
    return pd.DataFrame(values, index=days_to_index(days), columns=_COLS, copy=False)


def derive(code: str, days: np.ndarray, values: np.ndarray, actions: dict[tuple[int, str], float],
           asof: int, policy: str = POLICY_SPLIT_AND_DIVIDEND, *, legacy: bool = False,
           max_yield: float = 0.5) -> PriceSeries:
    n = int(np.searchsorted(days, asof, side="right"))
    d, v = days[:n], values[:n]
    if legacy or not actions or n < 2:
        ones = np.ones(n)
        return PriceSeries(code, frame(d, v.copy()), ones, ones.copy(), from_day(asof), policy, legacy)
    ex = expand(d, v[:, 3], actions, max_yield)
    scale, ss = factors(v[:, 3], ex, policy)
    return PriceSeries(code, frame(d, apply_factors(v, scale, ss)), scale, ss.copy(), from_day(asof), policy, legacy)
