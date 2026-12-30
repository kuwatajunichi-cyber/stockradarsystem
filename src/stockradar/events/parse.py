"""TDnet と株探の一覧 HTML を解析する純粋関数。構造が想定と違えば ParseError。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup, Comment, Tag

from stockradar.events.model import Event, make_event, norm_code, valid_code

# 出力するリンクは取得経路によらず公開サイトの URL にする。
TDNET_PUBLIC = "https://www.release.tdnet.info/inbs/"
KABUTAN_PUBLIC = "https://kabutan.jp/stock/news"


class ParseError(Exception):
    pass


@dataclass(frozen=True)
class TdnetPage:
    day: date
    events: tuple[Event, ...]
    rows: int  # 一覧上の行数（取下げ等でリンクのない行を含む）
    first: int
    last: int
    total: int
    next_page: int | None
    fingerprint: tuple[str, ...]


@dataclass(frozen=True)
class KabutanPage:
    events: tuple[Event, ...]
    page: int
    next_page: int | None
    last_page: int
    fingerprint: tuple[str, ...]


def _text(tag: Tag | None) -> str:
    return tag.get_text(" ", strip=True) if tag is not None else ""


def _int(s: str) -> int:
    return int(s.replace(",", ""))


# ---------------------------------------------------------------- TDnet

_RE_TDATE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")
_RE_TSUM = re.compile(r"([\d,]+)\s*[～〜~\-]\s*([\d,]+)\s*件\s*/\s*全\s*([\d,]+)\s*件")
_RE_TLINK = re.compile(r"I_list_(\d{3})_(\d{8})\.html")
_RE_HHMM = re.compile(r"^(\d{1,2}):(\d{2})$")


def parse_tdnet(html: str, day: date, page: int) -> TdnetPage:
    soup = BeautifulSoup(html, "html.parser")
    m = _RE_TDATE.search(_text(soup.find(id="kaiji-date-1")))
    if not m:
        raise ParseError("tdnet: date header missing")
    try:
        shown = date(int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        raise ParseError("tdnet: invalid date header") from None
    if shown != day:
        raise ParseError(f"tdnet: page is for {shown}, expected {day}")
    caption = _text(soup.find(id="kaiji-text-1"))
    table = soup.find("table", id="main-list-table")
    if "ありません" in caption:
        if table is not None and table.find("tr"):
            raise ParseError("tdnet: empty notice with rows")
        return TdnetPage(day, (), 0, 0, 0, 0, None, ())
    if not isinstance(table, Tag):
        raise ParseError("tdnet: list table missing")
    s = _RE_TSUM.search(_text(soup.select_one(".kaijiSum")))
    if not s:
        raise ParseError("tdnet: total count missing")
    first, last, total = _int(s[1]), _int(s[2]), _int(s[3])
    if not 1 <= first <= last <= total:
        raise ParseError("tdnet: inconsistent count range")

    events: list[Event] = []
    prints: list[str] = []
    for tr in table.find_all("tr"):
        tds = tr.find_all("td", recursive=False)
        if len(tds) != 7:
            raise ParseError(f"tdnet: expected 7 columns, got {len(tds)}")
        t = _RE_HHMM.match(_text(tds[0]))
        if not t:
            raise ParseError("tdnet: invalid time")
        try:
            at = datetime(day.year, day.month, day.day, int(t[1]), int(t[2]))
        except ValueError:
            raise ParseError("tdnet: invalid time") from None
        raw_code = _text(tds[1]).upper()
        code = norm_code(raw_code)
        a = tds[3].find("a", href=True)
        href = str(a["href"]).strip() if isinstance(a, Tag) else ""
        title = _text(a) if isinstance(a, Tag) else _text(tds[3])
        prints.append(f"{t[0]}|{raw_code}|{href}|{title}")
        if not href or not title or not valid_code(code):
            continue  # 取下げ行や銘柄コードのない行は件数にだけ数える
        events.append(make_event(code, "tdnet", at, title, urljoin(TDNET_PUBLIC, href),
                                 has_xbrl=bool(_text(tds[4])), listing_exchange=_text(tds[5]),
                                 has_update_history=bool(_text(tds[6]))))
    if not prints:
        raise ParseError("tdnet: no rows")
    if not events:
        raise ParseError("tdnet: no readable rows")

    next_page: int | None = None
    pager = soup.select_one(".pager-R")
    if pager is not None:
        link = _RE_TLINK.search(str(pager.get("onclick") or ""))
        if link:
            if link[2] != f"{day:%Y%m%d}":
                raise ParseError("tdnet: pager points to another day")
            next_page = int(link[1])
    return TdnetPage(day, tuple(events), len(prints), first, last, total, next_page, tuple(prints))


# ---------------------------------------------------------------- 株探

_RE_KDT = re.compile(r"^(\d{2})/(\d{2})/(\d{2})\s+(\d{2}):(\d{2})$")


def _kabutan_dt(td: Tag) -> datetime:
    m = _RE_KDT.match(_text(td))
    if not m:
        raise ParseError("kabutan: invalid datetime")
    try:
        return datetime(2000 + int(m[1]), int(m[2]), int(m[3]), int(m[4]), int(m[5]))
    except ValueError:
        raise ParseError("kabutan: invalid datetime") from None


def _query(href: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(href).query)


def _empty_region(box: Tag) -> bool:
    """<!-- news start --> と <!-- news end --> の間が空なら、本当に 0 件。"""
    inside = False
    for node in box.children:
        if isinstance(node, Comment):
            mark = node.strip()
            if mark == "news start":
                inside = True
            elif mark == "news end" and inside:
                return True
        elif inside and (isinstance(node, Tag) or str(node).strip()):
            return False
    return False


def parse_kabutan(html: str, code: str, page: int, month: str | None = None) -> KabutanPage:
    soup = BeautifulSoup(html, "html.parser")
    box = soup.find(id="news_contents")
    if not isinstance(box, Tag):
        raise ParseError("kabutan: news container missing")
    canon = soup.find("link", rel="canonical")
    if not isinstance(canon, Tag):
        raise ParseError("kabutan: canonical link missing")
    q = _query(str(canon.get("href") or ""))
    if (q.get("code") or [""])[0].upper() != code:
        raise ParseError("kabutan: page is for another code")
    if month and (q.get("date") or [""])[0] != month:
        raise ParseError("kabutan: page is for another month")

    current, pages = 1, set()
    pager = box.select_one("div.pagination")
    if pager is not None:
        strong = _text(pager.find("strong"))
        if not strong.isdigit():
            raise ParseError("kabutan: current page missing")
        current = int(strong)
        for a in pager.find_all("a", href=True):
            v = (_query(str(a["href"])) or {}).get("page", [""])[0]
            if not v.isdigit():
                raise ParseError("kabutan: unreadable pager link")
            pages.add(int(v))

    table = box.select_one("table.s_news_list")
    if table is None:
        if _empty_region(box) and not pages:
            return KabutanPage((), current, None, current, ())
        raise ParseError("kabutan: news table missing")

    events: list[Event] = []
    prints: list[str] = []
    for tr in table.find_all("tr"):
        tds = tr.find_all("td", recursive=False)
        if len(tds) != 3:
            raise ParseError(f"kabutan: expected 3 columns, got {len(tds)}")
        at = _kabutan_dt(tds[0])
        link = tds[2].find("a", href=True)
        if not isinstance(link, Tag):
            raise ParseError("kabutan: link missing")
        href, title = str(link["href"]).strip(), _text(link)
        if not title:
            raise ParseError("kabutan: empty title")
        if month and f"{at:%Y%m}00" != month:
            raise ParseError("kabutan: row outside requested month")
        prints.append(f"{at.isoformat()}|{href}|{title}")
        events.append(make_event(code, "kabutan", at, title, urljoin(KABUTAN_PUBLIC, href),
                                 source_category=_text(tds[1])))
    if not events:
        raise ParseError("kabutan: empty news table")
    later = sorted(p for p in pages if p > current)
    return KabutanPage(tuple(events), current, later[0] if later else None,
                       max([current, *pages]), tuple(prints))
