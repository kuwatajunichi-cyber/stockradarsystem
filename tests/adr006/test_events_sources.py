from __future__ import annotations

import re
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pandas as pd
import pytest

from stockradar.events import api
from stockradar.events.cache import EventCache
from stockradar.events.config import load_events_config
from stockradar.events.http import FakeTransport, HttpClient, Response
from stockradar.events.model import FetchRequest, FetchStatus, make_event
from stockradar.events.parse import ParseError, parse_kabutan, parse_tdnet
from stockradar.events.ranking import dedupe, sanitize
from stockradar.events.sources import KabutanSource, TdnetSource

pytestmark = pytest.mark.unit
FIX = Path(__file__).parents[1] / "fixtures" / "adr006" / "events"
D = date(2026, 12, 14)
CFG = load_events_config()


def fx(name):
    return (FIX / name).read_text(encoding="utf-8")


def ok(html):
    return Response(200, html.encode("utf-8"))


def client(handler):
    t = [0.0]
    tr = FakeTransport(handler)
    c = HttpClient(tr, CFG.http, clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s), jitter=lambda: 0)
    c.start_run()
    return c, tr


def req(codes=("9999",), start=D, end=D, today=None, full=False):
    return FetchRequest(tuple(codes), start, end, datetime(end.year, end.month, end.day, 15, 30),
                        today or end, full)


# ------------------------------------------------------------ TDnet 合成ページ

def tdate(d):
    return f"{d.year}年{d.month:02d}月{d.day:02d}日"


def tempty(d):
    return fx("tdnet_empty.html").replace("2026年12月13日", tdate(d))


def tpage(d, page, total, per=100, code="9999", next_page="auto", shown=None):
    if total == 0:
        return tempty(d)
    first, last = (page - 1) * per + 1, min(page * per, total)
    rows = "".join(
        f'<tr><td>10:00</td><td>{code}0</td><td>社</td><td><a href="1401{d:%Y%m%d}{i:06d}.pdf">開示{i}</a></td>'
        f"<td></td><td>東</td><td></td></tr>" for i in range(first, (shown or last) + 1))
    nxt = (page + 1 if last < total else None) if next_page == "auto" else next_page
    link = f"I_list_{nxt:03d}_{d:%Y%m%d}.html" if nxt else ""
    return (f'<div id="kaiji-date-1">{tdate(d)}</div><div id="kaiji-text-1">に開示された情報</div>'
            f'<div class="kaijiSum">{first}～{last}件&nbsp;/&nbsp;全{total}件</div>'
            f'<div class="pager-R" onClick="pager(\'{link}\')"></div><table id="main-list-table">{rows}</table>')


def tparse(url):
    m = re.search(r"I_list_(\d{3})_(\d{8})", url)
    return int(m[1]), datetime.strptime(m[2], "%Y%m%d").date()


def tdnet(handler, **kw):
    c, tr = client(lambda u: handler(*tparse(u)))
    return TdnetSource(c, replace(CFG.sources["tdnet"], **kw)), tr


def test_tdnet_fixture():
    p = parse_tdnet(fx("tdnet_page.html"), D, 1)
    assert (p.rows, p.total, p.next_page) == (3, 3, None)
    a, b = p.events
    assert (a.code, a.has_xbrl, a.has_update_history, a.listing_exchange) == ("9999", True, False, "東")
    assert a.url == "https://www.release.tdnet.info/inbs/140120261214000001.pdf"
    assert a.event_type == "earnings_revision_up" and a.published_at == "2026-12-14T15:30:00"
    assert (b.code, b.has_xbrl, b.has_update_history) == ("999A", False, True)
    assert parse_tdnet(fx("tdnet_empty.html"), date(2026, 12, 13), 1).total == 0


@pytest.mark.parametrize("html", [
    "<html><body>maintenance</body></html>",
    fx("tdnet_page.html").replace("main-list-table", "other"),
    fx("tdnet_page.html").replace("kaijiSum", "other"),
    fx("tdnet_page.html").replace("15:30", "xx"),
    fx("tdnet_page.html").replace('<td class="kjPlace">東</td>', ""),
    fx("tdnet_empty.html"),  # 別の日
])
def test_tdnet_layout_change(html):
    with pytest.raises(ParseError):
        parse_tdnet(html, D, 1)


