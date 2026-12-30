"""価格ストアの設定と日付・営業日の補助。"""
from __future__ import annotations

import copy
import re
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any

import numpy as np
import pandas as pd

from stockradar.core import calendar as cal
from stockradar.core.outcome import PipelineError
from stockradar.core.settings import load_config

EPOCH = date(1970, 1, 1)
_SECTIONS = ("history", "ingest", "prelisting", "gate", "quarantine", "exclusion", "split_delay",
             "benchmark", "legacy", "universe", "provider")


def to_date(v: Any) -> date:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, np.datetime64):
        return from_day(int(v.astype("datetime64[D]").astype(np.int64)))
    return date.fromisoformat(str(v)[:10])


def to_day(v: Any) -> int:
    return (to_date(v) - EPOCH).days


def from_day(d: int) -> date:
    return EPOCH + timedelta(days=int(d))


def iso(d: int) -> str:
    return from_day(d).isoformat()


def index_to_days(idx: pd.Index) -> np.ndarray:
    ix = pd.DatetimeIndex(idx)
    if ix.tz is not None:
        ix = ix.tz_localize(None)
    return ix.to_numpy().astype("datetime64[D]").astype(np.int32)


def days_to_index(days: np.ndarray) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(np.asarray(days, dtype="datetime64[D]").astype("datetime64[ns]"), name="Date")


@lru_cache(maxsize=1)
def session_days() -> np.ndarray:
    """カレンダー全期間の営業日（epoch 日数）。"""
    first = date(2015, 1, 1)
    probe = date(2016, 1, 1)
    last = probe + timedelta(days=cal.remaining_days(probe))
    return np.array([to_day(d) for d in cal.sessions(first, last)], dtype=np.int32)


def session_pos(day: int) -> int:
    """day 以前で最後の営業日の位置。"""
    return int(np.searchsorted(session_days(), day, side="right")) - 1


def elapsed(a: int, b: int) -> int:
    """a < x <= b の営業日数。"""
    return session_pos(b) - session_pos(a)


def shift_day(day: int, n: int) -> int:
    s = session_days()
    i = session_pos(day) + n
    return int(s[min(max(i, 0), len(s) - 1)])


def is_session_day(days: np.ndarray) -> np.ndarray:
    s = session_days()
    i = np.minimum(np.searchsorted(s, days), len(s) - 1)
    return s[i] == days


_BARE = re.compile(r"^[0-9][0-9A-Z]{3,4}$")


def norm_code(code: Any) -> str:
    """'7203.T' -> '7203'。指数記号などはそのまま。"""
    c = str(code).strip().upper()
    if c.endswith(".T") and _BARE.match(c[:-2]):
        return c[:-2]
    return c


def to_symbol(code: str) -> str:
    c = str(code).strip().upper()
    return c + ".T" if _BARE.match(c) else c


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_settings(override: dict | None = None) -> dict[str, Any]:
    """config/price_store.yaml を読む。override は部分上書き（テスト用）。"""
    try:
        cfg = load_config("price_store.yaml")
    except (OSError, ValueError) as e:
        raise PipelineError("preflight_failed", f"price_store.yaml: {e}") from e
    cfg = _merge(cfg, override or {})
    missing = [s for s in _SECTIONS if not isinstance(cfg.get(s), dict)]
    if missing:
        raise PipelineError("preflight_failed", f"price_store.yaml missing sections: {missing}")
    m = cfg["ingest"].get("settle_minutes")
    if not isinstance(m, int) or isinstance(m, bool) or not 0 <= m <= 480:
        raise PipelineError("preflight_failed", f"ingest.settle_minutes invalid: {m!r}")
    lo = cfg["ingest"].get("min_split_ratio")
    if not isinstance(lo, (int, float)) or isinstance(lo, bool) or not 0 <= lo < 1:
        raise PipelineError("preflight_failed", f"ingest.min_split_ratio invalid: {lo!r}")
    ex = cfg["exclusion"]
    if not 0 < ex["degraded_from"] < ex["fail_from"]:
        raise PipelineError("preflight_failed", "exclusion thresholds invalid")
    return cfg


def settle_minutes(config: dict | None = None) -> int:
    return int(load_settings(config)["ingest"]["settle_minutes"])


def settled_session(now: datetime, config: dict | None = None) -> date:
    """now の時点で取り込んでよい最後の営業日。"""
    margin = settle_minutes(config)
    try:
        return cal.settled_session(now, margin)
    except (TypeError, ValueError) as e:
        raise PipelineError("invalid_request", str(e)) from e


def clock(now: Any, cfg: dict) -> tuple[int, int]:
    """(観測日, 取込上限日)。観測日は JST の暦日、上限日は確定済みの最後の営業日。"""
    try:
        limit = cal.settled_session(now, int(cfg["ingest"]["settle_minutes"]))
    except (TypeError, ValueError) as e:
        raise PipelineError("invalid_request", str(e)) from e
    return to_day(cal.today_jst(now)), to_day(limit)


@lru_cache(maxsize=1)
def limit_table() -> tuple[np.ndarray, np.ndarray]:
    try:
        rows = load_config("jpx_limit_table.yaml")["table"]
        th = np.array([float(r["threshold"]) for r in rows])
        lr = np.array([float(r["limit_range"]) for r in rows])
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise PipelineError("preflight_failed", f"jpx_limit_table.yaml: {e}") from e
    if len(th) == 0 or np.any(np.diff(th) <= 0):
        raise PipelineError("preflight_failed", "jpx_limit_table.yaml: thresholds must ascend")
    return th, lr


def limit_range(price: np.ndarray) -> np.ndarray:
    th, lr = limit_table()
    return lr[np.minimum(np.searchsorted(th, price, side="right"), len(lr) - 1)]
