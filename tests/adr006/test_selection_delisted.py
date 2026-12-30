from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from stockradar.core import calendar as cal
from stockradar.core.codec import read_csv
from stockradar.selection import api
from stockradar.selection.bundle import FILES, member_csv
from stockradar.selection.delisted import DelistedError, DelistedList, collect, parse_page
from stockradar.selection.delisted_source import bundled_seed
from stockradar.selection.http import FetchError, HttpBytesFetcher
from stockradar.store.fake import FakeStore

pytestmark = pytest.mark.unit

FX = Path(__file__).resolve().parents[1] / "fixtures" / "adr006" / "selection"
BASE = "https://www.jpx.co.jp/listing/stocks/delisted/"
IDX = BASE + "index.html"
CFG = api.load_universe_config()
DAY = date(2027, 1, 4)
FILLER = [str(6000 + i) for i in range(200)]
# 6044 は基準日より前、4722・3297 は 12 月、4420 は当日、4413 は予定
WATCH = ["6044", "4722", "3297", "4420", "4413"]


def fx(name):
    return (FX / name).read_bytes()


def before(**over):
    return api.FakeFetcher({IDX: fx("before_index.html"), BASE + "archives-01.html": fx("before_archives-01.html"),
                            **over})


def after(**over):
    return api.FakeFetcher({IDX: fx("after_index.html"), BASE + "archives-01.html": fx("after_archives-01.html"),
                            BASE + "archives-02.html": fx("after_archives-02.html"), **over})


def down():
    return api.FakeFetcher({IDX: FetchError("down")})


def store_with(slot="2027-01", as_of="2026-11-30", extra=WATCH):
    s = FakeStore()
    add_monthly(s, slot, as_of, extra)
    return s


def add_monthly(s, slot, as_of="2026-11-30", extra=WATCH):
    files = {FILES["core"]: member_csv({c: f"社{c}" for c in FILLER + list(extra)})}
    return s.put("monthly", slot, api.pack_monthly(files, {"jpx_as_of": as_of} if as_of else {}))


def stored(s):
    return DelistedList.from_bytes(s.read(s.get("delisted_list", "current")))


def kind(data, year=None):
    with pytest.raises(DelistedError) as e:
        parse_page(data, IDX, year)
    return e.value.kind


@pytest.mark.parametrize("make,n_calls", [(before, 1), (after, 2)])
def test_january_rollover_removes_december(make, n_calls):
    s, f = store_with(), make()
    o = api.run_patch(s, DAY, fetcher=f)
    assert o.reasons == ("ok",) and len(f.calls) == n_calls
    obj = s.get("universe_daily", "2027-01-04")
    m = s.get("monthly", "2027-01")
    assert obj.meta["monthly_slot"] == "2027-01" and obj.meta["monthly_id"] == m.id
    assert obj.meta["reasons"] == ["ok"] and obj.meta["removed"] == ["3297", "4420", "4722"]
    raw = s.read(obj)
    assert raw[:2] == b"\x1f\x8b"
    got = set(read_csv(raw)["code"])
    assert {"6044", "4413"} <= got and "4722" not in got
    assert "4413" in {r.code for r in stored(s).rows}  # 予定分も保存


def test_rollover_between_days_is_consistent():
    s = store_with()
    assert api.run_patch(s, DAY, fetcher=before()).reasons == ("ok",)
    o = api.run_patch(s, date(2027, 1, 6), fetcher=after())
    assert o.reasons == ("ok",) and "4413" in o.detail["removed"]


def test_multi_year_and_archive_numbers_from_selector():
    f = after()
    lst = collect(f, CFG.delisted, date(2025, 12, 1), DAY)
    assert lst.covered_from == date(2025, 1, 1) and BASE + "archives-02.html" in f.calls
    moved = fx("after_index.html").replace(b"archives-01.html", b"y2026.html")
    f2 = api.FakeFetcher({IDX: moved, BASE + "y2026.html": fx("after_archives-01.html")})
    assert "4722" in collect(f2, CFG.delisted, date(2026, 11, 30), DAY).between(date(2026, 12, 1), DAY)


def test_empty_new_year_page_is_valid():
    s = store_with()
    o = api.run_patch(s, DAY, fetcher=after(**{IDX: fx("after_index_empty.html")}))
    assert o.reasons == ("ok",) and o.detail["removed"] == ["3297", "4722"]


