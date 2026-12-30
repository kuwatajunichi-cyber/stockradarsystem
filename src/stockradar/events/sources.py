"""TDnet（日単位）と株探（銘柄単位）の取得アダプター。"""
from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import urlencode

from stockradar.events.cache import EventCache
from stockradar.events.config import SourceConfig
from stockradar.events.http import BLOCKED, BUDGET, FetchError, HttpClient
from stockradar.events.model import Event, FetchRequest, FetchStatus, SourceResult, aggregate, event_day
from stockradar.events.parse import ParseError, parse_kabutan, parse_tdnet
from stockradar.events.registry import https_host

ONE = timedelta(days=1)


def status_of(err: FetchError) -> FetchStatus:
    if err.kind == BLOCKED:
        return FetchStatus.BLOCKED
    if err.kind == BUDGET:
        return FetchStatus.TRUNCATED
    return FetchStatus.FAILED


class _Unit:
    """1 日または 1 銘柄分の取得結果。"""

    def __init__(self) -> None:
        self.events: list[Event] = []
        self.status = FetchStatus.COMPLETE
        self.detail = ""
        self.skipped = 0

    def end(self, status: FetchStatus, detail: str) -> "_Unit":
        self.status, self.detail = status, detail
        return self

    def error(self, err: FetchError) -> "_Unit":
        return self.end(status_of(err), str(err))


class _HttpSource:
    name = ""

    def __init__(self, client: HttpClient, config: SourceConfig, *, base_url: str | None = None,
                 headers: dict[str, str] | None = None):
        self.client = client
        self.config = config
        self.base = (base_url or config.base_url).rstrip("/")
        host = https_host(self.base)
        if host is None:
            raise ValueError(f"{self.name}: base_url must be https")
        self.host = host
        client.register(host, interval=config.min_interval_seconds, headers=headers, budget=config.budget_seconds)

    def _get(self, url: str) -> str:
        return self.client.get(url).text()

    def _parse_failed(self, unit: _Unit, err: ParseError, first: bool) -> _Unit:
        self.client.report(self.host, False, str(err))
        return unit.end(FetchStatus.FAILED if first else FetchStatus.TRUNCATED, f"parse error: {err}")

    def _halted(self) -> bool:
        return self.client.stopped(self.host) is not None


class TdnetSource(_HttpSource):
    name = "tdnet"

    def page_url(self, day: date, page: int) -> str:
        return f"{self.base}/I_list_{page:03d}_{day:%Y%m%d}.html"

    def fetch_day(self, day: date) -> _Unit:
        unit = _Unit()
        seen: set[tuple[str, ...]] = set()
        rows, total, page = 0, None, 1
        while True:
            if page > self.config.max_pages_per_day:
                return unit.end(FetchStatus.TRUNCATED, f"page cap {self.config.max_pages_per_day} reached")
            try:
                p = parse_tdnet(self._get(self.page_url(day, page)), day, page)
            except FetchError as e:
                return unit.error(e)
            except ParseError as e:
                return self._parse_failed(unit, e, page == 1)
            self.client.report(self.host, True)
            if page == 1:
                if p.total == 0:
                    return unit
                total = p.total
            elif p.fingerprint in seen:
                return unit.end(FetchStatus.TRUNCATED, f"page {page} repeated")
            elif p.total != total:
                return unit.end(FetchStatus.TRUNCATED, f"total changed {total} -> {p.total}")
            seen.add(p.fingerprint)
            if p.first != rows + 1 or p.rows != p.last - p.first + 1:
                unit.events += p.events
                return unit.end(FetchStatus.TRUNCATED, f"row count mismatch on page {page}")
            unit.events += p.events
            unit.skipped += p.rows - len(p.events)
            rows += p.rows
            if rows > self.config.max_events_per_day or (
                    rows == self.config.max_events_per_day and rows < p.total):
                del unit.events[self.config.max_events_per_day:]
                return unit.end(FetchStatus.TRUNCATED, f"event cap {self.config.max_events_per_day} reached")
            if p.next_page is None:
                if rows != total:
                    return unit.end(FetchStatus.TRUNCATED, f"fetched {rows} of {total}")
                return unit
            if p.next_page != page + 1 or rows >= p.total:
                return unit.end(FetchStatus.TRUNCATED, f"unexpected next page {p.next_page}")
            page += 1

    def fetch(self, request: FetchRequest, cache: EventCache) -> SourceResult:
        res = SourceResult(self.name, FetchStatus.COMPLETE)
        before = self.client.requests_for([self.host])
        earliest = self.config.earliest(request.today)
        days = request.days()
        missing = [d for d in days if d < earliest and cache.get_day(self.name, d) is None]
        if missing and (request.require_full_window or len(missing) == len(days)):
            res.status, res.out_of_range = FetchStatus.FAILED, True
            res.note(f"out of range: available from {earliest}")
            return res
        wanted = set(request.codes)
        statuses: list[FetchStatus] = []
        skipped = 0
        for d in days:
            evs = cache.get_day(self.name, d)
            if evs is not None:
                res.cache_hits += 1
                statuses.append(FetchStatus.COMPLETE)
            elif d < earliest:
                statuses.append(FetchStatus.FAILED)
                res.failures += 1
                res.note(f"out of range: available from {earliest}")
                continue
            else:
                if not self._halted():
                    res.attempts += 1
                unit = self.fetch_day(d)
                evs, skipped = unit.events, skipped + unit.skipped
                statuses.append(unit.status)
                if unit.status == FetchStatus.COMPLETE:
                    cache.put_day(self.name, d, evs, request.today)
                else:
                    res.failures += 1
                    res.note(f"{d}: {unit.detail}")
            res.events += [e for e in evs if e.code in wanted]
        res.status = aggregate(statuses)
        res.requests = self.client.requests_for([self.host]) - before
        if skipped:
            res.extra["skipped_rows"] = skipped
        return res


