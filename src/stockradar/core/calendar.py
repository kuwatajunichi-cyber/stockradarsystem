"""東証営業日カレンダーの唯一の入口。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from typing import Any

import pandas as pd

JST = timezone(timedelta(hours=9))


@lru_cache(maxsize=1)
def _cal() -> Any:
    from exchange_calendars import get_calendar

    return get_calendar("XTKS", start="2015-01-01")


@lru_cache(maxsize=1)
def _sessions() -> tuple[date, ...]:
    return tuple(ts.date() for ts in _cal().sessions)


@lru_cache(maxsize=1)
def _index() -> dict[date, int]:
    return {d: i for i, d in enumerate(_sessions())}


def _check(d: date) -> None:
    if d < date(2015, 1, 1) or d > _cal().last_session.date():
        raise ValueError(f"date outside calendar range: {d}")


def today_jst(now: datetime | None = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(JST).date()


@lru_cache(maxsize=1)
def _closes() -> tuple[datetime, ...]:
    return tuple(ts.to_pydatetime().astimezone(JST) for ts in _cal().closes)


def require_aware(now: Any) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError(f"timezone-aware datetime required: {now!r}")
    return now


def session_close(d: date) -> datetime:
    """d の取引終了時刻（JST）。"""
    if not is_session(d):
        raise ValueError(f"{d} is not a trading session")
    return _closes()[_index()[d]]


def settle_time(d: date, margin_minutes: int) -> datetime:
    """d の日足が確定したとみなす時刻。"""
    return session_close(d) + timedelta(minutes=margin_minutes)


def settled_session(now: datetime, margin_minutes: int) -> date:
    """now の時点で日足が確定している最後の営業日。"""
    today = require_aware(now).astimezone(JST).date()
    i = _pos_on_or_before(today)
    d = _sessions()[i]
    if now >= settle_time(d, margin_minutes):
        return d
    if i == 0:
        raise ValueError(f"no settled session before {now}")
    return _sessions()[i - 1]


def is_session(d: date) -> bool:
    _check(d)
    return d in _index()


def sessions(start: date, end: date) -> list[date]:
    """start 以上 end 以下の営業日。"""
    _check(start)
    _check(end)
    return [d for d in _sessions() if start <= d <= end]


def _pos_on_or_before(d: date) -> int:
    import bisect

    _check(d)
    i = bisect.bisect_right(_sessions(), d) - 1
    if i < 0:
        raise ValueError(f"no session on or before {d}")
    return i


def on_or_before(d: date) -> date:
    return _sessions()[_pos_on_or_before(d)]


def shift(d: date, n: int) -> date:
    """d（休場日なら直前の営業日）から n 営業日ずらす。"""
    i = _pos_on_or_before(d) + n
    s = _sessions()
    if not 0 <= i < len(s):
        raise ValueError(f"shift out of calendar range: {d} {n}")
    return s[i]


def prev_session(d: date) -> date:
    return on_or_before(d - timedelta(days=1))


def next_session(d: date) -> date:
    return shift(d, 1)


def sessions_between(a: date, b: date) -> int:
    """a < x <= b の営業日数（a > b なら負）。"""
    return _pos_on_or_before(b) - _pos_on_or_before(a)


def last_session_of_month(year: int, month: int) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    end = nxt - timedelta(days=1)
    last = _sessions()[-1]
    if end > last and (last.year, last.month) == (year, month):
        end = last
    return on_or_before(end)


def last_session_of_prev_month(d: date) -> date:
    return on_or_before(d.replace(day=1) - timedelta(days=1))


def nth_session_of_month(d: date) -> int:
    """d がその月の何営業日目か（月初からの経過営業日数、d を含む）。"""
    return len(sessions(d.replace(day=1), d))


def is_ex_rights_day(d: date) -> bool:
    """月末の 1 営業日前（権利落ち日）。"""
    return is_session(d) and shift(last_session_of_month(d.year, d.month), -1) == d


def remaining_days(today: date) -> int:
    return (_sessions()[-1] - today).days


def to_index(days: list[date]) -> pd.DatetimeIndex:
    return pd.DatetimeIndex([pd.Timestamp(d) for d in days])
