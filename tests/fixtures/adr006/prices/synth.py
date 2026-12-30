"""価格ストアのテスト用の合成データ。"""
from __future__ import annotations

import json
from datetime import date, datetime, time
from pathlib import Path

import numpy as np
import pandas as pd

from stockradar.core import calendar as cal
from stockradar.prices import api
from stockradar.prices.provider import hide_actions

HERE = Path(__file__).parent
START = date(2026, 5, 1)
DAYS = cal.sessions(START, date(2026, 12, 30))
CFG = {"history": {"initial_start": START.isoformat()}, "ingest": {"rotation_days": 0}}


def cfg(**sections) -> dict:
    out = {k: dict(v) for k, v in CFG.items()}
    for k, v in sections.items():
        out[k] = {**out.get(k, {}), **v}
    return out


def bars(n: int = 80, price: float = 2000.0, *, start: int = 0, days: list[date] | None = None,
         vol: float = 10000.0) -> pd.DataFrame:
    """小さな上下動だけの未調整 OHLCV。"""
    ds = days if days is not None else DAYS[start:start + n]
    c = np.round(price * (1 + 0.004 * np.sin(np.arange(len(ds)))), 1)
    return frame(ds, c, vol)


def frame(ds, c, vol: float = 10000.0) -> pd.DataFrame:
    c = np.asarray(c, dtype=float)
    return pd.DataFrame({"Open": c, "High": c, "Low": c, "Close": c, "Volume": float(vol)},
                        index=pd.DatetimeIndex(pd.to_datetime(list(ds)), name="Date"))


def jump(df: pd.DataFrame, i: int, k: float) -> pd.DataFrame:
    """i 本目以降の価格を k 倍する。"""
    out = df.copy()
    out.iloc[i:, :4] = np.round(out.iloc[i:, :4].to_numpy() * k, 2)
    return out


def split(df: pd.DataFrame, i: int, k: float) -> pd.DataFrame:
    out = jump(df, i, 1 / k)
    out.iloc[i:, 4] = out.iloc[i:, 4].to_numpy() * k
    return out


def provider(raw, actions=None, now=None, **kw) -> api.FakeProvider:
    return api.FakeProvider.from_raw(raw, actions, now=now, **kw)


def hide(p: api.FakeProvider, code: str, day: date, kind: str = "split") -> pd.DataFrame:
    """イベントを隠し、元の応答を返す。"""
    full = p.data[code + ".T"]
    p.set(code, hide_actions(full, [(day, kind)]))
    return full


def evening(day: date) -> datetime:
    """その日の日足が確定した後の時刻。"""
    return datetime.combine(day, time(18), cal.JST)


def update(store, codes, day, p, **kw):
    p.now = kw.pop("today", day)
    kw.setdefault("now", evening(p.now))
    kw.setdefault("config", CFG)
    kw.setdefault("overrides", [])
    kw.setdefault("sleep", lambda _s: None)
    return api.update_prices(store, list(codes), day, p, **kw)


def build(codes, p, day, **kw):
    p.now = day
    kw.setdefault("config", CFG)
    kw.setdefault("overrides", [])
    return api.build_initial(list(codes), p, now=kw.pop('now', evening(day)), sleep=lambda _s: None, **kw)


def walk(store, codes, p, a: int, b: int, **kw):
    """DAYS[a..b] を順に更新し、最後の結果を返す。"""
    r = None
    for i in range(a, b + 1):
        r = update(store, codes, DAYS[i], p, **kw)
        store = r.store
    return r


def close(store, code, day) -> pd.Series:
    return store.load_series([code], day)[code].bars["Close"]


def splits78() -> list[dict]:
    d = json.loads((HERE / "splits78.json").read_text(encoding="utf-8"))
    return [dict(zip(d["columns"], r)) for r in d["rows"]]
