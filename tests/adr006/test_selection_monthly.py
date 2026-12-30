from __future__ import annotations

import io
import sys
import types
import zipfile
from datetime import date

import numpy as np
import pandas as pd
import pytest

from stockradar.core.codec import read_csv, sha256
from stockradar.core.outcome import PipelineError
from stockradar.prices.series import PriceSeries
from stockradar.selection import api
from stockradar.selection.bundle import FILES, infer_jpx_as_of, jpx_as_of, member_csv
from stockradar.selection.common import add_months, month_end
from stockradar.selection.config import load_universe_config
from stockradar.selection.fake import FakeUniverseFetch, FakeUniverseResult
from stockradar.selection.listing import listing_from_bytes, listing_from_frame
from stockradar.selection.rules import check_gates, observe
from stockradar.store.fake import FakeStore

pytestmark = pytest.mark.unit

M = 1_000_000
JAN = date(2027, 1, 1)
LOOSE = {"gates": {"max_fetch_failure_ratio": 1, "max_net_change_ratio": 1, "max_gross_churn_ratio": 1,
                   "max_persistent_exempt_ratio": 0}}
BASE = "https://www.jpx.co.jp/listing/stocks/delisted/"


def codes(n, start=2000):
    return [str(start + i) for i in range(n)]


def listing(cs, month=JAN, back=2):
    return api.Listing(month_end(add_months(month, -back)), {c: f"会社{c}" for c in cs})


def legacy(store, slot, core, ipo=(), illiquid=(), manifest=None):
    files = {FILES[k]: member_csv({c: f"会社{c}" for c in v})
             for k, v in (("core", core), ("ipo", ipo), ("illiquid", illiquid))}
    return store.put("monthly", slot, api.pack_monthly(files, manifest or {}))


def run(store, values, month=JAN, **kw):
    kw.setdefault("listing", listing(values, month))
    kw.setdefault("fetch", FakeUniverseFetch(values))
    return api.run_monthly(store, month, **kw)


def members(res, k="core"):
    return set(read_csv(res.files[FILES[k]])["code"])


def evidence(store, obj):
    return read_csv(api.monthly_bundle(store, obj).evidence).set_index("code")


def page(rows):
    body = "".join(f"<tr><td>{d}</td><td>社</td><td>{c}</td><td>プライム</td><td>理由</td></tr>" for d, c in rows)
    head = "".join(f"<th>{h}</th>" for h in ("上場廃止日", "銘柄名", "コード", "市場区分", "上場廃止理由"))
    return api.FakeFetcher({BASE + "index.html": (
        '<select class="backnumber"><option value="index.html" selected>2026年</option></select>'
        f"<table><tr>{head}</tr>{body}</table>")})


def test_config_matches_plan():
    c = load_universe_config()
    assert (c.selection.enter_turnover_yen, c.selection.exit_turnover_yen) == (20 * M, 16 * M)
    assert (c.selection.min_history_bars, c.selection.turnover_window, c.selection.max_carry_months) == (252, 60, 2)
    assert (c.gates.max_fetch_failure_ratio, c.gates.max_net_change_ratio, c.gates.max_gross_churn_ratio) == (
        0.005, 0.08, 0.12)
    assert (c.freshness.grace_sessions, c.delisted.max_removal_ratio, c.delisted.max_stale_sessions) == (5, 0.02, 5)


@pytest.mark.parametrize("bad", [{"selection": {"exit_turnover_yen": 30 * M}}, {"gates": {"max_net_change_ratio": 8}},
                                 {"selection": {"typo": 1}}, {"listing": {"page_url": "http://evil.example/"}}])
def test_invalid_config(bad):
    r = run(FakeStore(), {"1301": 30 * M}, config=bad)
    assert r.outcome.reasons == ("preflight_failed",)


