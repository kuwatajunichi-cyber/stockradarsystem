"""JPX 上場廃止銘柄一覧の厳格な解析と、年をまたぐ取得。"""
from __future__ import annotations

import json
import re
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from stockradar.core.codec import canonical_json, gunz, gz
from stockradar.core.outcome import PipelineError
from stockradar.selection.common import CODE_RE
from stockradar.selection.config import DelistedConfig
from stockradar.selection.http import BytesFetcher, FetchError, fetch_bytes

HEADERS = {"上場廃止日": "day", "銘柄名": "name", "コード": "code", "市場区分": "market", "上場廃止理由": "reason"}
_YEAR_RE = re.compile(r"(\d{4})年")
_DAY_RE = re.compile(r"(\d{4})/(\d{2})/(\d{2})")
SCHEMA = 1


class DelistedError(Exception):
    """kind: fetch | decode | structure | row | year_mismatch | missing_year | vanished"""

    def __init__(self, kind: str, detail: str):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "detail": self.detail}


@dataclass(frozen=True, order=True)
class Delisting:
    day: date
    code: str
    name: str = ""
    market: str = ""
    reason: str = ""

    @property
    def key(self) -> str:
        return f"{self.code}@{self.day.isoformat()}"


@dataclass(frozen=True)
class DelistedPage:
    year: int
    pages: dict[int, str]
    rows: tuple[Delisting, ...]

    @property
    def is_front(self) -> bool:
        return self.year == max(self.pages)


@dataclass(frozen=True)
class DelistedList:
    """covered_from 以降の廃止を網羅した一覧（予定分を含む）。"""

    fetched_on: date
    covered_from: date
    rows: tuple[Delisting, ...]
    source: str = "jpx"

    def between(self, start: date, end: date | None = None) -> dict[str, date]:
        """start <= day <= end の銘柄。同じコードが複数あれば最も早い日。"""
        out: dict[str, date] = {}
        for r in sorted(self.rows):
            if r.day >= start and (end is None or r.day <= end):
                out.setdefault(r.code, r.day)
        return out

    def to_bytes(self) -> bytes:
        return gz(canonical_json({
            "schema": SCHEMA,
            "fetched_on": self.fetched_on.isoformat(),
            "covered_from": self.covered_from.isoformat(),
            "source": self.source,
            "rows": [[r.day.isoformat(), r.code, r.name, r.market, r.reason] for r in sorted(self.rows)],
        }))

    @classmethod
    def from_bytes(cls, data: bytes) -> "DelistedList":
        try:
            doc = json.loads(gunz(data).decode("utf-8"))
            if doc["schema"] != SCHEMA:
                raise ValueError(f"unknown schema {doc['schema']}")
            rows = tuple(Delisting(date.fromisoformat(d), str(c), str(n), str(m), str(r))
                         for d, c, n, m, r in doc["rows"])
            return cls(date.fromisoformat(doc["fetched_on"]), date.fromisoformat(doc["covered_from"]),
                       rows, str(doc["source"]))
        except (OSError, EOFError, zlib.error, ValueError, KeyError, TypeError) as e:
            raise PipelineError("input_invalid", f"corrupt delisted list: {e}") from e


def _text(node: Any) -> str:
    return " ".join(node.get_text(" ").split())


def _parse_selector(soup: BeautifulSoup, url: str) -> tuple[int, dict[int, str]]:
    selects = soup.select("select.backnumber")
    if len(selects) != 1:
        raise DelistedError("structure", f"{url}: expected 1 year selector, found {len(selects)}")
    pages: dict[int, str] = {}
    selected: list[int] = []
    base = urlsplit(url)
    for opt in selects[0].find_all("option"):
        m = _YEAR_RE.fullmatch(_text(opt))
        href = str(opt.get("value") or "").strip()
        if not m or not href:
            raise DelistedError("structure", f"{url}: bad year option {_text(opt)!r}")
        year = int(m.group(1))
        target = urljoin(url, href)
        t = urlsplit(target)
        if (t.scheme, t.netloc) != (base.scheme, base.netloc):
            raise DelistedError("structure", f"{url}: foreign year link {target}")
        if year in pages or target in pages.values():
            raise DelistedError("structure", f"{url}: duplicate year option {year}")
        pages[year] = target
        if opt.has_attr("selected"):
            selected.append(year)
    if len(selected) != 1:
        raise DelistedError("structure", f"{url}: expected 1 selected year, found {len(selected)}")
    return selected[0], pages