def test_tdnet_full_pagination_27_pages():
    src, tr = tdnet(lambda p, d: ok(tpage(d, p, 2694)))
    res = src.fetch(req(), EventCache())
    assert res.status == FetchStatus.COMPLETE
    assert len(res.events) == 2694 and len(tr.calls) == 27 and res.requests == 27


def test_tdnet_empty_day_is_complete_and_404_fails():
    src, _ = tdnet(lambda p, d: ok(tempty(d)))
    assert src.fetch(req(), EventCache()).status == FetchStatus.COMPLETE
    src, _ = tdnet(lambda p, d: Response(404))
    assert src.fetch(req(), EventCache()).status == FetchStatus.FAILED


@pytest.mark.parametrize("handler,kw", [
    (lambda p, d: ok(tpage(d, p, 500)), {"max_pages_per_day": 3}),
    (lambda p, d: ok(tpage(d, p, 500)), {"max_events_per_day": 250}),
    (lambda p, d: ok(tpage(d, 1, 500)), {}),  # 反復ページ
    (lambda p, d: ok(tpage(d, p, 500, next_page=None)), {}),  # 総件数に届かない
    (lambda p, d: ok(tpage(d, p, 50, shown=40)), {}),
    (lambda p, d: ok(tpage(d, p, 300 if p == 1 else 301)), {}),
    (lambda p, d: ok(tpage(d, p, 300) if p == 1 else "<html/>"), {}),
])
def test_tdnet_truncation(handler, kw):
    src, _ = tdnet(handler, **kw)
    cache = EventCache()
    res = src.fetch(req(today=D + timedelta(days=1)), cache)
    assert res.status == FetchStatus.TRUNCATED
    assert cache.get_day("tdnet", D) is None


def test_tdnet_truncation_degrades_enrich():
    src, _ = tdnet(lambda p, d: ok(tpage(d, 1, 300) if d == D else tempty(d)))
    out = api.enrich(pd.DataFrame({"code": ["9999"], "z_turnover_60": [3.0]}), D, sources=[src], today=D)
    assert out.outcome.status == "degraded" and out.outcome.reasons == ("events_truncated",)


def test_tdnet_cache_only_closed_days():
    src, tr = tdnet(lambda p, d: ok(tpage(d, p, 5)))
    cache = EventCache()
    start = D - timedelta(days=4)
    src.fetch(req(start=start), cache)
    assert len(tr.calls) == 5 and cache.get_day("tdnet", D) is None
    cache = EventCache.from_bytes(cache.to_bytes())
    nxt = D + timedelta(days=1)
    res = src.fetch(req(codes=("9998",), start=start + timedelta(days=1), end=nxt), cache)
    assert res.cache_hits == 3 and len(tr.calls) == 7
    res = src.fetch(req(start=start), cache)
    assert len(res.events) == 25


def test_tdnet_partial_and_out_of_range():
    src, _ = tdnet(lambda p, d: Response(404) if d == D else ok(tempty(d)))
    assert src.fetch(req(start=D - timedelta(days=2)), EventCache()).status == FetchStatus.PARTIAL
    src, tr = tdnet(lambda p, d: ok(tempty(d)))
    late = D + timedelta(days=25)
    res = src.fetch(req(start=D - timedelta(days=20), today=late, full=True), EventCache())
    assert res.out_of_range and tr.calls == []
    res = src.fetch(req(start=D - timedelta(days=20), today=late), EventCache())
    assert res.status == FetchStatus.PARTIAL and len(tr.calls) == 6


def test_tdnet_layout_change_trips_breaker():
    src, tr = tdnet(lambda p, d: ok("<html>new layout</html>"))
    res = src.fetch(req(start=D - timedelta(days=20)), EventCache())
    assert res.status == FetchStatus.FAILED and len(tr.calls) == 3


# ------------------------------------------------------------ 株探 合成ページ

def kpage(code, page, items, last=1, month=None):
    q = f"code={code}&amp;nmode=0" + (f"&amp;date={month}" if month else "")
    head = f'<link rel="canonical" href="https://kabutan.jp/stock/news?{q}"><div id="news_contents">'
    pager = ""
    if last > 1:
        lis = "".join(f"<li><strong>{i}</strong></li>" if i == page else f'<li><a href="?{q}&amp;page={i}">{i}</a></li>'
                      for i in range(1, last + 1))
        pager = f'<div class="pagination"><ul>{lis}</ul></div>'
    body = ""
    if items:
        body = '<table class="s_news_list">' + "".join(
            f'<tr><td>{at:%y/%m/%d}&nbsp;{at:%H:%M}</td><td>材料</td>'
            f'<td><a href="/stock/news?code={code}&b=n{at:%Y%m%d%H%M}">記事{at:%m%d%H%M}</a></td></tr>'
            for at in items) + "</table>"
    return f"{head}{pager}\n<!-- news start -->\n{body}\n<!-- news end -->\n</div>"