def test_output_format_and_asof():
    s = FakeStore()
    f = FakeUniverseFetch({"1301": 30 * M, "130A": 5 * M, "1302": (30 * M, 251)})
    lst = api.Listing(date(2026, 11, 30), {"1301": "ＡＢＣホールディングス", "130A": "b", "1302": "c"})
    r = api.run_monthly(s, date(2027, 1, 15), fetch=f, listing=lst)
    assert r.outcome.status == "success" and r.obj.slot == "2027-01"
    assert f.calls[0][1] == date(2026, 12, 30)
    assert set(r.files) == {f"equity_domestic_{k}_with_name.csv" for k in ("core", "ipo", "illiquid")}
    raw = r.files[FILES["core"]]
    assert raw.startswith(b"\xef\xbb\xbfcode,name,kabutan_main,kabutan_chart,kabutan_news,minkabu,buffett,yahoo\n")
    assert read_csv(raw)["name"][0] == "ABCﾎｰﾙﾃﾞｨﾝｸﾞｽ"
    assert members(r, "ipo") == {"1302"} and members(r, "illiquid") == {"130A"}
    assert api.monthly_files(s, r.obj) == r.files
    m = api.monthly_bundle(s, r.obj).manifest
    assert m["jpx_as_of"] == "2026-11-30" and m["asof"] == "2026-12-30" and r.obj.meta["jpx_as_of"] == "2026-11-30"


def test_empty_member_keeps_header():
    r = run(FakeStore(), {"1301": 30 * M})
    assert list(read_csv(r.files[FILES["ipo"]]).columns)[:2] == ["code", "name"]


def test_hysteresis_boundaries():
    s = FakeStore()
    legacy(s, "2026-12", ["1001", "1002", "1003"], illiquid=["1004", "1005"])
    r = run(s, {"1001": 16 * M, "1002": 16 * M - 1, "1003": 18 * M, "1004": 20 * M, "1005": 20 * M - 1,
                "1006": 18 * M}, config=LOOSE)
    assert members(r) == {"1001", "1003", "1004"}
    ev = evidence(s, r.obj)
    assert ev.loc["1001", "reason"] == "retained" and ev.loc["1002", "reason"] == "below_exit"
    assert ev.loc["1004", "reason"] == "entered" and ev.loc["1006", "prev_membership"] == "none"


def test_no_prior_uses_entry_only():
    r = run(FakeStore(), {"1001": 18 * M, "1002": 20 * M})
    assert r.outcome.reasons == ("ok",) and members(r) == {"1002"}


def test_rerun_is_idempotent_and_replace_is_explicit():
    s = FakeStore()
    legacy(s, "2026-12", ["1001"], illiquid=["1002"])
    first = run(s, {"1001": 30 * M, "1002": 30 * M}, config=LOOSE)
    n = len(s.writes)
    f = FakeUniverseFetch({"1001": 30 * M, "1002": 18 * M})
    again = run(s, f.values, fetch=f, config=LOOSE)
    assert again.outcome.reasons == ("already_complete",) and again.obj == first.obj and again.files == first.files
    assert not f.calls and len(s.writes) == n
    assert run(s, f.values, replace="0" * 64).outcome.reasons == ("storage_conflict",)
    same = run(s, {"1001": 30 * M, "1002": 30 * M}, config=LOOSE, replace=first.obj.sha256)
    assert same.outcome.status == "success"
    # 置換でも前回所属は前月から取る
    cur = s.get("monthly", "2027-01")
    rep = run(s, f.values, config=LOOSE, replace=cur.sha256)
    assert members(rep) == {"1001"} and s.get_by_id(cur.id).status == "superseded"


def test_same_inputs_same_bytes():
    vals = {c: 30 * M for c in codes(5)}
    a = run(FakeStore(), vals, dry_run=True).outcome.detail["bundle_sha256"]
    b = run(FakeStore(), dict(reversed(vals.items()))).obj.sha256
    assert a == b


