"""取得済みイベントのキャッシュ（gzip JSON）。終わった日の完全な結果だけを保持する。"""
from __future__ import annotations

import json
import logging
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from stockradar.core.codec import canonical_json, gunz, gz
from stockradar.events.model import Event, event_day, make_event, parse_dt

log = logging.getLogger(__name__)
VERSION = 1


def _pack(ev: Event) -> list[Any]:
    return [ev.code, ev.published_at, ev.title, ev.url, ev.source_category, ev.has_xbrl,
            ev.listing_exchange, ev.has_update_history]


def _unpack(source: str, row: list[Any]) -> Event:
    code, at, title, url, cat, xbrl, exch, hist = row
    if not all(isinstance(x, str) for x in (code, at, title, url, cat, exch)):
        raise ValueError("bad cache row")
    return make_event(code, source, parse_dt(at), title, url, source_category=cat, has_xbrl=xbrl,
                      listing_exchange=exch, has_update_history=hist)


@dataclass
class Coverage:
    start: date
    end: date
    events: list[Event]

    def covers(self, start: date, end: date) -> bool:
        return self.start <= start and end <= self.end


@dataclass
class EventCache:
    # 日単位の提供元: source -> day -> 全銘柄のイベント
    days: dict[str, dict[date, list[Event]]] = field(default_factory=dict)
    # 銘柄単位の提供元: source -> code -> 取得済み期間
    codes: dict[str, dict[str, Coverage]] = field(default_factory=dict)
    # 再生成で呼び出しをまたいで共有する状態 {"day", "requests", "stopped": {host: [kind, detail]}}
    shared: dict[str, Any] = field(default_factory=dict)
    load_status: str = "empty"

    # ---- 直列化
    @classmethod
    def from_bytes(cls, blob: bytes | None) -> "EventCache":
        """壊れたキャッシュは捨てて空から始める（load_status='discarded'）。"""
        if not blob:
            return cls()
        try:
            raw = json.loads(gunz(blob))
            if raw.get("version") != VERSION:
                raise ValueError("unknown version")
            days = {s: {date.fromisoformat(d): [_unpack(s, r) for r in rows] for d, rows in m.items()}
                    for s, m in raw["days"].items()}
            codes = {s: {c: Coverage(date.fromisoformat(v["start"]), date.fromisoformat(v["end"]),
                                     [_unpack(s, r) for r in v["events"]]) for c, v in m.items()}
                     for s, m in raw["codes"].items()}
            shared = dict(raw.get("shared") or {})
        except (ValueError, KeyError, TypeError, AttributeError, OSError, EOFError, zlib.error) as e:
            log.warning("events: discarding unreadable cache (%s)", type(e).__name__)
            return cls(load_status="discarded")
        return cls(days, codes, shared, "loaded")

    def to_bytes(self) -> bytes:
        return gz(canonical_json({
            "version": VERSION,
            "days": {s: {d.isoformat(): [_pack(e) for e in evs] for d, evs in m.items()}
                     for s, m in self.days.items() if m},
            "codes": {s: {c: {"start": v.start.isoformat(), "end": v.end.isoformat(),
                              "events": [_pack(e) for e in v.events]} for c, v in m.items()}
                      for s, m in self.codes.items() if m},
            "shared": self.shared,
        }))

    # ---- 日単位
    def get_day(self, source: str, day: date) -> list[Event] | None:
        return self.days.get(source, {}).get(day)

    def put_day(self, source: str, day: date, events: Iterable[Event], today: date) -> None:
        if day < today:
            self.days.setdefault(source, {})[day] = list(events)

    # ---- 銘柄単位
    def get_code(self, source: str, code: str) -> Coverage | None:
        return self.codes.get(source, {}).get(code)

    def put_code(self, source: str, code: str, start: date, end: date, events: Iterable[Event],
                 today: date) -> None:
        """[start, end] を完全に取得した結果を保存する。隣接する既存期間とは結合する。"""
        end = min(end, today - timedelta(days=1))
        if end < start:
            return
        new = [e for e in events if start <= event_day(e) <= end]
        old = self.get_code(source, code)
        if old and old.start <= end + timedelta(days=1) and start <= old.end + timedelta(days=1):
            new += [e for e in old.events if not start <= event_day(e) <= end]
            start, end = min(start, old.start), max(end, old.end)
        new.sort(key=lambda e: (e.published_at, e.url, e.title))
        self.codes.setdefault(source, {})[code] = Coverage(start, end, new)

    # ---- 共有状態
    def shared_for(self, today: date) -> dict[str, Any]:
        if self.shared.get("day") != today.isoformat():
            self.shared = {"day": today.isoformat(), "requests": 0, "stopped": {}}
        return self.shared

    # ---- 刈込み
    def _drop_before(self, source: str, limit: date, today: date) -> None:
        m = self.days.get(source, {})
        for d in [d for d in m if d < limit or d >= today]:
            del m[d]
        c = self.codes.get(source, {})
        for code, cov in list(c.items()):
            if cov.end < limit or cov.end >= today:
                del c[code]
            elif cov.start < limit:
                c[code] = Coverage(limit, cov.end, [e for e in cov.events if event_day(e) >= limit])

    def dump(self, today: date, retention_days: int, max_bytes: int,
             per_source: Mapping[str, int | None] | None = None) -> bytes:
        """保持期間と容量の上限に収めて直列化する。超える間は古い日から捨てる。"""
        sources = set(self.days) | set(self.codes)
        for s in sources:
            keep = retention_days
            own = (per_source or {}).get(s)
            if own is not None:
                keep = min(keep, own)
            self._drop_before(s, today - timedelta(days=keep), today)
        if self.shared and self.shared.get("day") != today.isoformat():
            self.shared = {}
        blob = self.to_bytes()
        while len(blob) > max_bytes:
            starts = [d for m in self.days.values() for d in m] + [v.start for m in self.codes.values()
                                                                   for v in m.values()]
            if not starts:
                break
            oldest = min(starts)
            step = max(1, (today - oldest).days // 4)
            for s in sources:
                self._drop_before(s, oldest + timedelta(days=step), today)
            blob = self.to_bytes()
        return blob
