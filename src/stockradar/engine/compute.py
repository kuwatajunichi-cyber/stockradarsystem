"""銘柄ごとに全日付の指標を 1 回で計算する純関数。

意味は従来の 1 日ずつの実装（stockradar.indicators）と同じ。
売買代金と z スコアは各日 t 時点の尺度で計算する。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

from stockradar.core.outcome import PipelineError
from stockradar.engine.catalog import Catalog, MetricDef, min_periods
from stockradar.prices.series import OHLCV, PriceSeries


# ---------------------------------------------------------------- 入力の検査

def to_date(d: date | datetime | str) -> date:
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date):
        return d
    try:
        return date.fromisoformat(str(d)[:10])
    except ValueError as exc:
        raise PipelineError("invalid_request", f"invalid date: {d!r}") from exc


def day_num(d: date) -> int:
    return int(np.datetime64(d, "D").astype("int64"))


def day_nums(days: Iterable[date]) -> np.ndarray:
    return np.array([np.datetime64(d, "D") for d in days], dtype="datetime64[D]").astype("int64")


def to_index(nums: np.ndarray) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(nums.astype("datetime64[D]").astype("datetime64[ns]"), name="date")


@dataclass(frozen=True)
class Bars:
    """検査済みの系列（配列表現）。"""

    code: str
    days: np.ndarray  # 1970-01-01 からの日数
    close: np.ndarray
    volume: np.ndarray
    scale: np.ndarray
    split_scale: np.ndarray
    frame: pd.DataFrame

    def __len__(self) -> int:
        return len(self.days)

    def upto(self, day: int) -> int:
        """day 以下の本数。"""
        return int(np.searchsorted(self.days, day, side="right"))

    def has(self, day: int) -> bool:
        n = self.upto(day)
        return n > 0 and int(self.days[n - 1]) == day

    def head(self, n: int) -> "Bars":
        if n >= len(self.days):
            return self
        return Bars(self.code, self.days[:n], self.close[:n], self.volume[:n],
                    self.scale[:n], self.split_scale[:n], self.frame.iloc[:n])


def prepare(series: PriceSeries, *, error: str = "input_invalid", need_volume: bool = True) -> Bars:
    bars = series.bars
    idx = bars.index
    code = str(series.code)
    if not isinstance(idx, pd.DatetimeIndex) and len(idx):
        raise PipelineError(error, f"{code}: index must be DatetimeIndex")
    if isinstance(idx, pd.DatetimeIndex) and idx.tz is not None:
        raise PipelineError(error, f"{code}: index must be tz-naive")
    need = OHLCV if need_volume else ("Close",)
    missing = [c for c in need if c not in bars.columns]
    if missing and len(bars):
        raise PipelineError(error, f"{code}: missing columns {missing}")
    n = len(bars)
    if n == 0:
        e = np.empty(0)
        return Bars(code, np.empty(0, dtype="int64"), e, e, e, e, bars)
    days = idx.to_numpy().astype("datetime64[D]").astype("int64")
    if n > 1 and not (np.diff(days) > 0).all():
        raise PipelineError(error, f"{code}: dates must be ascending and unique")
    close = bars["Close"].to_numpy(dtype=float)
    volume = bars["Volume"].to_numpy(dtype=float) if "Volume" in bars.columns else np.zeros(n)
    scale = np.asarray(series.scale, dtype=float)
    split = np.asarray(series.split_scale, dtype=float)
    if len(scale) != n or len(split) != n:
        raise PipelineError(error, f"{code}: scale length mismatch")
    if not (np.isfinite(scale).all() and np.isfinite(split).all() and (scale > 0).all() and (split > 0).all()):
        raise PipelineError(error, f"{code}: invalid scale")
    return Bars(code, days, close, volume, scale, split, bars)


def prepare_benchmarks(benchmarks: Mapping[str, PriceSeries] | None, catalog: Catalog,
                       required: Iterable[int] = ()) -> dict[str, Bars]:
    """カタログが要求するベンチマークを検査する。required の各日に足が必要。"""
    days = list(required)
    out: dict[str, Bars] = {}
    for name in catalog.benchmarks:
        s = (benchmarks or {}).get(name)
        if s is None or len(s.bars) == 0:
            raise PipelineError("benchmark_missing", f"benchmark {name} is missing", {"benchmark": name})
        b = prepare(s, error="benchmark_missing", need_volume=False)
        if not np.isfinite(b.close).all():
            raise PipelineError("benchmark_missing", f"benchmark {name} has invalid close", {"benchmark": name})
        for d in days:
            if not b.has(d):
                last = str(np.datetime64(int(b.days[-1]), "D"))
                want = str(np.datetime64(int(d), "D"))
                raise PipelineError("benchmark_missing", f"benchmark {name} has no bar on {want} (last {last})",
                                    {"benchmark": name, "required": want, "last": last})
        out[name] = b
    return out


# ---------------------------------------------------------------- 配列演算

def _shift(a: np.ndarray, k: int) -> np.ndarray:
    out = np.full(len(a), np.nan)
    if k < len(a):
        out[k:] = a[:len(a) - k]
    return out


def _ret(a: np.ndarray, k: int) -> np.ndarray:
    s = _shift(a, k)
    with np.errstate(all="ignore"):
        return a / np.where(s == 0, np.nan, s) - 1.0


def _ffill(a: np.ndarray) -> np.ndarray:
    if len(a) == 0:
        return a.copy()
    idx = np.where(np.isnan(a), 0, np.arange(len(a)))
    np.maximum.accumulate(idx, out=idx)
    return a[idx]


def _windows(a: np.ndarray, w: int, lo: int) -> np.ndarray:
    """行 i（lo 以上）で終わる長さ w の窓。先頭より前は NaN。"""
    padded = np.concatenate([np.full(w - 1, np.nan), a])
    return sliding_window_view(padded, w)[lo:]


def _stats(win: np.ndarray, minp: int) -> tuple[np.ndarray, np.ndarray]:
    """窓ごとの平均と標準偏差（ddof=1）。NaN は除く。"""
    ok = ~np.isnan(win)
    n = ok.sum(axis=1)
    with np.errstate(all="ignore"):
        mean = np.where(ok, win, 0.0).sum(axis=1) / n
        dev = np.where(ok, win - mean[:, None], 0.0)
        ss = (dev * dev).sum(axis=1)
        std = np.sqrt(ss / (n - 1))
        # 全要素が同じ値なら平均の丸め誤差を分散とみなさない
        hi = np.where(ok, win, -np.inf).max(axis=1)
        low = np.where(ok, win, np.inf).min(axis=1)
        std = np.where(hi == low, 0.0, std)
    bad = n < minp
    return np.where(bad, np.nan, mean), np.where(bad, np.nan, std)


def _zscore(cur: np.ndarray, mean: np.ndarray, std: np.ndarray) -> np.ndarray:
    with np.errstate(all="ignore"):
        return (cur - mean) / np.where(std == 0, np.nan, std)


def _pad(values: np.ndarray, lo: int, n: int) -> np.ndarray:
    if lo == 0:
        return values
    out = np.full(n, np.nan)
    out[lo:] = values
    return out


def _sma(a: np.ndarray, w: int) -> np.ndarray:
    # 同値比較の結果を従来実装と揃えるため同じ移動平均を使う
    if len(a) == 0:
        return np.empty(0)
    return pd.Series(a).rolling(window=w, min_periods=w).mean().to_numpy()


def _perfect_order(close: np.ndarray, m: MetricDef) -> tuple[np.ndarray, np.ndarray]:
    """(連続日数, 打ち切りフラグ)。"""
    n = len(close)
    w1, w2, w3 = m.params["sma_windows"]
    s1, s2, s3 = _sma(close, w1), _sma(close, w2), _sma(close, w3)
    with np.errstate(invalid="ignore"):
        ordered = (s1 > s2) & (s2 > s3)
    pos = np.arange(n)
    last_false = np.maximum.accumulate(np.where(ordered, -1, pos)) if n else pos
    run = (pos - last_false).astype(float)
    # 判定できる最初の足から連続している場合、それ以前が不明
    censored = (run > 0) & (last_false == max(w1, w2, w3) - 2)
    short = pos < m.min_history - 1
    run[short] = np.nan
    return run, censored & ~short


def _turnover_metrics(b: Bars, w: int, lo: int, want_z: bool, want_ratio: bool
                      ) -> tuple[np.ndarray | None, np.ndarray | None]:
    n = len(b)
    start = max(lo, w)
    z = np.full(n, np.nan) if want_z else None
    ratio = np.full(n, np.nan) if want_ratio else None
    if start >= n:
        return z, ratio
    factor = b.scale[start:] / b.split_scale[start:]
    win = _windows(b.close * b.volume, w, start)
    if (factor != 1.0).any():
        win = win * factor[:, None]
    minp = min_periods(w)
    if z is not None:
        with np.errstate(all="ignore"):
            logs = np.log1p(win)
        mean, std = _stats(logs, minp)
        z[start:] = _zscore(logs[:, -1], mean, std)
    if ratio is not None:
        ok = ~np.isnan(win)
        cnt = ok.sum(axis=1)
        with np.errstate(all="ignore"):
            mean = np.where(ok, win, 0.0).sum(axis=1) / cnt
            mean = np.where((cnt < minp) | (mean <= 0), np.nan, mean)
            ratio[start:] = win[:, -1] / mean
    return z, ratio


def _next_valid(a: np.ndarray) -> np.ndarray:
    n = len(a)
    idx = np.where(np.isnan(a), n, np.arange(n))
    return np.minimum.accumulate(idx[::-1])[::-1] if n else idx


class _Pair:
    """銘柄とベンチマークの終値を和集合の日付軸に並べたもの。"""

    def __init__(self, b: Bars, bench: Bars):
        if len(b.days) == len(bench.days) and np.array_equal(b.days, bench.days):
            self.s, self.b = b.close, bench.close
            self.take = np.arange(len(b.days))
        else:
            axis = np.union1d(b.days, bench.days)
            self.take = np.searchsorted(axis, b.days)
            self.s = np.full(len(axis), np.nan)
            self.b = np.full(len(axis), np.nan)
            self.s[self.take] = b.close
            self.b[np.searchsorted(axis, bench.days)] = bench.close
        self.n = len(self.s)
        self.sf, self.bf = _ffill(self.s), _ffill(self.b)
        self._rets: dict[int, tuple[np.ndarray, np.ndarray]] = {}
        self._daily: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None

    def rets(self, k: int) -> tuple[np.ndarray, np.ndarray]:
        if k not in self._rets:
            self._rets[k] = (_ret(self.sf, k), _ret(self.bf, k))
        return self._rets[k]

    def rs(self, k: int) -> np.ndarray:
        s, b = self.rets(k)
        return s - b

    def daily(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        if self._daily is None:
            with np.errstate(all="ignore"):
                x = self.sf / _shift(self.sf, 1) - 1.0
                y = self.bf / _shift(self.bf, 1) - 1.0
            bad = np.isnan(x) | np.isnan(y)
            first = np.maximum(_next_valid(self.s), _next_valid(self.b))
            self._daily = (np.where(bad, np.nan, x), np.where(bad, np.nan, y), first)
        return self._daily

    def pair_windows(self, w: int, lo: int, hi: int) -> tuple[np.ndarray, np.ndarray]:
        """終端 e（lo <= e < hi）ごとに、足 (e-w, e] の中だけで前方補完した日次収益率。"""
        x, y, first = self.daily()
        xw = _windows(x, w - 1, lo)[:hi - lo]
        yw = _windows(y, w - 1, lo)[:hi - lo]
        head = np.arange(lo, hi) - (w - 1)
        skip = first[head] - head
        rows = np.nonzero(skip > 0)[0]
        if len(rows):
            # 窓の先頭が欠けている場合、窓内で最初の観測までの収益率は使えない
            xw, yw = xw.copy(), yw.copy()
            mask = np.arange(w - 1)[None, :] < skip[rows][:, None]
            xw[rows] = np.where(mask, np.nan, xw[rows])
            yw[rows] = np.where(mask, np.nan, yw[rows])
        return xw, yw


def _info_ratio(p: _Pair, w: int, lo: int) -> np.ndarray:
    out = np.full(p.n, np.nan)
    start = max(lo, w)
    if start < p.n:
        xw, yw = p.pair_windows(w, start, p.n)
        mean, std = _stats(xw - yw, min_periods(w))
        out[start:] = _zscore(mean, np.zeros_like(mean), std)
    return out


def _beta_rs(p: _Pair, bw: int, rw: int, lo: int) -> np.ndarray:
    out = np.full(p.n, np.nan)
    start = max(lo, bw + rw)
    if start >= p.n:
        return out
    xw, yw = p.pair_windows(bw, start - rw, p.n - rw)
    ok = ~np.isnan(xw)
    k = ok.sum(axis=1)
    with np.errstate(all="ignore"):
        mx = np.where(ok, xw, 0.0).sum(axis=1) / k
        my = np.where(ok, yw, 0.0).sum(axis=1) / k
        dx = np.where(ok, xw - mx[:, None], 0.0)
        dy = np.where(ok, yw - my[:, None], 0.0)
        var = (dy * dy).sum(axis=1) / k
        cov = (dx * dy).sum(axis=1) / k
        flat = np.where(ok, yw, -np.inf).max(axis=1) == np.where(ok, yw, np.inf).min(axis=1)
        beta = np.where((k >= min_periods(bw)) & (var != 0) & ~flat, cov / var, np.nan)
        s, b = p.rets(rw)
        out[start:] = s[start:] - beta * b[start:]
    return out


def _accel_z(acc: np.ndarray, w: int, lo: int) -> np.ndarray:
    if lo >= len(acc):
        return np.full(len(acc), np.nan)
    mean, std = _stats(_windows(acc, w, lo), min_periods(w))
    # 当日が欠損なら窓内の最後の有効値を使う（従来どおり）
    return _pad(_zscore(_ffill(acc)[lo:], mean, std), lo, len(acc))


def _rs_sma(p: _Pair, sw: int, rw: int) -> np.ndarray:
    ss, bs = _sma(p.s, sw), _sma(p.b, sw)
    keep = ~(np.isnan(ss) & np.isnan(bs))
    if not keep.any():
        return np.full(p.n, np.nan)
    head = int(np.argmax(keep))
    if not (np.isnan(ss[head:]).any() or np.isnan(bs[head:]).any()):
        return _ret(ss, rw) - _ret(bs, rw)
    v = _ret(_ffill(ss[keep]), rw) - _ret(_ffill(bs[keep]), rw)
    j = np.cumsum(keep) - 1
    return np.where(j >= 0, v[np.maximum(j, 0)], np.nan)


@dataclass(frozen=True)
class History:
    days: np.ndarray
    values: np.ndarray  # (行, 指標)。lo より前は未計算
    censored: np.ndarray  # perfect_order_days が系列の先頭で打ち切られている


def compute(b: Bars, benches: Mapping[str, Bars], metrics: tuple[MetricDef, ...], lo: int = 0) -> History:
    """b の各足について metrics を計算する。lo 以降の行だけを保証する。"""
    n = len(b)
    lo = min(max(lo, 0), n)
    out = np.full((n, len(metrics)), np.nan)
    censored = np.zeros(n, dtype=bool)
    if n == 0 or lo >= n:
        return History(b.days, out, censored)
    col = {m.key: i for i, m in enumerate(metrics)}

    with np.errstate(all="ignore"):
        by_window: dict[int, dict[str, str]] = {}
        for m in metrics:
            if m.kind == "turnover":
                out[:, col[m.key]] = (b.close * b.scale) * (b.volume / b.split_scale)
            elif m.kind == "price_change":
                out[:, col[m.key]] = _ret(b.close, 1) * 100.0
            elif m.kind == "perfect_order":
                out[:, col[m.key]], censored = _perfect_order(b.close, m)
            elif m.kind in ("z_turnover", "turnover_ma_ratio"):
                by_window.setdefault(m.params["z_lookback"], {})[m.kind] = m.key
        for w, keys in by_window.items():
            z, r = _turnover_metrics(b, w, lo, "z_turnover" in keys, "turnover_ma_ratio" in keys)
            if z is not None:
                out[:, col[keys["z_turnover"]]] = z
            if r is not None:
                out[:, col[keys["turnover_ma_ratio"]]] = r

        for name in dict.fromkeys(m.bench for m in metrics if m.bench):
            p = _Pair(b, benches[name])
            plo = int(p.take[lo])
            for m in metrics:
                if m.bench != name:
                    continue
                q = m.params
                if m.kind == "rs":
                    v = p.rs(q["window"])
                elif m.kind == "rs_accel":
                    v = p.rs(q["short_window"]) - p.rs(q["long_window"])
                elif m.kind == "rs_accel_z":
                    v = _accel_z(p.rs(q["short_window"]) - p.rs(q["long_window"]), q["z_lookback"], plo)
                elif m.kind == "info_ratio":
                    v = _info_ratio(p, q["window"], plo)
                elif m.kind == "beta_rs":
                    v = _beta_rs(p, q["beta_window"], q["return_window"], plo)
                elif m.kind == "rs_sma":
                    v = _rs_sma(p, q["sma_window"], q["rs_window"])
                else:
                    raise ValueError(m.kind)
                out[:, col[m.key]] = v[p.take]
    out[~np.isfinite(out)] = np.nan
    return History(b.days, out, censored)


def typed_column(values: np.ndarray, value_type: str) -> np.ndarray | pd.api.extensions.ExtensionArray:
    if value_type == "int":
        mask = np.isnan(values)
        return pd.arrays.IntegerArray(np.where(mask, 0, values).astype("int64"), mask)
    return values.astype(float, copy=False)


def compute_history(series: PriceSeries, benchmarks: dict[str, PriceSeries], catalog: Catalog,
                    start: date | None = None) -> pd.DataFrame:
    """1 銘柄の全日付（start 以降）の指標。各行はその日時点で計算した値。"""
    b = prepare(series)
    benches = prepare_benchmarks(benchmarks, catalog)
    for name, bench in benches.items():
        if len(b) and bench.days[-1] < b.days[-1]:
            last, want = str(np.datetime64(int(bench.days[-1]), "D")), str(np.datetime64(int(b.days[-1]), "D"))
            raise PipelineError("benchmark_missing", f"benchmark {name} is stale: last {last} < {want}",
                                {"benchmark": name, "required": want, "last": last})
    lo = 0 if start is None else int(np.searchsorted(b.days, day_num(to_date(start)), side="left"))
    h = compute(b, benches, catalog.metrics, lo)
    data = {m.key: typed_column(h.values[lo:, i], m.value_type) for i, m in enumerate(catalog.metrics)}
    return pd.DataFrame(data, index=to_index(b.days[lo:]), columns=catalog.metric_keys)