def test_gap_uses_older_month_degraded():
    s = FakeStore()
    legacy(s, "2026-10", ["1001"])
    legacy(s, "2027-02", ["1002"])
    r = run(s, {"1001": 18 * M, "1002": 18 * M})
    assert r.outcome.reasons == ("universe_prev_missing",) and members(r) == {"1001"}
    assert r.outcome.detail["prev_slot"] == "2026-10"


def test_carry_forward_two_months():
    s = FakeStore()
    legacy(s, "2026-12", ["1001", "1002"])
    vals = {"1001": None, "1002": 30 * M, "1003": None}
    got = []
    for i in range(4):
        r = run(s, vals, add_months(JAN, i), config=LOOSE)
        ev = evidence(s, r.obj)
        got.append((ev.loc["1001", "membership"], ev.loc["1001", "reason"], ev.loc["1001", "fail_months"]))
        assert ev.loc["1003", "membership"] == "excluded"
        assert "1001" not in members(r, "ipo")
        if i == 0:
            assert r.outcome.reasons == ("universe_fetch_carried",)
    assert got == [("core", "fetch_failed_carried", "1"), ("core", "fetch_failed_carried", "2"),
                   ("excluded", "fetch_failed_expired", "3"), ("excluded", "fetch_failed_excluded", "4")]
    r = run(s, {**vals, "1001": 30 * M}, add_months(JAN, 4), config=LOOSE)
    assert evidence(s, r.obj).loc["1001", "fail_months"] == "0"


def test_retry_and_regressed_history():
    s = FakeStore()
    legacy(s, "2026-12", ["1001", "1002"])
    f = FakeUniverseFetch({"1001": None, "1002": (30 * M, 10)})

    def flaky(cs, asof, provider, min_bars=300):
        if f.calls:
            f.values["1001"] = 30 * M
        return f(cs, asof, provider, min_bars)

    r = run(s, f.values, fetch=flaky, config={**LOOSE, "selection": {"retry_max_ratio": 1, "fetch_retries": 1}})
    assert f.calls[1][0] == ["1001"]
    ev = evidence(s, r.obj)
    assert ev.loc["1001", "reason"] == "retained"
    assert ev.loc["1002", "reason"] == "fetch_failed_carried" and "history_regressed" in ev.loc["1002", "fetch_detail"]


def _summary(failed=0, added=0, removed=0):
    return {"fetch_failed_counted": failed, "evaluated": 1000, "prev_core": 100, "added": added, "removed": removed}


@pytest.mark.parametrize("kw,failed", [
    ({"failed": 5}, []), ({"failed": 6}, ["fetch_failure"]),
    ({"added": 8}, []), ({"added": 9}, ["net_change"]), ({"removed": 9}, ["net_change"]),
    ({"added": 6, "removed": 6}, []), ({"added": 7, "removed": 6}, ["gross_churn"]),
])
def test_gate_boundaries(kw, failed):
    g = check_gates(_summary(**kw), True, load_universe_config().gates)
    assert [x["gate"] for x in g if not x["passed"]] == failed


def test_gate_failure_saves_candidate_and_approval_commits_it():
    s = FakeStore()
    cs = codes(20)
    legacy(s, "2026-12", cs[:10], illiquid=cs[10:])
    vals = {c: 30 * M for c in cs}
    dry = run(s, vals, dry_run=True)
    assert dry.outcome.failed and s.get("monthly_candidate", "2027-01") is None
    r = run(s, vals)
    assert r.outcome.reasons == ("universe_gate_failed",) and r.obj is None and r.files == {}
    assert s.get("monthly", "2027-01") is None
    h = r.outcome.detail["candidate_sha256"]
    assert s.get("monthly_candidate", "2027-01").sha256 == h == dry.outcome.detail["candidate_sha256"]
    assert run(s, vals, approve="f" * 64).outcome.reasons == ("invalid_request",)
    assert run(s, vals, approve="").outcome.reasons == ("invalid_request",)
    f = FakeUniverseFetch({})
    ok = run(s, vals, approve=h, fetch=f)
    assert ok.outcome.status == "success" and ok.obj.sha256 == h and ok.obj.meta["approved"] and not f.calls
    assert members(ok) == set(cs)
    assert run(s, vals, approve=h).outcome.reasons == ("already_complete",)


