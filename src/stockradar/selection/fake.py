"""テスト用の価格取得。stockradar.prices.api に依存しない。"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

import pandas as pd

from stockradar.core import calendar as cal
from stockradar.prices.series import PriceSeries


@dataclass(frozen=True)
class FakeUniverseResult:
    status: str
    series: PriceSeries | None
    detail: str = ""


class FakeUniverseFetch:
    """values: コード -> 1 日の売買代金、(売買代金, 本数)、または None（取得失敗）。本数 0 は履歴なし。"""

    def __init__(self, values: Mapping[str, float | tuple[float, int] | None], bars: int = 300):
        self.values = dict(values)
        self.bars = bars
        self.calls: list[tuple[list[str], date]] = []
        self._cache: dict[tuple[float, int, date], pd.DataFrame] = {}

    def _frame(self, turnover: float, n: int, asof: date) -> pd.DataFrame:
        key = (turnover, n, asof)
        if key not in self._cache:
            idx = cal.to_index(cal.sessions(cal.shift(asof, -(n - 1)), asof))
            self._cache[key] = pd.DataFrame({"Open": 100.0, "High": 100.0, "Low": 100.0, "Close": 100.0,
                                             "Volume": turnover / 100.0}, index=idx)
        return self._cache[key]

    def __call__(self, codes: list[str], asof: date, provider: object = None,
                 min_bars: int = 300) -> dict[str, FakeUniverseResult]:
        self.calls.append((list(codes), asof))
        out = {}
        for c in codes:
            v = self.values.get(c)
            if v is None:
                out[c] = FakeUniverseResult("error", None, "fake_error")
                continue
            t, n = v if isinstance(v, tuple) else (v, self.bars)
            if n == 0:
                empty = pd.DataFrame({k: pd.Series(dtype=float) for k in ("Open", "High", "Low", "Close", "Volume")},
                                     index=pd.DatetimeIndex([]))
                out[c] = FakeUniverseResult("ok", PriceSeries.plain(c, empty, asof), "no_data")
                continue
            out[c] = FakeUniverseResult("ok", PriceSeries.plain(c, self._frame(float(t), n, asof), asof))
        return out