def test_columns_by_header():
    html = fx("after_index.html").decode()

    def swap(m):
        cells = re.findall(r"<t[hd].*?</t[hd]>", m.group(0), re.S)
        return "<tr>" + "".join(reversed(cells)) + "</tr>"

    swapped = re.sub(r"<tr>.*?</tr>", swap, html, flags=re.S).encode()
    assert parse_page(swapped, IDX).rows == parse_page(html.encode(), IDX).rows


@pytest.mark.parametrize("data,year,want", [
    (fx("after_index.html").decode().encode("cp932"), None, "decode"),
    (fx("not_found.html"), None, "structure"),
    (fx("after_index.html").replace("コード".encode(), "証券番号".encode()), None, "structure"),
    (fx("after_index.html").replace(b">4420<", b">44<"), None, "row"),
    (fx("after_index.html").replace(b"2027/01/04", b"2027/13/04"), None, "row"),
    (fx("after_index.html").replace(b">4420<", b">4413<"), None, "row"),
    (fx("after_index.html").replace(b"2027/01/04", b"2026/01/04"), None, "year_mismatch"),
    (fx("after_archives-01.html").replace(b"2026/12/23", b"2027/12/23"), 2026, "year_mismatch"),
    (fx("after_archives-01.html"), None, "year_mismatch"),
    (fx("after_archives-02.html"), 2026, "year_mismatch"),
    (fx("orphan_archives-10.html"), 2017, "year_mismatch"),
    (fx("orphan_archives-10.html"), 2004, "structure"),
    (fx("after_index.html").replace(b"/listing/stocks/delisted/archives-01.html", b"https://evil.example/x"),
     None, "structure"),
])
def test_parser_errors(data, year, want):
    assert kind(data, year) == want


def test_missing_year():
    for f, start, day in [(after(), date(2010, 1, 1), DAY), (before(), date(2026, 11, 30), date(2027, 3, 1))]:
        with pytest.raises(DelistedError) as e:
            collect(f, CFG.delisted, start, day)
        assert e.value.kind == "missing_year"


@pytest.mark.parametrize("make,want", [
    (down, "fetch"),
    (lambda: after(**{IDX: fx("not_found.html")}), "structure"),
    (lambda: after(**{BASE + "archives-01.html": fx("after_archives-01.html").replace(b">4722<", b">9999<")}),
     "vanished"),
])
def test_failures_fall_back_and_reach_daily(make, want):
    s = store_with()
    assert api.seed_delisted(s, fx("before_index.html"), fetched_on=date(2026, 12, 30)).reasons == ("ok",)
    o = api.run_patch(s, DAY, fetcher=make())
    assert o.status == "degraded" and o.reasons == ("delisted_source_stale",)
    assert o.detail["delisted"]["error"]["kind"] == want and "4722" in o.detail["removed"]
    assert stored(s).fetched_on == date(2026, 12, 30)
    u = api.resolve_universe(s, DAY)
    assert u.outcome.reasons == ("delisted_source_stale",) and "4722" not in set(u.frame["code"])


def test_stale_limit_and_no_list():
    s = store_with()
    o = api.run_patch(s, DAY, fetcher=down())
    assert o.reasons == ("delisted_unavailable",) and o.detail["removed"] == []
    api.seed_delisted(s)
    d5, d6 = cal.shift(date(2026, 12, 30), 5), cal.shift(date(2026, 12, 30), 6)
    assert api.run_patch(s, d5, fetcher=down()).reasons == ("delisted_source_stale",)
    o = api.run_patch(s, d6, fetcher=down())
    assert o.reasons == ("delisted_unavailable",) and "4722" in o.detail["removed"]


def test_acknowledged_removal():
    s = store_with()
    api.seed_delisted(s, fx("before_index.html"), fetched_on="2026-12-30")
    f = after(**{BASE + "archives-01.html": fx("after_archives-01.html").replace(b">4722<", b">9999<")})
    o = api.run_patch(s, DAY, fetcher=f, config={"delisted": {"acknowledged_removals": ["4722@2026-12-23"]}})
    assert o.reasons == ("ok",)


def test_excess_removal_fails_without_writing():
    s = FakeStore()
    files = {FILES["core"]: member_csv({c: "x" for c in FILLER[:50] + WATCH})}
    s.put("monthly", "2027-01", api.pack_monthly(files, {"jpx_as_of": "2026-11-30"}))
    n = len(s.writes)
    o = api.run_patch(s, DAY, fetcher=before())
    assert o.reasons == ("delisted_excess_removal",) and len(s.writes) == n