def test_new_candidate_invalidates_old_hash():
    s = FakeStore()
    cs = codes(20)
    legacy(s, "2026-12", cs[:10], illiquid=cs[10:])
    old = run(s, {c: 30 * M for c in cs}).outcome.detail["candidate_sha256"]
    new = run(s, {c: 40 * M for c in cs}).outcome.detail["candidate_sha256"]
    assert old != new and run(s, {}, listing=listing(cs), approve=old).outcome.failed
    prev = s.get("monthly", "2026-12")
    s.put("monthly", "2026-12", api.pack_monthly({FILES["core"]: member_csv({"2000": "x"})}, {}),
          expected=prev.sha256)
    assert run(s, {}, listing=listing(cs), approve=new).outcome.reasons == ("storage_conflict",)


def test_evidence_breakdown_matches_diff():
    s = FakeStore()
    cs = codes(100)
    legacy(s, "2026-12", cs[:50] + ["9999"], illiquid=cs[50:])
    vals = {c: 30 * M for c in cs[:50]} | {c: 5 * M for c in cs[50:]}
    vals.update({cs[0]: 1 * M, cs[60]: 50 * M, cs[61]: 50 * M})
    r = run(s, vals, config=LOOSE, delisted_fetcher=page([("2026/12/10", cs[1])]))
    ev = evidence(s, r.obj)
    assert set(ev.index) == set(cs) | {"9999"}
    sm = r.outcome.detail["summary"]
    before, after = set(cs[:50]) | {"9999"}, members(r)
    assert sum(sm["added_by_reason"].values()) == sm["added"] == len(after - before) == 2
    assert sum(sm["removed_by_reason"].values()) == sm["removed"] == len(before - after) == 3
    assert sm["removed_by_reason"] == {"below_exit": 1, "delisted": 1, "not_listed": 1}
    assert set(ev.index[ev["change"] == "removed"]) == before - after


def test_delisted_codes_do_not_trip_fetch_gate():
    s = FakeStore()
    cs = codes(400)
    legacy(s, "2026-12", cs)
    vals = {c: 30 * M for c in cs} | {c: None for c in cs[:8]}
    assert run(s, vals, dry_run=True).outcome.reasons[0] == "universe_gate_failed"
    rows = [("2026/12/15", c) for c in cs[:5]] + [("2027/01/01", c) for c in cs[5:8]]
    f = FakeUniverseFetch(vals)
    r = run(s, vals, fetch=f, delisted_fetcher=page(rows))
    assert r.outcome.reasons == ("ok",)
    assert not set(cs[:5]) & set(f.calls[0][0])
    sm = r.outcome.detail["summary"]
    assert sm["fetch_failed_exempt"] == {"delisted_after_asof": 3} and sm["by_reason"]["delisted"] == 5
    assert s.get("delisted_list", "current") is not None


def test_excess_delisting_in_monthly_fails():
    cs = codes(50)
    r = run(FakeStore(), {c: 30 * M for c in cs}, delisted_fetcher=page([("2026/12/15", c) for c in cs[:2]]))
    assert r.outcome.reasons == ("delisted_excess_removal",)


def test_persistent_failures_exempt_with_cap():
    s = FakeStore()
    cs = codes(400)
    legacy(s, "2026-12", cs[:390], ipo=cs[390:])
    vals = {c: 30 * M for c in cs} | {c: None for c in cs[390:392]}
    r = run(s, vals)
    assert r.outcome.reasons == ("ok",) and r.outcome.detail["summary"]["fetch_failed_exempt"] == {"persistent": 2}
    r2 = run(s, vals, add_months(JAN, 1))
    assert r2.outcome.reasons == ("ok",)
    many = vals | {c: None for c in cs[390:]}
    r3 = run(s, many, replace=None, month=add_months(JAN, 2), dry_run=True)
    assert r3.outcome.reasons[0] == "universe_gate_failed"
    s2 = FakeStore()
    legacy(s2, "2026-12", cs[:390], ipo=cs[390:])
    sm = run(s2, many, dry_run=True).outcome.detail["summary"]
    assert sm["fetch_failed_exempt"] == {"persistent": 2} and sm["fetch_failed_counted"] == 8