def _months(start: date, end: date) -> list[tuple[date, date]]:
    """[start, end] にかかる月の (月初, 月末) を新しい順に返す。"""
    out = []
    cur = end.replace(day=1)
    while cur >= start.replace(day=1):
        nxt = (cur + timedelta(days=32)).replace(day=1)
        out.append((cur, nxt - ONE))
        cur = (cur - ONE).replace(day=1)
    return out


class KabutanSource(_HttpSource):
    name = "kabutan"

    def __init__(self, client: HttpClient, config: SourceConfig, *, base_url: str | None = None,
                 headers: dict[str, str] | None = None):
        # サイトの「表示件数」選択と同じ設定値。要求回数を減らすためだけに使う。
        prefs = {"Cookie": f"shared_perpage={config.page_size}"} if config.page_size != 15 else {}
        super().__init__(client, config, base_url=base_url, headers={**prefs, **(headers or {})})

    def page_url(self, code: str, page: int, month: str | None = None) -> str:
        q: dict[str, str | int] = {"code": code, "nmode": 0}
        if month:
            q["date"] = month
        if page > 1:
            q["page"] = page
        return f"{self.base}/stock/news?{urlencode(q)}"

    def _walk(self, unit: _Unit, code: str, stop: date, month: str | None, budget: list[int]) -> bool:
        """stop より古い記事か最終ページまで辿る。完走したら True。"""
        seen: set[tuple[str, ...]] = set()
        page = 1
        while True:
            if budget[0] <= 0:
                unit.end(FetchStatus.TRUNCATED, f"page cap {self.config.max_pages_per_code} reached")
                return False
            budget[0] -= 1
            try:
                p = parse_kabutan(self._get(self.page_url(code, page, month)), code, page, month)
            except FetchError as e:
                unit.error(e)
                return False
            except ParseError as e:
                self._parse_failed(unit, e, not unit.events)
                return False
            self.client.report(self.host, True)
            if p.fingerprint in seen:
                unit.end(FetchStatus.TRUNCATED, f"page {page} repeated")
                return False
            if p.page != page:
                unit.end(FetchStatus.TRUNCATED, f"asked page {page}, got {p.page}")
                return False
            seen.add(p.fingerprint)
            unit.events += p.events
            days = [event_day(e) for e in p.events]
            if any((b - a).days > 1 for a, b in zip(days, days[1:], strict=False)):
                unit.end(FetchStatus.TRUNCATED, "rows are not in descending order")
                return False
            if p.next_page is None or (days and days[-1] < stop):
                return True
            if p.next_page != page + 1:
                unit.end(FetchStatus.TRUNCATED, f"unexpected next page {p.next_page}")
                return False
            page += 1

    def fetch_code(self, code: str, start: date, end: date, today: date) -> tuple[_Unit, date, date]:
        """[start, end] を覆うように取得し、(結果, 覆えた開始日, 終了日) を返す。"""
        unit = _Unit()
        budget = [self.config.max_pages_per_code]
        if (today - end).days <= self.config.archive_after_days:
            self._walk(unit, code, start, None, budget)
            return unit, start, today
        months = _months(start, end)
        for first, _last in months:
            if not self._walk(unit, code, start, f"{first:%Y%m}00", budget):
                break
        return unit, start, min(months[0][1], today)

    def fetch(self, request: FetchRequest, cache: EventCache) -> SourceResult:
        res = SourceResult(self.name, FetchStatus.COMPLETE)
        before = self.client.requests_for([self.host])
        earliest = self.config.earliest(request.today)
        gaps: dict[str, FetchStatus] = {}
        statuses: list[FetchStatus] = []
        outside = 0
        for code in request.codes:
            cov = cache.get_code(self.name, code)
            if cov and cov.covers(request.start, request.end):
                res.cache_hits += 1
                res.events += [e for e in cov.events if request.start <= event_day(e) <= request.end]
                statuses.append(FetchStatus.COMPLETE)
                continue
            if request.start < earliest:
                outside += 1
                gaps[code] = FetchStatus.FAILED
                statuses.append(FetchStatus.FAILED)
                res.note(f"out of range: available from {earliest}")
                continue
            # 既存の取得済み期間が開始日を覆っていれば、その最終日以降だけを取る（1 日重ねる）。
            resume = cov is not None and cov.start <= request.start and cov.end >= request.start
            start = cov.end if resume and cov else request.start
            if not self._halted():
                res.attempts += 1
            unit, got_start, got_end = self.fetch_code(code, start, request.end, request.today)
            evs = list(unit.events)
            if resume and cov:
                if unit.status == FetchStatus.COMPLETE:
                    evs = [e for e in evs if event_day(e) >= start] + [e for e in cov.events if event_day(e) < start]
                else:
                    have = set(evs)
                    evs += [e for e in cov.events if e not in have]
            if unit.status == FetchStatus.COMPLETE:
                cache.put_code(self.name, code, got_start, got_end, unit.events, request.today)
            else:
                res.failures += 1
                gaps[code] = unit.status
                res.note(f"{code}: {unit.detail}" if not self._halted() else unit.detail)
            statuses.append(unit.status)
            res.events += [e for e in evs if request.start <= event_day(e) <= request.end]
        res.status = aggregate(statuses)
        res.gaps = gaps
        res.out_of_range = bool(request.codes) and outside == len(request.codes)
        res.requests = self.client.requests_for([self.host]) - before
        return res
