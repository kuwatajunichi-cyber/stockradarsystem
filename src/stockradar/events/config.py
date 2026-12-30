"""config/events.yaml と config/event_cause_daily.yaml の読込と検査。"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import date, datetime, time, timedelta
from typing import Any

from stockradar.core.outcome import PipelineError
from stockradar.core.settings import load_config
from stockradar.event_causes.scoring import ScoreWeights
from stockradar.events.model import FetchRequest, norm_code

TOP_N = 3
MODES = ("auto", "direct", "import")
# robots.txt 由来の下限。設定で下回れない。
MIN_INTERVAL = {"kabutan": 3.0, "tdnet": 0.5}
_BROWSER_UA = re.compile(r"mozilla|chrome|safari|applewebkit|gecko|firefox|edg/", re.I)


def _fail(detail: str) -> PipelineError:
    return PipelineError("preflight_failed", f"events config: {detail}")


@dataclass(frozen=True)
class HttpConfig:
    user_agent: str = "StockRadar/1.0"
    timeout_seconds: float = 20
    max_retries: int = 2
    backoff_base_seconds: float = 2
    backoff_max_seconds: float = 30
    retry_after_max_seconds: float = 60
    circuit_breaker_failures: int = 3
    budget_seconds: float = 1200
    max_response_bytes: int = 5_000_000


@dataclass(frozen=True)
class SourceConfig:
    name: str
    enabled: bool = True
    mode: str = "auto"
    base_url: str = ""
    min_interval_seconds: float = 1.0
    budget_seconds: float = 600
    availability_days: int = 30
    max_pages_per_day: int = 100
    max_events_per_day: int = 10000
    page_size: int = 50
    max_pages_per_code: int = 10
    archive_after_days: int = 7
    exclude_categories: tuple[str, ...] = ()

    def earliest(self, today: date) -> date:
        return today - timedelta(days=self.availability_days)


@dataclass(frozen=True)
class ScoringConfig:
    rules: dict[str, Any]
    weights: ScoreWeights
    mode: str = "v2"
    decision_threshold: float = 0.58
    a_threshold: float = 0.72
    aliases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class EventsConfig:
    scoring: ScoringConfig
    sources: Mapping[str, SourceConfig]
    lookback_days: int = 20
    cutoff: str = "15:30"
    http: HttpConfig = field(default_factory=HttpConfig)
    retention_days: int = 45
    cache_max_bytes: int = 8_000_000
    regeneration_max_requests: int = 600
    import_dir: str = ""
    import_max_bytes: int = 50_000_000

    def request(self, codes: tuple[str, ...], run_date: date, today: date, *,
                require_full_window: bool = False) -> FetchRequest:
        hh, mm = (int(x) for x in self.cutoff.split(":"))
        return FetchRequest(codes, run_date - timedelta(days=self.lookback_days), run_date,
                            datetime.combine(run_date, time(hh, mm)), today, require_full_window)

    def excluded(self, source: str) -> frozenset[str]:
        s = self.sources.get(source)
        return frozenset(s.exclude_categories) if s else frozenset()


def _build(cls: Any, raw: Mapping[str, Any], where: str, **fixed: Any) -> Any:
    known = {f.name: f for f in fields(cls)}
    kwargs = dict(fixed)
    for k, v in raw.items():
        if k not in known or k in fixed:
            raise _fail(f"unknown key {where}.{k}")
        default = known[k].default
        if isinstance(default, bool):
            ok = isinstance(v, bool)
        elif isinstance(default, (int, float)):
            ok = isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0
        elif isinstance(default, tuple):
            ok = isinstance(v, list)
            v = tuple(str(x) for x in v) if ok else v
        else:
            ok = isinstance(v, str)
        if not ok:
            raise _fail(f"invalid value for {where}.{k}")
        kwargs[k] = v
    return cls(**kwargs)


def _int(raw: Mapping[str, Any], key: str, default: int, minimum: int = 1) -> int:
    v = raw.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int) or v < minimum:
        raise _fail(f"{key} must be an integer >= {minimum}")
    return v


def _scoring(raw: Mapping[str, Any], aliases_raw: Mapping[str, Any] | None) -> ScoringConfig:
    rules = raw.get("selection_rules")
    if not isinstance(rules, dict) or not isinstance(rules.get("any_of"), list) or not rules["any_of"]:
        raise _fail("selection_rules.any_of is required")
    for r in rules["any_of"]:
        if not isinstance(r, dict) or r.get("type") not in ("z_turnover_gt", "z_turnover_lt",
                                                            "candle_labels_contains_any"):
            raise _fail(f"unsupported selection rule {r!r}")
    if raw.get("scoring_mode") != "v2":
        raise _fail("scoring_mode must be v2")
    w = raw.get("weights_v2")
    names = {f.name for f in fields(ScoreWeights)}
    if not isinstance(w, dict) or not w or not set(w) <= names:
        raise _fail("weights_v2 is required")
    if (raw.get("outputs") or {}).get("top_n", TOP_N) != TOP_N:
        raise _fail(f"outputs.top_n must be {TOP_N}")
    if aliases_raw is None:
        aliases_raw = load_config(str(raw.get("name_aliases") or "kabutan_name_aliases.yaml"))
    aliases: dict[str, tuple[str, ...]] = {}
    for code, vals in (aliases_raw.get("aliases_by_code") or {}).items():
        items = vals if isinstance(vals, list) else [vals]
        aliases[norm_code(code)] = tuple(str(x).strip() for x in items if str(x).strip())
    try:
        weights = ScoreWeights(**{**{n: 0.0 for n in names}, **{k: float(v) for k, v in w.items()}})
        return ScoringConfig(rules, weights, "v2", float(raw["decision_threshold"]), float(raw["a_threshold"]),
                             aliases)
    except (KeyError, TypeError, ValueError) as e:
        raise _fail(f"invalid scoring settings: {e}") from e


def load_events_config(raw: Mapping[str, Any] | None = None, scoring_raw: Mapping[str, Any] | None = None,
                       aliases_raw: Mapping[str, Any] | None = None) -> EventsConfig:
    try:
        raw = load_config("events.yaml") if raw is None else raw
        scoring = _scoring(load_config("event_cause_daily.yaml") if scoring_raw is None else scoring_raw,
                           aliases_raw)
    except (OSError, ValueError) as e:
        raise _fail(str(e)) from e
    window = raw.get("window") or {}
    cutoff = str(window.get("cutoff", ""))
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", cutoff):
        raise _fail("window.cutoff must be HH:MM")
    http = _build(HttpConfig, raw.get("http") or {}, "http")
    if not http.user_agent.strip() or _BROWSER_UA.search(http.user_agent):
        raise _fail("http.user_agent must identify this client")
    if http.max_retries > 5 or http.circuit_breaker_failures < 1 or http.timeout_seconds <= 0:
        raise _fail("http retry settings out of range")
    sources: dict[str, SourceConfig] = {}
    for name, s in (raw.get("sources") or {}).items():
        cfg = _build(SourceConfig, s or {}, f"sources.{name}", name=str(name))
        if cfg.mode not in MODES:
            raise _fail(f"sources.{name}.mode must be one of {MODES}")
        if cfg.min_interval_seconds < MIN_INTERVAL.get(name, 0):
            raise _fail(f"sources.{name}.min_interval_seconds below {MIN_INTERVAL[name]}")
        if cfg.page_size not in (15, 30, 50) or cfg.max_pages_per_day < 1 or cfg.max_pages_per_code < 1:
            raise _fail(f"sources.{name} paging settings out of range")
        sources[str(name)] = cfg
    cache = raw.get("cache") or {}
    imp = raw.get("import") or {}
    lookback = _int(window, "lookback_days", 20)
    return EventsConfig(
        scoring=scoring, sources=sources, lookback_days=lookback, cutoff=cutoff, http=http,
        retention_days=_int(cache, "retention_days", 45, 0),
        cache_max_bytes=_int(cache, "max_bytes", 8_000_000),
        regeneration_max_requests=_int(raw.get("regeneration") or {}, "max_requests", 600, 0),
        import_dir=str(imp.get("dir") or ""),
        import_max_bytes=_int(imp, "max_file_bytes", 50_000_000),
    )