def test_no_data_is_distinguished_from_errors():
    s = FakeStore()
    cs = codes(400)
    legacy(s, "2026-12", cs[:390], ipo=[cs[390]])
    vals = {c: 30 * M for c in cs} | {cs[390]: (0, 0), cs[391]: (0, 0)}
    r = run(s, vals)
    assert r.outcome.reasons == ("ok",) and members(r, "ipo") == {cs[390], cs[391]}
    assert evidence(s, r.obj).loc[cs[391], "reason"] == "no_data"
    # 履歴があった銘柄の空応答は失敗
    r2 = run(s, vals | {cs[0]: (0, 0)}, add_months(JAN, 1))
    assert r2.outcome.reasons == ("universe_fetch_carried",) and cs[0] in members(r2)
    # 許容を超えた履歴なしは失敗に数える
    many = vals | {c: (0, 0) for c in cs[390:]}
    r3 = run(FakeStore(), many, dry_run=True)
    assert r3.outcome.reasons[0] == "universe_gate_failed"
    assert r3.outcome.detail["summary"]["fetch_failed_counted"] == 6


def test_dry_run_writes_nothing():
    s = FakeStore()
    r = run(s, {"1001": 30 * M}, dry_run=True, delisted_fetcher=page([]))
    assert r.outcome.status == "success" and r.obj is None and r.files and not s.writes


def test_errors_are_outcomes():
    s = FakeStore()
    assert run(s, {"1001": 30 * M}, listing=listing(["1001"], back=3)).outcome.reasons == ("input_invalid",)
    assert run(s, {"1001": 30 * M}, listing=listing(["1001"], back=0)).outcome.reasons == ("input_invalid",)
    assert run(s, {"1001": 1 * M}).outcome.reasons == ("universe_gate_failed",)
    assert api.run_monthly(s, "nope").outcome.reasons == ("invalid_request",)
    s.fail_on.add("put:monthly")
    assert run(s, {"1001": 30 * M}).outcome.reasons == ("storage_error",)


def test_lazy_default_fetch(monkeypatch):
    f = FakeUniverseFetch({"1001": 30 * M})
    seen = []
    mod = types.ModuleType("stockradar.prices.api")
    mod.YFinanceProvider = lambda: "yf"
    mod.fetch_for_universe = lambda cs, asof, p, min_bars=300, now=None: seen.append((p, min_bars, now)) or f(cs, asof, p)
    mod.settled_session = lambda now: now.date()
    monkeypatch.setitem(sys.modules, "stockradar.prices.api", mod)
    from datetime import datetime, timezone
    now = datetime(2027, 1, 1, 2, tzinfo=timezone.utc)
    assert run(FakeStore(), f.values, fetch=None).outcome.reasons == ("invalid_request",)
    early = datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert run(FakeStore(), f.values, fetch=None, now=early).outcome.reasons == ("invalid_request",)
    assert run(FakeStore(), f.values, fetch=None, now=now).outcome.status == "success"
    assert seen == [("yf", 300, now)]


def test_observe_uses_actual_turnover_and_cuts_at_asof():
    cfg = load_universe_config().selection
    idx = pd.bdate_range(end="2027-01-05", periods=300)
    bars = pd.DataFrame({"Open": 50.0, "High": 50.0, "Low": 50.0, "Close": 50.0, "Volume": 1000.0}, index=idx)
    ones = np.ones(300)
    ser = PriceSeries("1001", bars, ones * 2, ones, date(2027, 1, 5))
    o = observe(FakeUniverseResult("ok", ser), date(2026, 12, 30), cfg)
    assert o.last_bar == date(2026, 12, 30) and o.median == 100_000
    assert not observe(FakeUniverseResult("ok", None), date(2026, 12, 30), cfg).ok
    assert not observe(None, date(2026, 12, 30), cfg).ok