def _parse_row(cells: list[str], col: Mapping[str, int], url: str) -> Delisting:
    raw_day, code = cells[col["day"]], cells[col["code"]]
    m = _DAY_RE.fullmatch(raw_day)
    try:
        if not m:
            raise ValueError(raw_day)
        day = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        raise DelistedError("row", f"{url}: bad date {raw_day!r}") from None
    if not CODE_RE.fullmatch(code):
        raise DelistedError("row", f"{url}: bad code {code!r}")
    if not cells[col["name"]]:
        raise DelistedError("row", f"{url}: empty name for {code}")
    return Delisting(day, code, cells[col["name"]], cells[col["market"]], cells[col["reason"]])


def parse_page(data: bytes, url: str, expected_year: int | None = None) -> DelistedPage:
    """1 ページを解析する。expected_year なしは先頭ページとして扱う。"""
    try:
        html = data.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as e:
        raise DelistedError("decode", f"{url}: {e}") from e
    soup = BeautifulSoup(html, "html.parser")
    year, pages = _parse_selector(soup, url)
    if expected_year is None:
        if year != max(pages):
            raise DelistedError("year_mismatch", f"{url}: front page shows {year}, newest is {max(pages)}")
    elif year != expected_year:
        raise DelistedError("year_mismatch", f"{url}: expected {expected_year}, got {year}")

    tables = []
    for table in soup.find_all("table"):
        trs = table.find_all("tr")
        if trs:
            head = [_text(c) for c in trs[0].find_all(["th", "td"])]
            if "上場廃止日" in head or "コード" in head:
                tables.append((head, trs[1:]))
    if len(tables) != 1:
        raise DelistedError("structure", f"{url}: expected 1 delisting table, found {len(tables)}")
    head, body = tables[0]
    if sorted(head) != sorted(HEADERS):
        raise DelistedError("structure", f"{url}: unexpected columns {head}")
    col = {HEADERS[h]: i for i, h in enumerate(head)}

    front = year == max(pages)
    rows: list[Delisting] = []
    seen: set[str] = set()
    for tr in body:
        cells = [_text(c) for c in tr.find_all(["th", "td"])]
        if len(cells) != len(head):
            raise DelistedError("row", f"{url}: row has {len(cells)} cells: {cells[:3]}")
        row = _parse_row(cells, col, url)
        # 先頭ページだけは翌年以降の予定を含む
        if row.day.year < year or (not front and row.day.year > year):
            raise DelistedError("year_mismatch", f"{url}: row {row.key} on page for {year}")
        if row.code in seen:
            raise DelistedError("row", f"{url}: duplicate code {row.code}")
        seen.add(row.code)
        rows.append(row)
    if not rows and not front:
        raise DelistedError("structure", f"{url}: archive page for {year} is empty")
    return DelistedPage(year, pages, tuple(sorted(rows)))


def _get(fetcher: BytesFetcher, url: str) -> bytes:
    try:
        return fetch_bytes(fetcher, url)
    except FetchError as e:
        raise DelistedError("fetch", str(e)) from e


def collect(fetcher: BytesFetcher, cfg: DelistedConfig, start: date, run_date: date) -> DelistedList:
    """start の年から run_date までに必要な年別ページと先頭ページを集める。"""
    front = parse_page(_get(fetcher, cfg.page_url), cfg.page_url)
    if front.year < run_date.year:
        # 年替わり前は前年の先頭ページが新年の予定を載せている
        if front.year < run_date.year - 1 or run_date >= date(run_date.year, 1, 1) + timedelta(
                days=cfg.rollover_grace_days):
            raise DelistedError("missing_year", f"front page is still {front.year} on {run_date}")
    rows = list(front.rows)
    first = min(start.year, front.year)
    for year in range(first, front.year):
        url = front.pages.get(year)
        if url is None:
            raise DelistedError("missing_year", f"no page for {year}")
        rows.extend(parse_page(_get(fetcher, url), url, expected_year=year).rows)
    return DelistedList(run_date, date(first, 1, 1), tuple(sorted(rows)))


def check_vanished(old: DelistedList, new: DelistedList, start: date, acknowledged: Iterable[str] = ()) -> None:
    """前回の取得時点で確定していた期間内の行が消えていたら失敗。"""
    ack = set(acknowledged)
    now = {r.code for r in new.rows}
    gone = [r.key for r in old.rows
            if max(start, new.covered_from) <= r.day <= old.fetched_on and r.code not in now and r.key not in ack]
    if gone:
        raise DelistedError("vanished", f"past rows disappeared: {', '.join(sorted(gone)[:20])}")


def merge(old: DelistedList | None, new: DelistedList) -> DelistedList:
    """今回取得しなかった古い年を残し、取得日を巻き戻さない。"""
    if old is None:
        return new
    fetched_on = max(old.fetched_on, new.fetched_on)
    if old.covered_from < new.covered_from:
        kept = tuple(r for r in old.rows if r.day < new.covered_from)
        return DelistedList(fetched_on, old.covered_from, tuple(sorted(kept + new.rows)), new.source)
    return DelistedList(fetched_on, new.covered_from, new.rows, new.source)
