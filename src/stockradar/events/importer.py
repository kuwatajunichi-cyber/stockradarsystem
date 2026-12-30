"""運用者が認めた経路で外部収集されたイベント JSONL を取り込む。

1 行目が見出し、2 行目以降がイベント。
{"type":"coverage","source":"kabutan","start":"2026-12-01","end":"2026-12-29T16:00:00",
 "codes":"*","count":120,"channel":"提供元の公式フィード"}
"""
from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Protocol

from stockradar.core.codec import sha256
from stockradar.events.cache import EventCache
from stockradar.events.http import FetchError, HttpClient
from stockradar.events.model import (Event, EventSource, FetchRequest, FetchStatus, SourceResult, aggregate,
                                     from_record, norm_code, parse_dt, valid_code)
from stockradar.events.sources import status_of

log = logging.getLogger(__name__)


class ImportFormatError(ValueError):
    pass


@dataclass(frozen=True)
class Batch:
    name: str
    source: str
    start: date
    end: datetime
    codes: frozenset[str] | None  # None は全銘柄
    events: tuple[Event, ...]
    channel: str
    problem: str = ""  # 件数・ハッシュ不一致

    def has(self, code: str) -> bool:
        return self.codes is None or code in self.codes


def _end(value: Any) -> datetime:
    if isinstance(value, str) and len(value) == 10:
        return datetime.combine(date.fromisoformat(value), time(23, 59))
    return parse_dt(value)


def parse_batch(name: str, data: bytes) -> Batch:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ImportFormatError(f"{name}: not utf-8") from None
    head, _, body = text.partition("\n")
    try:
        h = json.loads(head)
        if not isinstance(h, dict) or h.get("type") != "coverage":
            raise ValueError("first line must be a coverage header")
        source = str(h["source"]).strip().lower()
        channel = str(h.get("channel") or "").strip()
        if not source or not channel:
            raise ValueError("source and channel are required")
        start, end = date.fromisoformat(h["start"]), _end(h["end"])
        if end.date() < start:
            raise ValueError("end before start")
        count = h["count"]
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("count must be a non-negative integer")
        raw_codes = h["codes"]
        codes: frozenset[str] | None = None
        if raw_codes != "*":
            if not isinstance(raw_codes, list) or not all(isinstance(c, str) for c in raw_codes):
                raise ValueError('codes must be "*" or a list of strings')
            codes = frozenset(norm_code(c) for c in raw_codes)
            if not all(valid_code(c) for c in codes):
                raise ValueError("invalid code in codes")
    except (ValueError, KeyError, TypeError) as e:
        raise ImportFormatError(f"{name}: invalid header ({e})") from None
    events: list[Event] = []
    for i, line in enumerate(body.splitlines(), start=2):
        if not line.strip():
            continue
        try:
            ev = from_record(json.loads(line), source=source)
        except (ValueError, TypeError) as e:
            raise ImportFormatError(f"{name}:{i}: {e}") from None
        at = parse_dt(ev.published_at)
        if not start <= at.date() or at > end:
            raise ImportFormatError(f"{name}:{i}: event outside declared coverage")
        if codes is not None and ev.code not in codes:
            raise ImportFormatError(f"{name}:{i}: code outside declared coverage")
        events.append(ev)
    problem = ""
    if len(events) != count:
        problem = f"{name}: expected {count} events, got {len(events)}"
    elif h.get("sha256") and h["sha256"] != sha256(body.encode("utf-8")):
        problem = f"{name}: sha256 mismatch"
    return Batch(name, source, start, end, codes, tuple(events), channel, problem)


def covered(batches: Iterable[Batch], start: date, cutoff: datetime) -> bool:
    """[start 0:00, cutoff] が隙間なく覆われているか。"""
    reach = datetime.combine(start, time()) - timedelta(minutes=1)
    for b in sorted(batches, key=lambda b: b.start):
        if datetime.combine(b.start, time()) > reach + timedelta(minutes=1):
            break
        reach = max(reach, b.end)
        if reach >= cutoff:
            return True
    return False


class ImportStore(Protocol):
    def load(self) -> list[tuple[str, bytes]]: ...


class DirImportStore:
    def __init__(self, path: Path, max_bytes: int = 50_000_000):
        self.path, self.max_bytes = path, max_bytes

    def load(self) -> list[tuple[str, bytes]]:
        if not self.path.is_dir():
            raise ImportFormatError("import directory not found")
        out = []
        for f in sorted(self.path.glob("*.jsonl")):
            if f.stat().st_size > self.max_bytes:
                raise ImportFormatError(f"{f.name}: file too large")
            out.append((f.name, f.read_bytes()))
        return out


class FeedImportStore:
    """提供元が発行したフィード URL から同じ形式の JSONL を 1 回取得する。"""

    def __init__(self, client: HttpClient, url: str):
        self.client, self.url = client, url

    def load(self) -> list[tuple[str, bytes]]:
        return [("feed", self.client.get(self.url).body)]