def ksite(items, per=3):
    """items: 新しい順の日時。"""
    def handler(url):
        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        month, page = q.get("date"), int(q.get("page", 1))
        sel = [i for i in items if not month or f"{i:%Y%m}00" == month]
        last = max(1, -(-len(sel) // per))
        return ok(kpage(q["code"], page, sel[(page - 1) * per:page * per], last, month))
    return handler


def daily_items(n, end=D):
    return [datetime(end.year, end.month, end.day, 10) - timedelta(days=i) for i in range(n)]


def kabutan(handler, **kw):
    c, tr = client(handler)
    return KabutanSource(c, replace(CFG.sources["kabutan"], **kw)), tr


def test_kabutan_fixture():
    p = parse_kabutan(fx("kabutan_page.html"), "9999", 1)
    assert (len(p.events), p.next_page, p.last_page) == (3, 2, 5)
    assert p.events[0].url == "https://kabutan.jp/stock/news?code=9999&b=n202612140001"
    assert p.events[0].published_at == "2026-12-14T15:40:00"
    assert p.events[1].source_category == "開示"
    evs, rejected = sanitize(p.events)
    assert rejected == 1 and evs[2].url == ""
    assert parse_kabutan(fx("kabutan_empty.html"), "9999", 1).events == ()


def test_same_disclosure_deduplicated():
    t = parse_tdnet(fx("tdnet_page.html"), D, 1).events
    k = parse_kabutan(fx("kabutan_page.html"), "9999", 1).events
    out, removed = dedupe([*k, *t])
    assert removed == 1
    assert [e.source for e in out if "140120261214000001" in e.url] == ["tdnet"]


@pytest.mark.parametrize("html", [
    "<html><body>new</body></html>",
    fx("kabutan_page.html").replace("s_news_list", "other"),
    fx("kabutan_page.html").replace("26/12/14", "12-14"),
    fx("kabutan_page.html").replace("code=9999&amp;nmode=0\"", "code=1111\""),
    fx("kabutan_empty.html").replace("<!-- news start -->", ""),
    fx("kabutan_empty.html").replace("<!-- news end -->", "<p>?</p><!-- news end -->"),
])
def test_kabutan_layout_change(html):
    with pytest.raises(ParseError):
        parse_kabutan(html, "9999", 1)


def test_kabutan_stops_before_window():
    src, tr = kabutan(ksite(daily_items(60)))
    res = src.fetch(req(start=D - timedelta(days=7)), EventCache())
    assert res.status == FetchStatus.COMPLETE and len(res.events) == 8
    assert len(tr.calls) == 3 and all("date=" not in u for u in tr.urls)
    assert tr.calls[0][1]["Cookie"] == "shared_perpage=50"


def test_kabutan_end_of_list_and_empty():
    src, _ = kabutan(ksite(daily_items(4)))
    assert len(src.fetch(req(start=D - timedelta(days=20)), EventCache()).events) == 4
    src, _ = kabutan(ksite([]))
    assert src.fetch(req(), EventCache()).status == FetchStatus.COMPLETE


def test_kabutan_truncation():
    src, _ = kabutan(ksite(daily_items(60)), max_pages_per_code=2)
    cache = EventCache()
    res = src.fetch(req(start=D - timedelta(days=20)), cache)
    assert res.status == FetchStatus.TRUNCATED and len(res.events) == 6
    assert cache.get_code("kabutan", "9999") is None
    src, _ = kabutan(lambda u: ok(kpage("9999", 1, daily_items(3), last=5)))
    res = src.fetch(req(start=D - timedelta(days=20)), EventCache())
    assert res.status == FetchStatus.TRUNCATED and "repeated" in res.details[0]


def test_kabutan_incremental_cache():
    items = daily_items(40, D + timedelta(days=2))
    src, tr = kabutan(ksite(items[2:]))
    cache = EventCache()
    src.fetch(req(start=D - timedelta(days=20)), cache)
    cov = cache.get_code("kabutan", "9999")
    assert cov.end == D - timedelta(days=1) and len(tr.calls) == 8

    cache = EventCache.from_bytes(cache.to_bytes())
    nxt = D + timedelta(days=2)
    src, tr = kabutan(ksite(items))
    res = src.fetch(req(start=nxt - timedelta(days=20), end=nxt), cache)
    assert len(tr.calls) == 2 and len(res.events) == 21
    # 覆われた過去期間は通信しない
    res = src.fetch(req(start=D - timedelta(days=10), end=D, today=nxt), cache)
    assert res.cache_hits == 1 and len(tr.calls) == 2 and len(res.events) == 11


def test_kabutan_archive_for_older_window():
    src, tr = kabutan(ksite(daily_items(60), per=50), availability_days=60)
    end = date(2026, 12, 3)
    res = src.fetch(req(start=date(2026, 11, 13), end=end, today=D), EventCache())
    assert res.status == FetchStatus.COMPLETE and len(res.events) == 21
    assert [parse_qs(urlsplit(u).query)["date"][0] for u in tr.urls] == ["20261200", "20261100"]


def test_kabutan_block_single_request():
    src, tr = kabutan(lambda u: Response(405, headers={"x-amzn-waf-action": "captcha"}))
    res = src.fetch(req(codes=[str(1000 + i) for i in range(50)]), EventCache())
    assert res.status == FetchStatus.BLOCKED and len(tr.calls) == 1 and res.attempts == 1


def test_kabutan_per_code_gap():
    site = ksite(daily_items(2))
    src, _ = kabutan(lambda u: Response(302, headers={"Location": "http://kabutan.jp/stock/"})
                     if "1111" in u else site(u))
    res = src.fetch(req(codes=("9999", "1111")), EventCache())
    assert res.status == FetchStatus.PARTIAL
    assert res.status_for("9999") == FetchStatus.COMPLETE and res.status_for("1111") == FetchStatus.FAILED


def test_budget_exhaustion_is_truncated():
    src, tr = kabutan(ksite(daily_items(1)), budget_seconds=7)
    res = src.fetch(req(codes=[str(1000 + i) for i in range(10)]), EventCache())
    assert res.status == FetchStatus.TRUNCATED and len(tr.calls) == 3


def test_regeneration_shares_block_and_limit():
    frame = pd.DataFrame({"code": ["9999", "9998"], "z_turnover_60": [3.0, 4.0]})
    cache = None
    calls = 0
    for i in range(4):
        src, tr = kabutan(lambda u: Response(405))
        out = api.carry_over(frame, frame.iloc[:0], D - timedelta(days=i), sources=[src], cache=cache, today=D)
        cache, calls = out.cache, calls + len(tr.calls)
        assert out.outcome.reasons == ("events_blocked",)
    assert calls == 1

    cfg = replace(CFG, regeneration_max_requests=3)
    cache, calls = None, 0
    for i in range(3):
        src, tr = kabutan(ksite(daily_items(1)))
        f = pd.DataFrame({"code": [f"100{i}", f"200{i}"], "z_turnover_60": [3.0, 4.0]})
        out = api.carry_over(f, f.iloc[:0], D, sources=[src], cache=cache, today=D, config=cfg)
        cache, calls = out.cache, calls + len(tr.calls)
    assert calls == 3 and out.outcome.reasons == ("events_truncated",)


# ------------------------------------------------------------ キャッシュ

def test_cache_bounds_and_corruption():
    assert EventCache.from_bytes(b"garbage").load_status == "discarded"
    assert EventCache.from_bytes(b"\x1f\x8b\x08broken").load_status == "discarded"
    cache = EventCache()
    for i in range(1, 60):
        d = D - timedelta(days=i)
        evs = [make_event("9999", "tdnet", datetime(d.year, d.month, d.day, 9), f"表題{i}-{j}" * 5, f"u{i}{j}")
               for j in range(20)]
        cache.put_day("tdnet", d, evs, D)
    cache.put_code("kabutan", "9999", D - timedelta(days=50), D, [], D)
    blob = cache.dump(D, 45, 10**7)
    assert blob == cache.to_bytes()
    back = EventCache.from_bytes(blob)
    assert len(back.days["tdnet"]) == 45
    assert back.get_code("kabutan", "9999").start == D - timedelta(days=45)
    small = EventCache.from_bytes(back.dump(D, 45, len(blob) // 2, {"kabutan": 0}))
    assert 0 < len(small.days["tdnet"]) < 45 and D - timedelta(days=1) in small.days["tdnet"]
    assert small.get_code("kabutan", "9999") is None
