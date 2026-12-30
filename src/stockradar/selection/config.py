"""config/universe.yaml の読込と検証。"""
from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import date
from typing import Any
from urllib.parse import urlsplit

from stockradar.core import calendar as cal
from stockradar.core.outcome import PipelineError
from stockradar.core.settings import load_config
from stockradar.selection.common import parse_day

# 明示解除の上限。設定では延ばせない。
MAX_OVERRIDE_SESSIONS = 10


@dataclass(frozen=True)
class SelectionConfig:
    min_history_bars: int
    fetch_min_bars: int
    turnover_window: int
    enter_turnover_yen: float
    exit_turnover_yen: float
    max_carry_months: int
    fetch_retries: int
    retry_max_ratio: float


@dataclass(frozen=True)
class GateConfig:
    max_fetch_failure_ratio: float
    max_net_change_ratio: float
    max_gross_churn_ratio: float
    max_persistent_exempt_ratio: float
    max_no_data_ratio: float


@dataclass(frozen=True)
class ListingConfig:
    page_url: str
    max_age_months: int
    publish_session: int


@dataclass(frozen=True)
class HttpConfig:
    allowed_hosts: tuple[str, ...]
    timeout_sec: float
    retries: int
    backoff_sec: float


@dataclass(frozen=True)
class DelistedConfig:
    page_url: str
    max_stale_sessions: int
    max_removal_ratio: float
    rollover_grace_days: int
    acknowledged_removals: tuple[str, ...]


@dataclass(frozen=True)
class Override:
    start: date
    end: date
    reason: str


@dataclass(frozen=True)
class FreshnessConfig:
    grace_sessions: int
    override: Override | None


@dataclass(frozen=True)
class UniverseConfig:
    selection: SelectionConfig
    gates: GateConfig
    listing: ListingConfig
    http: HttpConfig
    delisted: DelistedConfig
    freshness: FreshnessConfig


def _bad(msg: str) -> PipelineError:
    return PipelineError("preflight_failed", f"config/universe.yaml: {msg}")


def _num(v: Any, name: str, *, integer: bool = False, lo: float = 0, hi: float | None = None) -> Any:
    ok = isinstance(v, int) if integer else isinstance(v, (int, float))
    if isinstance(v, bool) or not ok or v != v or v < lo or (hi is not None and v > hi):
        raise _bad(f"invalid {name}: {v!r}")
    return v


def _strs(v: Any, name: str) -> tuple[str, ...]:
    if not isinstance(v, (list, tuple)) or not all(isinstance(x, str) and x for x in v):
        raise _bad(f"invalid {name}: {v!r}")
    return tuple(v)


def _url(v: Any, hosts: tuple[str, ...], name: str) -> str:
    p = urlsplit(v) if isinstance(v, str) else None
    if p is None or p.scheme != "https" or p.netloc not in hosts:
        raise _bad(f"{name} must be https on an allowed host: {v!r}")
    return str(v)


def _section(raw: Mapping[str, Any], name: str, cls: type) -> dict[str, Any]:
    sec = raw.get(name)
    if not isinstance(sec, Mapping):
        raise _bad(f"missing section {name}")
    want = {f.name for f in fields(cls)}
    if set(sec) != want:
        raise _bad(f"{name}: missing={sorted(want - set(sec))} unknown={sorted(set(sec) - want)}")
    return dict(sec)


def parse_override(raw: Any) -> Override | None:
    if raw is None or isinstance(raw, Override):
        ov = raw
    else:
        if not isinstance(raw, Mapping) or set(raw) != {"start", "end", "reason"}:
            raise _bad("override requires start, end, reason")
        try:
            ov = Override(parse_day(raw["start"], "override.start"), parse_day(raw["end"], "override.end"),
                          str(raw["reason"] or "").strip())
        except PipelineError as e:
            raise _bad(e.detail) from e
    if ov is None:
        return None
    if not ov.reason:
        raise _bad("override.reason is required")
    if ov.end < ov.start:
        raise _bad("override.end is before override.start")
    try:
        n = len(cal.sessions(ov.start, ov.end))
    except ValueError as e:
        raise _bad(str(e)) from e
    if not 1 <= n <= MAX_OVERRIDE_SESSIONS:
        raise _bad(f"override spans {n} sessions (allowed 1..{MAX_OVERRIDE_SESSIONS})")
    return ov