class MemoryImportStore:
    def __init__(self, files: dict[str, bytes]):
        self.files = files

    def load(self) -> list[tuple[str, bytes]]:
        return sorted(self.files.items())


def _peek_source(data: bytes) -> str | None:
    try:
        h = json.loads(data.decode("utf-8-sig").partition("\n")[0])
        return str(h["source"]).strip().lower()
    except (ValueError, KeyError, TypeError):
        return None


class ImportSource:
    """取込データだけを使う提供元。覆われていない銘柄は failed。"""

    def __init__(self, name: str, stores: ImportStore | list[ImportStore]):
        self.name = name
        self.stores = stores if isinstance(stores, list) else [stores]
        self._loaded: tuple[list[Batch], list[tuple[FetchStatus, str]]] | None = None

    def _load(self) -> tuple[list[Batch], list[tuple[FetchStatus, str]]]:
        if self._loaded is not None:
            return self._loaded
        batches: list[Batch] = []
        errors: list[tuple[FetchStatus, str]] = []
        for store in self.stores:
            try:
                files = store.load()
            except FetchError as e:
                errors.append((status_of(e), f"feed: {e}"))
                continue
            except (ImportFormatError, OSError) as e:
                errors.append((FetchStatus.FAILED, str(e) if isinstance(e, ImportFormatError) else type(e).__name__))
                continue
            for fname, data in files:
                owner = _peek_source(data)
                if owner is not None and owner != self.name and not isinstance(store, FeedImportStore):
                    continue
                try:
                    b = parse_batch(fname, data)
                    if b.source != self.name:
                        raise ImportFormatError(f"{fname}: unexpected source {b.source}")
                    batches.append(b)
                except ImportFormatError as e:
                    errors.append((FetchStatus.FAILED, str(e)))
        self._loaded = (batches, errors)
        return self._loaded

    def fetch(self, request: FetchRequest, cache: EventCache) -> SourceResult:
        batches, errors = self._load()
        res = SourceResult(self.name, FetchStatus.COMPLETE, attempts=1)
        for _, msg in errors:
            res.note(msg)
        relevant = [b for b in batches if b.start <= request.end and b.end.date() >= request.start]
        good = [b for b in relevant if not b.problem]
        for b in relevant:
            if b.problem:
                res.note(b.problem)
        wanted = set(request.codes)
        gaps: dict[str, FetchStatus] = {}
        for code in request.codes:
            if covered((b for b in good if b.has(code)), request.start, request.cutoff):
                continue
            if any(b.problem and b.has(code) for b in relevant):
                gaps[code] = FetchStatus.TRUNCATED
            elif errors:
                gaps[code] = aggregate(s for s, _ in errors)
            elif any(b.has(code) for b in good):
                gaps[code] = FetchStatus.PARTIAL
            else:
                gaps[code] = FetchStatus.FAILED
        res.events = [e for b in relevant for e in b.events if e.code in wanted and request.contains(e)]
        res.status = aggregate([gaps.get(c, FetchStatus.COMPLETE) for c in request.codes])
        res.gaps = gaps
        res.failures = 1 if gaps else 0
        if gaps:
            res.note(f"import does not cover {len(gaps)} codes")
        res.extra["channels"] = sorted({b.channel for b in relevant})
        return res


class ChainedSource:
    """取込で賄える銘柄は取込を使い、残りだけを直接取得する。"""

    def __init__(self, primary: EventSource, secondary: EventSource):
        self.name = primary.name
        self.primary, self.secondary = primary, secondary

    def fetch(self, request: FetchRequest, cache: EventCache) -> SourceResult:
        first = self.primary.fetch(request, cache)
        rest = [c for c in request.codes if first.status_for(c) != FetchStatus.COMPLETE]
        first.extra["imported_codes"] = len(request.codes) - len(rest)
        if not rest:
            return first
        second = self.secondary.fetch(request.only(rest), cache)
        gaps = {c: second.status_for(c) for c in rest if second.status_for(c) != FetchStatus.COMPLETE}
        # 取込側の破損は直接取得で補えても記録し、縮退として知らせる。
        broken = [d for d in first.details if not d.startswith("import does not cover")]
        status = aggregate([gaps.get(c, FetchStatus.COMPLETE) for c in request.codes])
        extra = {**first.extra, **second.extra, "direct_status": second.status.value}
        if broken and status == FetchStatus.COMPLETE:
            status = FetchStatus.PARTIAL
            extra["import_errors"] = len(broken)
        res = SourceResult(self.name, status, first.events + second.events, gaps,
                           attempts=first.attempts + second.attempts, failures=second.failures,
                           requests=first.requests + second.requests, cache_hits=second.cache_hits,
                           out_of_range=second.out_of_range and len(rest) == len(request.codes), extra=extra)
        for d in [*first.details, *second.details]:
            res.note(d)
        return res
