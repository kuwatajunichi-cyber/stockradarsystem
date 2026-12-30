"""計算側へ渡す価格系列の型。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd

OHLC = ("Open", "High", "Low", "Close")
OHLCV = (*OHLC, "Volume")
POLICY_SPLIT_AND_DIVIDEND = "split_and_dividend"
POLICY_SPLIT_ONLY = "split_only"


@dataclass(frozen=True)
class PriceSeries:
    """asof 以前のイベントだけで調整した 1 銘柄の系列。

    bars: DatetimeIndex（tz なし・昇順・一意）、列 Open/High/Low/Close/Volume（float）。
          asof 時点の尺度。最終足の尺度は未調整と一致する。
    scale: 各足 t について「t 時点の尺度 = bars の価格 × scale[t]」。
           出来高は bars の出来高 ÷ split_scale[t]。最終足は 1.0。
    split_scale: scale のうち分割由来の成分。
    """

    code: str
    bars: pd.DataFrame
    scale: np.ndarray
    split_scale: np.ndarray
    asof: date
    policy: str = POLICY_SPLIT_AND_DIVIDEND
    legacy_adjusted: bool = False

    @classmethod
    def plain(cls, code: str, bars: pd.DataFrame, asof: date | None = None, legacy: bool = False) -> "PriceSeries":
        ones = np.ones(len(bars))
        day = asof or (bars.index[-1].date() if len(bars) else date.min)
        return cls(code, bars, ones, ones, day, legacy_adjusted=legacy)

    def at(self, day: date) -> "PriceSeries":
        """day 時点の尺度に直した系列。"""
        n = int(self.bars.index.searchsorted(pd.Timestamp(day), side="right"))
        if n == 0:
            return PriceSeries(self.code, self.bars.iloc[:0], self.scale[:0], self.split_scale[:0], day,
                               self.policy, self.legacy_adjusted)
        k, s = float(self.scale[n - 1]), float(self.split_scale[n - 1])
        bars = self.bars.iloc[:n].copy()
        if k != 1.0:
            bars[list(OHLC)] = bars[list(OHLC)] * k
        if s != 1.0:
            bars["Volume"] = bars["Volume"] / s
        return PriceSeries(self.code, bars, self.scale[:n] / k, self.split_scale[:n] / s, day,
                           self.policy, self.legacy_adjusted)

    def turnover_at_each_day(self) -> np.ndarray:
        """各日 t の、t 時点の尺度での売買代金。"""
        return (self.bars["Close"].to_numpy() * self.scale) * (self.bars["Volume"].to_numpy() / self.split_scale)
