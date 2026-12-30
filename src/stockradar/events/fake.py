"""テストと無効化用の提供元。"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date

from stockradar.events.cache import EventCache
from stockradar.events.model import Event, FetchRequest, FetchStatus, SourceResult, aggregate


class DisabledSource:
    def __init__(self, name: str):
        self.name = name

    def fetch(self, request: FetchRequest, cache: EventCache) -> SourceResult:
        return SourceResult(self.name, FetchStatus.DISABLED)


class FakeSource:
    """固定のイベントと状態を返す。available_from より前の期間は提供期間外。"""

    def __init__(self, name: str, events: Iterable[Event] = (), status: str = "complete", *,
                 gaps: Mapping[str, str] | None = None, available_from: date | None = None,
                 error: Exception | None = None):
        self.name = name
        self.events = list(events)
        self.status = FetchStatus(status)
        self.gaps = None if gaps is None else {c: FetchStatus(s) for c, s in gaps.items()}
        self.available_from = available_from
        self.error = error
        self.calls: list[FetchRequest] = []

    def fetch(self, request: FetchRequest, cache: EventCache) -> SourceResult:
        self.calls.append(request)
        if self.error:
            raise self.error
        if self.available_from and request.start < self.available_from:
            return SourceResult(self.name, FetchStatus.FAILED, out_of_range=True, details=["out of range"])
        wanted = set(request.codes)
        evs = [e for e in self.events if e.code in wanted]
        if self.gaps is not None:
            gaps = {c: s for c, s in self.gaps.items() if c in wanted}
            status = aggregate(gaps.get(c, FetchStatus.COMPLETE) for c in request.codes)
            return SourceResult(self.name, status, evs, gaps, attempts=len(wanted), failures=len(gaps))
        failed = 0 if self.status == FetchStatus.COMPLETE else len(wanted)
        return SourceResult(self.name, self.status, evs, attempts=len(wanted), failures=failed)