def test_seed():
    seed = bundled_seed()
    assert seed.fetched_on == date(2026, 12, 30) and seed.between(date(2026, 12, 1))["4722"] == date(2026, 12, 23)
    s = store_with()
    assert api.seed_delisted(s).reasons == ("ok",)
    assert api.seed_delisted(s).reasons == ("already_complete",)
    assert api.seed_delisted(s, fx("after_index.html")).reasons == ("invalid_request",)
    assert api.seed_delisted(s, b"<html/>", fetched_on=DAY).reasons == ("input_invalid",)
    o = api.seed_delisted(s, fx("after_index.html"), fx("after_archives-01.html"), fetched_on=DAY, replace=True)
    assert o.reasons == ("ok",) and stored(s).covered_from == date(2026, 1, 1)


def test_live_path_falls_back_to_bundled_seed(monkeypatch):
    monkeypatch.setattr("stockradar.selection.http.HttpBytesFetcher", lambda cfg: down())
    o = api.run_patch(store_with(), DAY)
    assert o.reasons == ("delisted_source_stale",) and "4722" in o.detail["removed"]


def test_rerun_patch():
    s = store_with()
    assert api.run_patch(s, DAY, fetcher=down()).reasons == ("delisted_unavailable",)
    assert api.run_patch(s, DAY, fetcher=before()).reasons == ("ok",)
    f = before()
    assert api.run_patch(s, DAY, fetcher=f).reasons == ("already_complete",) and not f.calls
    assert api.resolve_universe(s, DAY).outcome.reasons == ("ok",)


def test_rerun_patch_updates_meta_with_same_content():
    s = store_with()
    api.seed_delisted(s, fx("before_index.html"), fetched_on="2026-12-30")
    assert api.run_patch(s, DAY, fetcher=down()).reasons == ("delisted_source_stale",)
    first = read_csv(s.read(s.get("universe_daily", "2027-01-04")))
    assert api.run_patch(s, DAY, fetcher=before()).reasons == ("ok",)
    u = api.resolve_universe(s, DAY)
    assert u.outcome.reasons == ("ok",) and u.frame.equals(first)
    assert api.run_patch(s, DAY, fetcher=down(), force=True).reasons == ("delisted_source_stale",)
    assert api.run_patch(s, DAY, fetcher=before()).reasons == ("ok",)
    assert api.resolve_universe(s, DAY).outcome.reasons == ("ok",)
    n = len(s.writes)
    api.run_patch(s, DAY, fetcher=before(), force=True)
    assert len(s.writes) == n


def test_live_path_requires_registered_source():
    o = api.run_patch(store_with(), DAY, config={"http": {"allowed_hosts": ["www.jpx.co.jp", "evil.example"]}})
    assert o.reasons == ("preflight_failed",)


def test_past_rerun_keeps_newer_list():
    s = store_with()
    api.run_patch(s, date(2027, 1, 6), fetcher=after())
    api.run_patch(s, DAY, fetcher=after())
    assert stored(s).fetched_on == date(2027, 1, 6)


def test_legacy_bundle_infers_as_of():
    s = store_with(as_of=None)
    o = api.run_patch(s, DAY, fetcher=after())
    assert o.detail["jpx_as_of"] == "2026-11-30" and o.detail["jpx_as_of_inferred"]
    assert "4722" in o.detail["removed"]


def test_closed_day_and_storage_error():
    s = store_with()
    assert api.run_patch(s, date(2027, 1, 1), fetcher=down()).reasons == ("market_closed",)
    s.fail_on.add("get:delisted_list")
    assert api.run_patch(s, DAY, fetcher=before()).reasons == ("storage_error",)


def test_http_fetcher_retries():
    seq = [requests.ConnectionError("x"), 503, 200]

    def get(url, timeout):
        v = seq.pop(0)
        if isinstance(v, Exception):
            raise v
        return SimpleNamespace(status_code=v, content=b"ok", url=url)

    f = HttpBytesFetcher(CFG.http, get=get, sleep=lambda _: None)
    assert f(IDX) == b"ok"
    seq[:] = [404, 200]
    with pytest.raises(FetchError):
        f(IDX)
    assert seq == [200]
    with pytest.raises(FetchError):
        f("https://evil.example/")
