"""月・日付・銘柄コードの共通処理。"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any

from stockradar.core import calendar as cal
from stockradar.core.outcome import Outcome, PipelineError

CODE_RE = re.compile(r"[0-9][0-9A-Z]{3}")
SLOT_RE = re.compile(r"(\d{4})-(0[1-9]|1[0-2])")


def parse_day(value: Any, what: str = "date") -> date:
    """date / datetime / 'YYYY-MM-DD' を date にする。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        try:
            return date.fromisoformat(value.strip())
        except ValueError as e:
            raise PipelineError("invalid_request", f"invalid {what}: {value!r}") from e
    raise PipelineError("invalid_request", f"invalid {what}: {value!r}")


def parse_month(value: Any) -> date:
    """date / 'YYYY-MM' / 'YYYY-MM-DD' をその月の 1 日にする。"""
    if isinstance(value, str) and SLOT_RE.fullmatch(value.strip()):
        return date.fromisoformat(value.strip() + "-01")
    return parse_day(value, "month").replace(day=1)


def slot_of(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def month_of_slot(slot: str) -> date:
    if not isinstance(slot, str) or not SLOT_RE.fullmatch(slot):
        raise PipelineError("input_invalid", f"invalid monthly slot: {slot!r}")
    return date.fromisoformat(slot + "-01")


def add_months(d: date, n: int) -> date:
    i = d.year * 12 + d.month - 1 + n
    return date(i // 12, i % 12 + 1, 1)


def months_between(a: date, b: date) -> int:
    return (b.year - a.year) * 12 + b.month - a.month


def month_end(d: date) -> date:
    return add_months(d, 1) - timedelta(days=1)


def check_calendar(d: date) -> None:
    try:
        cal.is_session(d)
        cal.prev_session(d.replace(day=1))
    except ValueError as e:
        raise PipelineError("invalid_request", str(e)) from e


def exceeds(count: int, base: int, ratio: float) -> bool:
    """count / base が ratio を超えるか。浮動小数の誤差で境界を誤らない。"""
    if base <= 0:
        return count > 0
    return count > ratio * base + 1e-9


def error_outcome(e: PipelineError) -> Outcome:
    return Outcome.of([e.code], **{"error": e.detail, **e.data})