def parse_config(raw: Mapping[str, Any]) -> UniverseConfig:
    if set(raw) != {f.name for f in fields(UniverseConfig)}:
        raise _bad(f"unexpected top-level keys: {sorted(raw)}")

    s = _section(raw, "selection", SelectionConfig)
    sel = SelectionConfig(
        min_history_bars=_num(s["min_history_bars"], "min_history_bars", integer=True, lo=1),
        fetch_min_bars=_num(s["fetch_min_bars"], "fetch_min_bars", integer=True, lo=1),
        turnover_window=_num(s["turnover_window"], "turnover_window", integer=True, lo=1),
        enter_turnover_yen=float(_num(s["enter_turnover_yen"], "enter_turnover_yen", lo=1)),
        exit_turnover_yen=float(_num(s["exit_turnover_yen"], "exit_turnover_yen", lo=1)),
        max_carry_months=_num(s["max_carry_months"], "max_carry_months", integer=True),
        fetch_retries=_num(s["fetch_retries"], "fetch_retries", integer=True, hi=5),
        retry_max_ratio=float(_num(s["retry_max_ratio"], "retry_max_ratio", hi=1)),
    )
    if sel.exit_turnover_yen > sel.enter_turnover_yen:
        raise _bad("exit_turnover_yen exceeds enter_turnover_yen")
    if not sel.turnover_window <= sel.min_history_bars <= sel.fetch_min_bars:
        raise _bad("require turnover_window <= min_history_bars <= fetch_min_bars")

    g = _section(raw, "gates", GateConfig)
    gates = GateConfig(**{k: float(_num(v, k, hi=1)) for k, v in g.items()})

    h = _section(raw, "http", HttpConfig)
    http = HttpConfig(_strs(h["allowed_hosts"], "allowed_hosts"),
                      float(_num(h["timeout_sec"], "timeout_sec", lo=1)),
                      _num(h["retries"], "retries", integer=True, hi=5),
                      float(_num(h["backoff_sec"], "backoff_sec")))

    li = _section(raw, "listing", ListingConfig)
    listing = ListingConfig(_url(li["page_url"], http.allowed_hosts, "listing.page_url"),
                            _num(li["max_age_months"], "max_age_months", integer=True, lo=1),
                            _num(li["publish_session"], "publish_session", integer=True, lo=1, hi=15))

    d = _section(raw, "delisted", DelistedConfig)
    delisted = DelistedConfig(_url(d["page_url"], http.allowed_hosts, "delisted.page_url"),
                              _num(d["max_stale_sessions"], "max_stale_sessions", integer=True),
                              float(_num(d["max_removal_ratio"], "max_removal_ratio", hi=1)),
                              _num(d["rollover_grace_days"], "rollover_grace_days", integer=True, hi=366),
                              _strs(d["acknowledged_removals"], "acknowledged_removals"))

    f = _section(raw, "freshness", FreshnessConfig)
    fresh = FreshnessConfig(_num(f["grace_sessions"], "grace_sessions", integer=True),
                            parse_override(f["override"]))
    return UniverseConfig(sel, gates, listing, http, delisted, fresh)


def load_universe_config(overrides: UniverseConfig | Mapping[str, Any] | None = None) -> UniverseConfig:
    """設定を読む。辞書を渡すと節ごとに上書きする（テスト用）。"""
    if isinstance(overrides, UniverseConfig):
        return overrides
    try:
        raw = copy.deepcopy(load_config("universe.yaml"))
    except (OSError, ValueError) as e:
        raise PipelineError("preflight_failed", f"cannot read config/universe.yaml: {e}") from e
    for name, sec in (overrides or {}).items():
        if name not in raw or not isinstance(sec, Mapping):
            raise _bad(f"unknown section {name}")
        raw[name].update(sec)
    return parse_config(raw)