# ---- 銘柄一覧
def jpx_frame():
    return pd.DataFrame({"日付": [20261130] * 4, "コード": [1301, "130A", 25935, 1305],
                         "銘柄名": ["極洋", "x", "優先", "etf"],
                         "市場・商品区分": ["プライム（内国株式）", "グロース（内国株式）", "プライム（内国株式）", "ETF・ETN"]})


def test_listing_parsing_and_fetch():
    buf = io.BytesIO()
    jpx_frame().to_excel(buf, index=False)
    lst = listing_from_bytes(buf.getvalue())
    assert lst.as_of == date(2026, 11, 30) and dict(lst.names) == {"1301": "極洋", "130A": "x"}
    url = load_universe_config().listing.page_url
    x = "https://www.jpx.co.jp/a/data_j.xlsx"
    lf = api.FakeFetcher({url: '<a href="/a/other.xlsx">o</a><a href="/a/data_j.xlsx">d</a>', x: buf.getvalue()})
    r = api.run_monthly(FakeStore(), JAN, fetch=FakeUniverseFetch({"1301": 30 * M, "130A": 30 * M}),
                        listing_fetcher=lf)
    assert members(r) == {"1301", "130A"}
    bad = api.run_monthly(FakeStore(), JAN, fetch=FakeUniverseFetch({}), listing_fetcher=api.FakeFetcher({}))
    assert bad.outcome.reasons == ("input_invalid",)


@pytest.mark.parametrize("mut", [
    lambda d: d.drop(columns="日付"), lambda d: d.drop(columns="市場・商品区分"),
    lambda d: d.assign(日付=[20261130, 20261031, 20261130, 20261130]),
    lambda d: d.assign(コード=[1301, 1301, 25935, 1305]), lambda d: d.assign(銘柄名=["", "x", "y", "z"]),
])
def test_listing_invalid(mut):
    with pytest.raises(PipelineError):
        listing_from_frame(mut(jpx_frame()))


# ---- zip
def test_zip_deterministic_and_checked():
    a = {FILES["core"]: b"code,name\n1301,x\n", FILES["ipo"]: b"code,name\n"}
    z1 = api.pack_monthly(a, {"k": 1, "j": 2})
    assert z1 == api.pack_monthly(dict(reversed(a.items())), {"j": 2, "k": 1})
    assert api.unpack_monthly(z1).files == a
    with pytest.raises(PipelineError):
        api.pack_monthly({}, {})
    with pytest.raises(PipelineError):
        api.unpack_monthly(b"junk")
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(z1)) as src, zipfile.ZipFile(buf, "w") as dst:
        for n in src.namelist():
            dst.writestr(n, b"tampered" if n == FILES["core"] else src.read(n))
    with pytest.raises(PipelineError):
        api.unpack_monthly(buf.getvalue())
    assert len(sha256(z1)) == 64


@pytest.mark.parametrize("built,want", [
    (date(2027, 1, 1), date(2026, 11, 30)), (date(2027, 1, 6), date(2026, 11, 30)),
    (date(2027, 1, 7), date(2026, 12, 31)), (date(2026, 9, 3), date(2026, 7, 31)),
])
def test_infer_jpx_as_of(built, want):
    assert infer_jpx_as_of(built) == want


def test_jpx_as_of_sources():
    o = legacy(FakeStore(), "2026-07", ["1301"])
    assert jpx_as_of(o, {}) == (date(2026, 5, 31), True)
    assert jpx_as_of(o, {"monthly_tag": "monthly-20260716-1", "snapshot_date": "2026-07-01"}) == (
        date(2026, 6, 30), True)
    assert jpx_as_of(o, {"jpx_as_of": "2026-06-30"}) == (date(2026, 6, 30), False)
