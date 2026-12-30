"""複数日の再生成で使い回す、事前計算済みの履歴。

計算対象と結果は渡された系列だけで決まる。事前計算は、渡された系列と完全に一致するときだけ使うキャッシュ。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date

import numpy as np

from stockradar.core import calendar
from stockradar.core.outcome import PipelineError
from stockradar.engine.catalog import Catalog
from stockradar.engine.compute import Bars, History, compute, day_num, prepare, prepare_benchmarks, to_date
from stockradar.prices.series import OHLCV, PriceSeries
from stockradar.storage.web_asof_bundle import AXIS_LEN
from stockradar.utils.candle_descriptor import CandleFeatures


def _content(b: Bars) -> np.ndarray:
    """四本値・出来高・調整係数。"""
    n = len(b)
    cols = [b.frame[c].to_numpy(dtype=float) if c in b.frame.columns else np.full(n, np.nan) for c in OHLCV]
    return np.column_stack([*cols, b.scale, b.split_scale]) if n else np.empty((0, len(OHLCV) + 2))


def _same(b: Bars, cached: np.ndarray, g: Bars, day: int) -> bool:
    """day までの内容が完全に一致するか。"""
    n = b.upto(day)
    if n != g.upto(day):
        return False
    if n == 0:
        return True
    if b.frame is g.frame and b.scale is g.scale and b.split_scale is g.split_scale:
        return True
    return bool(np.array_equal(b.days[:n], g.days[:n])
                and np.array_equal(cached[:n], _content(g.head(n)), equal_nan=True))


class CachedSeries:
    """1 銘柄の、ある尺度での系列と計算結果。"""

    def __init__(self, bars: Bars, owner: "PrecomputedHistory"):
        self.bars = bars
        self.content = _content(bars)
        self._owner = owner
        self._hist: History | None = None
        self._candles: CandleFeatures | None = None

    def history(self) -> History:
        if self._hist is None:
            o = self._owner
            lo = 0 if o.start is None else int(np.searchsorted(self.bars.days, o.start, side="left"))
            self._hist = compute(self.bars, o.benchmarks, o.catalog.metrics, lo)
        return self._hist

    def candle(self, pos: int) -> tuple[str, str]:
        if self._candles is None:
            self._candles = CandleFeatures(self.bars.frame, self.bars.scale)
        return self._candles.describe([pos])[0]


class PrecomputedHistory:
    """銘柄ごとに全期間を 1 回だけ計算して保持する。

    権利イベントで尺度が変わる銘柄は、イベント前の尺度の系列を variants として併せて持てる。
    一致する系列がなければ利用側がその場で計算する。
    """

    def __init__(self, series: dict[str, PriceSeries], benchmarks: dict[str, PriceSeries],
                 catalog: Catalog, start: date | None = None, *, eager: bool = True,
                 variants: Iterable[tuple[str, PriceSeries]] = ()):
        self.catalog = catalog
        self.start = None if start is None else day_num(to_date(start))
        self.benchmarks = prepare_benchmarks(benchmarks, catalog)
        self._bench_content = {k: _content(b) for k, b in self.benchmarks.items()}
        self._entries: dict[str, list[CachedSeries]] = {}
        for code, s in sorted(series.items()):
            e = CachedSeries(prepare(s), self)
            self._entries[str(code)] = [e]
            if eager:
                e.history()
        for code, s in variants:  # 使うときに計算する
            self._entries.setdefault(str(code), []).append(CachedSeries(prepare(s), self))
        self.hits = self.misses = 0

    def usable(self, catalog: Catalog, first_day: int, last_day: int, benches: Mapping[str, Bars]) -> bool:
        """この範囲と、この日のベンチマークに使えるか。"""
        if catalog.fingerprint != self.catalog.fingerprint:
            raise PipelineError("catalog_mismatch", "precomputed history uses another catalog")
        if self.start is not None and first_day < self.start:
            return False
        for name, b in self.benchmarks.items():
            g = benches[name]
            if not b.has(last_day) or not _same(b, self._bench_content[name], g, last_day):
                return False
        return True

    def lookup(self, code: str, given: Bars, day: int) -> CachedSeries | None:
        for e in self._entries.get(str(code), ()):
            if _same(e.bars, e.content, given, day):
                self.hits += 1
                return e
        self.misses += 1
        return None


def precompute_history(series: dict[str, PriceSeries], benchmarks: dict[str, PriceSeries],
                       catalog: Catalog, start: date | None = None, *,
                       variants: Iterable[tuple[str, PriceSeries]] = ()) -> PrecomputedHistory:
    """start（最初の再生成日）以降に使う履歴を事前計算する。

    start の日のバンドルが使う 60 営業日分も自動で含める。
    compute_daily / build_bundle_parts に precomputed= で渡す。
    """
    if start is not None:
        try:
            start = calendar.shift(to_date(start), -(AXIS_LEN - 1))
        except ValueError:
            start = None
    return PrecomputedHistory(series, benchmarks, catalog, start, variants=variants)
