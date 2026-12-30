"""エンジンのテスト用の合成データ。"""
from __future__ import annotations

from datetime import date
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from stockradar.core import calendar
from stockradar.engine import api
from stockradar.prices.series import PriceSeries

HERE = Path(__file__).parent
V1 = "1d63b2856e4db1688df097c41fa9c0d9f0a2824d6c142f727309d98626db34af"
V11 = "04f32c67f984ad43776312cf34fc4ef00abb29930334fda02828e53397d234c6"
V11_FREE = "603911261d9dfb93c4dc737c25b9f3fb8c6ac9b90b79ced5062ef461a8c4d59d"
V1_FREE = "4dca11eaed323f8fb409830580a92033dd3648ce76ec59e2c2292ec14c2f7c69"
FINGERPRINTS = {"metric_set_v1.yaml": V1, "metric_set_v1_1.yaml": V11,
                "metric_set_v1_1_free.yaml": V11_FREE, "metric_set_v1_free.yaml": V1_FREE}
DAY = date(2026, 12, 29)
SET_ID = "00000000-0000-4000-8000-000000000001"


def catalog(fp: str = V11):
    return api.resolve_catalog(fp)


@lru_cache(maxsize=None)
def sessions(n: int = 520, end: date = DAY) -> tuple[date, ...]:
    return tuple(calendar.sessions(calendar.shift(end, -(n - 1)), end))


def bars(seed: int, n: int = 520, end: date = DAY, drift: float = 0.0004, price: float = 1500.0,
         index: pd.DatetimeIndex | None = None) -> pd.DataFrame:
    idx = index if index is not None else calendar.to_index(list(sessions(n, end)))
    n = len(idx)
    rng = np.random.default_rng(seed)
    close = price * np.exp(np.cumsum(rng.normal(drift, 0.015, n)))
    open_ = close * (1 + rng.normal(0, 0.006, n))
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.01, n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.01, n))
    vol = np.round(rng.lognormal(11, 0.4, n), -2)
    return pd.DataFrame({"Open": open_, "High": high, "Low": low, "Close": close, "Volume": vol}, index=idx)


def plain(code: str, df: pd.DataFrame) -> PriceSeries:
    return PriceSeries.plain(code, df)


def adjusted(code: str, raw: pd.DataFrame, splits: dict[int, float] | None = None,
             divs: dict[int, float] | None = None, upto: int | None = None) -> PriceSeries:
    """未調整の足から、位置 upto 時点までのイベントで調整した系列を作る。"""
    n = len(raw) if upto is None else upto
    v = raw.to_numpy(float)[:n].copy()
    sp, k = np.ones(n), np.ones(n)
    for i, r in (splits or {}).items():
        if i < n:
            sp[i] = r
    for i, y in (divs or {}).items():
        if i < n:
            k[i] = 1 - y

    def fut(f):
        out = np.ones(n)
        out[:-1] = np.cumprod(f[:0:-1])[::-1]
        return out

    ss = fut(sp)
    scale = ss / fut(k)
    v[:, :4] /= scale[:, None]
    v[:, 4] *= ss
    df = pd.DataFrame(v, index=raw.index[:n], columns=raw.columns)
    return PriceSeries(code, df, scale, ss, df.index[-1].date())


def universe(k: int = 4, n: int = 520, end: date = DAY):
    series = {str(1300 + i): plain(str(1300 + i), bars(i, n, end)) for i in range(k)}
    benches = {"topix": plain("topix", bars(900, n, end)), "nikkei": plain("nikkei", bars(901, n, end))}
    names = {c: f"銘柄{c}" for c in series}
    return series, benches, names
