"""上場廃止一覧の取得・保存・代替。月次と日次が共用する。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from stockradar.core import calendar as cal
from stockradar.core.codec import sha256
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.selection import delisted_seed
from stockradar.selection.common import check_calendar, error_outcome, parse_day
from stockradar.selection.config import UniverseConfig, load_universe_config
from stockradar.selection.delisted import (
    DelistedError, DelistedList, Delisting, check_vanished, collect, merge, parse_page,
)
from stockradar.selection.http import BytesFetcher, as_fetcher, live_fetcher
from stockradar.store.api import Store, StoredObject

KIND = "delisted_list"
SLOT = "current"


@dataclass
class DelistedSource:
    """status: fresh | stale | unavailable | stored"""

    listing: DelistedList | None
    status: str
    reasons: list[str] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)
    pending: DelistedList | None = None
    current: StoredObject | None = None

    def between(self, start: date, end: date | None = None) -> dict[str, date]:
        return self.listing.between(start, end) if self.listing else {}


def bundled_seed() -> DelistedList:
    rows = tuple(sorted(Delisting(d, c) for d, c in delisted_seed.seed_rows()))
    return DelistedList(delisted_seed.FETCHED_ON, delisted_seed.COVERED_FROM, rows, "seed")


def _save(store: Store, lst: DelistedList, current: StoredObject | None) -> StoredObject:
    meta = {"fetched_on": lst.fetched_on.isoformat(), "covered_from": lst.covered_from.isoformat(),
            "rows": len(lst.rows), "source": lst.source}
    return store.put(KIND, SLOT, lst.to_bytes(), meta=meta, expected=current.sha256 if current else None)


def _load(store: Store) -> tuple[StoredObject | None, DelistedList | None, str | None]:
    obj = store.get(KIND, SLOT)
    if obj is None:
        return None, None, None
    data = store.read(obj)
    try:
        return obj, DelistedList.from_bytes(data), None
    except PipelineError as e:
        return obj, None, e.detail


def resolve_delisted(store: Store, start: date, run_date: date, cfg: UniverseConfig, *,
                     fetcher: Any = None, offline: bool = False) -> DelistedSource:
    """一覧を用意する。保存は commit_delisted で行う。

    offline=True は通信せず保存済みの一覧だけを使う（入力を注入した実行用）。
    """
    current, old, corrupt = _load(store)
    info: dict[str, Any] = {}
    if corrupt:
        info["stored_error"] = corrupt
    if offline and fetcher is None:
        info.update(status="stored" if old else "none")
        if old:
            info["fetched_on"] = old.fetched_on.isoformat()
        return DelistedSource(old, "stored" if old else "none", [], info, None, current)

    f: BytesFetcher = as_fetcher(fetcher) if fetcher is not None else live_fetcher(cfg.http)
    if old is None and fetcher is None:
        # 本番の初回実行で一覧が未投入でも代替できるようにする
        old = bundled_seed()
    try:
        new = collect(f, cfg.delisted, start, run_date)
        if old is not None:
            check_vanished(old, new, start, cfg.delisted.acknowledged_removals)
    except DelistedError as e:
        info["error"] = e.to_dict()
        if old is None:
            info["status"] = "unavailable"
            return DelistedSource(None, "unavailable", ["delisted_unavailable"], info, None, current)
        age = max(0, cal.sessions_between(old.fetched_on, run_date))
        fresh_enough = age <= cfg.delisted.max_stale_sessions and old.covered_from <= start
        status = "stale" if fresh_enough else "unavailable"
        info.update(status=status, fetched_on=old.fetched_on.isoformat(), age_sessions=age, source=old.source,
                    covered_from=old.covered_from.isoformat())
        reason = "delisted_source_stale" if fresh_enough else "delisted_unavailable"
        return DelistedSource(old, status, [reason], info, None, current)
    merged = merge(old, new)
    info.update(status="fresh", fetched_on=new.fetched_on.isoformat(), source=new.source)
    return DelistedSource(merged, "fresh", [], info, merged, current)


def commit_delisted(store: Store, src: DelistedSource) -> None:
    if src.pending is not None:
        _save(store, src.pending, src.current)


@dataclass
class Delistings:
    """start 以降を網羅した上場廃止一覧。"""
    codes: dict[str, date]      # 銘柄 -> 廃止日（予定分を含む）
    source: str
    pending: DelistedSource = field(repr=False)

    def through(self, day: date) -> dict[str, date]:
        return {c: d for c, d in self.codes.items() if d <= day}


def _delistings(src: DelistedSource, start: date) -> Delistings:
    lst = src.listing
    assert lst is not None
    return Delistings(lst.between(start), f"{lst.source}:{lst.fetched_on}:{sha256(lst.to_bytes())[:16]}", src)


def fetch_delistings(store: Store, start: date, today: date, *, fetcher: Any = None) -> Delistings:
    """start 以降の一覧を新しく取得する。保存済みの一覧では代用しない。保存は save_delistings で行う。"""
    src = resolve_delisted(store, start, today, load_universe_config(), fetcher=fetcher)
    if src.status != "fresh" or src.listing is None or src.listing.covered_from > start:
        raise PipelineError("preflight_failed", f"fresh delisted list from {start} is required",
                            {"delisted": src.info, "reasons": src.reasons})
    return _delistings(src, start)


def save_delistings(store: Store, d: Delistings) -> None:
    commit_delisted(store, d.pending)


def stored_delistings(store: Store, start: date) -> Delistings | None:
    src = resolve_delisted(store, start, start, load_universe_config(), offline=True)
    if src.listing is None or src.listing.covered_from > start:
        return None
    return _delistings(src, start)


def seed_delisted(store: Store, *html_pages: bytes | str, fetched_on: date | str | None = None,
                  replace: bool = False) -> Outcome:
    """初期一覧を保存する。ページ省略時は同梱の 2026-12-30 時点の一覧を使う。

    ページを渡す場合は先頭ページを最初に置き、続けて連続した過去の年別ページを渡す。
    既に一覧があれば何もしない（replace=True で置換）。
    """
    try:
        cfg = load_universe_config()
        if not html_pages:
            lst = bundled_seed()
        else:
            if fetched_on is None:
                raise PipelineError("invalid_request", "fetched_on is required with html pages")
            day = parse_day(fetched_on, "fetched_on")
            check_calendar(day)
            blobs = [p.encode("utf-8") if isinstance(p, str) else bytes(p) for p in html_pages]
            url = cfg.delisted.page_url
            try:
                front = parse_page(blobs[0], url)
                pages = {front.year: front}
                for i, b in enumerate(blobs[1:], 1):
                    year = front.year - i
                    pages[year] = parse_page(b, front.pages.get(year, url), expected_year=year)
            except DelistedError as e:
                raise PipelineError("input_invalid", str(e), {"delisted_error": e.to_dict()}) from e
            rows = tuple(sorted(r for p in pages.values() for r in p.rows))
            lst = DelistedList(day, date(min(pages), 1, 1), rows, "seed")
        current = store.get(KIND, SLOT)
        if current is not None and not replace:
            return Outcome.of(["already_complete"], delisted_id=current.id)
        obj = _save(store, lst, current)
        return Outcome.of(["ok"], delisted_id=obj.id, **obj.meta)
    except PipelineError as e:
        return error_outcome(e)
