"""イベントと取得結果の型、分類・正規化の純粋関数。"""
from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

from stockradar.core.calendar import JST
from stockradar.event_causes.scoring import CandidateEvent
from stockradar.metrics.normalize_instrument_code import normalize_instrument_code

if TYPE_CHECKING:
    from stockradar.events.cache import EventCache

Event = CandidateEvent


class FetchStatus(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    TRUNCATED = "truncated"
    BLOCKED = "blocked"
    FAILED = "failed"
    DISABLED = "disabled"


class RowStatus(StrEnum):
    NOT_TARGET = "not_target"
    FOUND = "found"
    NONE = "none"
    UNAVAILABLE = "unavailable"
    NOT_COLLECTED = "not_collected"


REASON_BY_STATUS: dict[FetchStatus, str] = {
    FetchStatus.PARTIAL: "events_partial",
    FetchStatus.TRUNCATED: "events_truncated",
    FetchStatus.BLOCKED: "events_blocked",
    FetchStatus.FAILED: "events_unavailable",
}


def aggregate(statuses: Iterable[FetchStatus]) -> FetchStatus:
    """単位（日・銘柄）ごとの状態を提供元全体の状態にまとめる。"""
    seen = set(statuses)
    for s in (FetchStatus.BLOCKED, FetchStatus.TRUNCATED):
        if s in seen:
            return s
    bad = seen & {FetchStatus.FAILED, FetchStatus.PARTIAL}
    if not bad:
        return FetchStatus.COMPLETE
    if FetchStatus.COMPLETE in seen or FetchStatus.PARTIAL in seen:
        return FetchStatus.PARTIAL
    return FetchStatus.FAILED


@dataclass(frozen=True)
class FetchRequest:
    codes: tuple[str, ...]  # 取得の優先順
    start: date
    end: date
    cutoff: datetime  # JST の naive 日時
    today: date
    # True のとき、期間全体を賄えない提供元は通信しない（再生成用）。
    require_full_window: bool = False

    def days(self) -> list[date]:
        """新しい日から順に並べた対象日。"""
        return [self.end - timedelta(days=i) for i in range((self.end - self.start).days + 1)]

    def contains(self, ev: Event) -> bool:
        dt = parse_dt(ev.published_at)
        return self.start <= dt.date() and dt <= self.cutoff

    def only(self, codes: Iterable[str]) -> "FetchRequest":
        return replace(self, codes=tuple(codes))


@dataclass
class SourceResult:
    source: str
    status: FetchStatus
    events: list[Event] = field(default_factory=list)
    # 完全に取得できなかった銘柄。None なら status が全銘柄に当てはまる。
    gaps: dict[str, FetchStatus] | None = None
    attempts: int = 0  # 取得を試みた単位数
    failures: int = 0
    requests: int = 0  # HTTP 要求数（再試行を含む）
    cache_hits: int = 0
    out_of_range: bool = False  # 提供期間外のため取得しなかった
    details: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.status = FetchStatus(self.status)
        if self.gaps is not None:
            self.gaps = {c: FetchStatus(s) for c, s in self.gaps.items() if FetchStatus(s) != FetchStatus.COMPLETE}
            if self.status == FetchStatus.COMPLETE and self.gaps:
                raise ValueError("complete result cannot have gaps")
            if self.status != FetchStatus.PARTIAL and self.status in REASON_BY_STATUS and not self.gaps:
                self.gaps = None

    def status_for(self, code: str) -> FetchStatus:
        if self.gaps is None:
            return self.status
        return self.gaps.get(code, FetchStatus.COMPLETE)

    def note(self, text: str) -> None:
        if len(self.details) < 20 and text not in self.details:
            self.details.append(text)

    def summary(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "attempts": self.attempts,
            "failures": self.failures,
            "requests": self.requests,
            "cache_hits": self.cache_hits,
            "events": len(self.events),
            "incomplete_codes": None if self.gaps is None else len(self.gaps),
            "out_of_range": self.out_of_range,
            "details": list(self.details),
            **self.extra,
        }


class EventSource(Protocol):
    name: str

    def fetch(self, request: FetchRequest, cache: "EventCache") -> SourceResult:
        """取得の成否を SourceResult.status で返す。"""
        ...


# ---------------------------------------------------------------- 正規化

_RE_CODE = re.compile(r"^[0-9A-Z]{4,5}$")


def norm_code(raw: object) -> str:
    """銘柄コードを文字列に正規化する。TDnet の 5 桁（末尾 0）は 4 桁にする。"""
    if raw is None:
        return ""
    if isinstance(raw, float):
        if math.isnan(raw):
            return ""
        if raw.is_integer():
            raw = int(raw)
    text = str(raw).strip().upper()
    if re.fullmatch(r"\d+\.0", text):
        text = text[:-2]
    text = normalize_instrument_code(text)
    if len(text) == 5 and text.endswith("0"):
        text = text[:-1]
    return text


def valid_code(code: str) -> bool:
    return bool(_RE_CODE.match(code))


def parse_dt(value: str) -> datetime:
    """ISO 日時を JST の naive 日時（分単位）にする。不正なら ValueError。"""
    if not isinstance(value, str) or len(value.strip()) < 10:
        raise ValueError(f"invalid datetime: {value!r}")
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if dt.tzinfo is not None:
        dt = dt.astimezone(JST).replace(tzinfo=None)
    return dt.replace(second=0, microsecond=0)


def event_day(ev: Event) -> date:
    return date.fromisoformat(ev.published_at[:10])


# ---------------------------------------------------------------- 分類（旧実装と同じ規則）

_TYPES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("業績予想の修正", "上方修正", "通期連結業績予想の修正"), "earnings_revision_up"),
    (("決算短信",), "earnings"),
    (("自己株式の取得", "自己株式取得", "自社株買い"), "share_buyback"),
    (("自己株式の消却",), "share_cancellation"),
    (("公開買付け", "tob"), "tob"),
    (("株式の取得（子会社化）", "子会社化"), "mna"),
    (("提携",), "partnership"),
    (("月次", "売上高速報", "kpi"), "monthly"),
    (("増配", "配当予想の修正"), "dividend_revision"),
    (("訂正", "開示事項の経過"), "followup"),
    (("レーティング",), "analyst_rating"),
    (("本日の【", "話題株", "市況"), "market_news"),
)


def make_event(
    code: str,
    source: str,
    published_at: datetime,
    title: str,
    url: str,
    *,
    source_category: str = "",
    has_xbrl: bool | None = None,
    listing_exchange: str = "",
    has_update_history: bool | None = None,
) -> Event:
    title = title.strip()
    low = title.lower()
    event_type = next((tag for words, tag in _TYPES if any(w in low for w in words)), "other")
    primary = source == "tdnet"
    market = not primary and any(w in title for w in ("本日の【", "レーティング日報", "話題株"))
    return Event(
        code=code,
        source=source,
        published_at=published_at.replace(second=0, microsecond=0, tzinfo=None).isoformat(),
        title=title,
        raw_text_short=title,
        event_type=event_type,
        event_polarity="neutral",
        issuer_specificity="low" if market else "company",
        novelty_level="low" if "訂正" in low else "followup" if "経過" in low else "new",
        expected_impact_horizon="short",
        confidence_base=0.9 if primary else 0.7,
        event_scope="market" if market else "issuer",
        originality="primary" if primary else "recap",
        url=url,
        source_category=source_category,
        has_xbrl=has_xbrl,
        listing_exchange=listing_exchange,
        has_update_history=has_update_history,
    )


def to_record(ev: Event) -> dict[str, Any]:
    return asdict(ev)


_STR_FIELDS = ("raw_text_short", "event_type", "event_polarity", "issuer_specificity", "novelty_level",
               "expected_impact_horizon", "event_scope", "originality")


def _opt_bool(rec: Mapping[str, Any], key: str) -> bool | None:
    v = rec.get(key)
    if v is None or isinstance(v, bool):
        return v
    raise ValueError(f"{key} must be boolean")


def from_record(rec: Mapping[str, Any], *, source: str | None = None) -> Event:
    """JSONL の 1 行を Event にする。省略された分類項目は表題から補う。不正なら ValueError。"""
    if not isinstance(rec, Mapping):
        raise ValueError("event record must be an object")
    raw_code = rec.get("code")
    if not isinstance(raw_code, str):
        raise ValueError("code must be a string")
    code = norm_code(raw_code)
    if not valid_code(code):
        raise ValueError(f"invalid code: {raw_code!r}")
    src = str(rec.get("source") or source or "").strip().lower()
    if not src or (source and src != source):
        raise ValueError(f"unexpected source: {src!r}")
    title = rec.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title is required")
    url = rec.get("url") or ""
    if not isinstance(url, str):
        raise ValueError("url must be a string")
    ev = make_event(
        code, src, parse_dt(rec.get("published_at")),  # type: ignore[arg-type]
        title, url.strip(),
        source_category=str(rec.get("source_category") or "").strip(),
        has_xbrl=_opt_bool(rec, "has_xbrl"),
        listing_exchange=str(rec.get("listing_exchange") or "").strip(),
        has_update_history=_opt_bool(rec, "has_update_history"),
    )
    over: dict[str, Any] = {}
    for k in _STR_FIELDS:
        v = rec.get(k)
        if isinstance(v, str) and v.strip():
            over[k] = v.strip() if k == "raw_text_short" else v.strip().lower()
    conf = rec.get("confidence_base")
    if conf is not None:
        if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not 0 <= conf <= 1:
            raise ValueError("confidence_base must be within 0..1")
        over["confidence_base"] = float(conf)
    return replace(ev, **over) if over else ev
