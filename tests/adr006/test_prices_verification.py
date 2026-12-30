"""確定済みの営業日だけを取り込むこと、未照合の扱い、上場廃止を根拠にした旧データ扱い。"""
from __future__ import annotations

import ast
from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np
import pytest

from stockradar.core import calendar as cal
from stockradar.core.outcome import PipelineError
from stockradar.prices import api
from stockradar.prices.config import to_day
from stockradar.prices.overrides import load_overrides
from tests.fixtures.adr006.prices import synth as s

pytestmark = pytest.mark.unit
D = s.DAYS
SYMS = ["1475.T", "^N225", "1306.T", "1308.T", "1348.T"]
BOOM = api.FetchResult("error", None, "boom")


def jst(day, h, m=0):
    return datetime.combine(day, time(h, m), cal.JST)


def idx(p, day, store=None, **kw):
    p.now = day
    kw.setdefault("now", s.evening(day))
    kw.setdefault("overrides", [])
    return api.update_index(store, day, p, sleep=lambda _: None, config=s.CFG, **kw)


def idx_raw(n=60):
    return {k: s.bars(n, 2500) for k in SYMS}


# ---- 確定時刻

def test_settled_session():
    d = date(2026, 12, 29)
    assert cal.settle_time(d, 15) == jst(d, 15, 45)
    assert api.settled_session(jst(d, 15, 44)) == date(2026, 12, 28)
    assert api.settled_session(jst(d, 15, 45)) == d
    assert api.settled_session(jst(date(2027, 1, 2), 12)) == date(2026, 12, 30)
    with pytest.raises(PipelineError, match="invalid_request"):
        api.settled_session(datetime(2026, 12, 29, 18))


@pytest.mark.parametrize("now", [jst(D[40], 12), datetime.combine(D[40], time(18))])
def test_unsettled_or_naive_is_rejected(now):
    p = s.provider({"1000": s.bars(60), **idx_raw()})
    assert s.update(None, ["1000"], D[40], p, now=now).outcome.reasons == ("invalid_request",)
    assert idx(p, D[40], now=now).outcome.reasons == ("invalid_request",)
    with pytest.raises(PipelineError, match="invalid_request"):
        api.fetch_for_universe(["1000"], D[40], p, 20, now=now, config=s.CFG, overrides=[])
    assert not p.calls


def test_bars_after_limit_are_dropped_after_unadjusting():
    raw = s.split(s.bars(60), 41, 2.0)
    p = s.provider({"1000": raw}, {"1000": [(D[41], "split", 2.0), (D[45], "dividend", 10.0)]})
    morning = jst(D[41], 11)
    r = s.update(None, ["1000"], D[40], p, today=D[59], now=morning)
    assert r.store.last_date() == D[40] == r.store.settled_through()
    assert r.store.actions("1000") == [] and r.report["ingest"]["unsettled_dropped"] == 21
    np.testing.assert_allclose(s.close(r.store, "1000", D[40]), raw["Close"].iloc[:41], rtol=1e-9)
    b = s.build(["1000"], p, D[59], now=morning)
    assert b.store.last_date() == D[40] and b.report["unsettled_dropped"] == 21


def test_store_rejects_bars_beyond_settled():
    st = s.build(["1000"], s.provider({"1000": s.bars(40)}), D[39]).store
    state = st._state().copy()
    state.meta["settled_through"] = str(to_day(D[30]))
    with pytest.raises(PipelineError, match="price_store_corrupt"):
        api.PriceStore(state).to_bytes()


def test_fetch_goes_through_single_entry():
    root = Path(api.__file__).parent
    banned = {"safe_fetch", "parse_frame", "parse_result"}
    for f in root.glob("*.py"):
        if f.name in ("ingest.py", "provider.py", "adjust.py"):
            continue
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            name = n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute) else \
                n.name if isinstance(n, ast.alias) else None
            assert name not in banned, f"{f.name}: {name}"
            if isinstance(n, ast.Attribute) and n.attr == "fetch":
                assert isinstance(n.value, ast.Name) and n.value.id == "self", f"{f.name}:{n.lineno}"


# ---- 未照合

def setup(n=3, acts=None):
    raw = {str(1000 + i): s.bars(80) for i in range(n)}
    p = s.provider(raw, acts)
    return raw, p, s.build(raw, p, D[50]).store


def bump(df, i, k=1.01):
    out = df.copy()
    out.iloc[i, :4] *= k
    return out


def fail_full(codes=("1000",), shape=lambda f: BOOM):
    syms = {c + ".T" for c in codes}
    return lambda sym, start, f: shape(f) if sym in syms and start <= s.START else f


def disputed(k=1.01):
    raw, p, st = setup()
    p.set("1000", bump(raw["1000"], 45, k))
    p.hook = fail_full()
    return raw, p, s.update(st, raw, D[50], p)


def test_unresolved_mismatch_excludes_even_with_bar():
    raw, p, r = disputed()
    assert r.excluded == {"1000": "unverified"} and r.outcome.reasons == ("price_unverified",)
    assert sum(1 for _, start in p.calls if start <= s.START) == 1 + 3  # 構築 + 取り直し + 再試行 2 回
    m = r.store.mismatches()[0]
    assert (m["kind"], m["first"], m["since"], m["cause"]) == ("price_mismatch", str(D[45]), str(D[50]),
                                                               "refresh_error")
    assert m["observed_bars"][0][0] == str(D[45])
    st = api.PriceStore.from_bytes(r.store.to_bytes())
    assert st.mismatches() == [m]
    assert st.load_view(["1000"], D[50]).unavailable == {"1000": "unverified"}
    assert "1000" in st.load_series(["1000"], D[44])
    assert st.load_range(["1000", "9999"], D[50]).blocked == {"1000": ((D[45], "unverified"),)}
    # 同じ入力の再実行は同じストア
    again = s.update(st, raw, D[50], p)
    assert again.store.to_bytes() == st.to_bytes()


@pytest.mark.parametrize("attempt,how", [("normal", "refreshed"), ("replay", "refreshed"), ("replay", "agreed")])
def test_next_run_resolves(attempt, how):
    raw, p, r = disputed()
    p.hook = None
    if how == "agreed":
        p.set("1000", raw["1000"])
    u = s.update(r.store, raw, D[50], p, attempt=attempt)
    assert not u.excluded and not u.store.mismatches()
    assert u.report["unverified"]["resolved"][0]["resolution"] == how


def test_replay_keeps_retrying_unresolved():
    raw, p, r = disputed()
    p.calls.clear()
    u = s.update(r.store, raw, D[50], p, attempt="replay")
    assert u.excluded == {"1000": "unverified"} and all(c == ("1000.T",) for c, _ in p.calls) and p.calls


def test_partial_refetch_does_not_resolve():
    raw, p, st = setup()
    p.set("1000", bump(raw["1000"], 45))
    p.hook = fail_full(shape=lambda f: f.iloc[46:])
    r = s.update(st, raw, D[51], p)
    assert r.excluded == {"1000": "unverified"} and r.store.mismatches()[0]["cause"] == "mismatch_not_covered"
    assert r.store._state().series["1000"].days[-1] == to_day(D[50])


def test_action_mismatch_covers_all_history():
    raw, p, st = setup(acts={"1000": [(D[45], "dividend", 20.0)]})
    p.data["1000.T"] = s.provider({"1000": raw["1000"]}, {"1000": [(D[45], "dividend", 25.0)]}).data["1000.T"]
    p.hook = fail_full()
    r = s.update(st, raw, D[51], p)
    assert r.store.mismatches()[0]["affects_from"] is None
    assert r.store.load_view(["1000"], D[10]).unavailable == {"1000": "unverified"}


def test_unverified_counts_toward_limits_and_approval():
    raw, p, st = setup(12)
    bad = list(raw)[:10]
    for c in bad:
        p.set(c, bump(raw[c], 45))
    p.hook = fail_full(bad)
    assert "price_exclusions_exceeded" in s.update(st, raw, D[51], p).outcome.reasons
    r = s.update(st, raw, D[51], p, approval={"date": D[51], "max_count": 10})
    assert not r.outcome.failed and len(r.excluded) == 10


def test_unverified_moves_to_long_hold():
    raw, p, r = disputed()
    u = s.update(r.store, raw, D[60], p)
    assert u.store.mismatches()[0]["state"] == "long_hold" and u.excluded == {"1000": "long_hold"}
    assert "long_hold_weekly" in u.outcome.detail["notices"]
    p.hook = None
    assert not s.update(u.store, raw, D[61], p).store.mismatches()


def test_rotation_falls_back_to_incremental():
    raw, p, st = setup()
    p.hook = fail_full()
    r = s.update(st, raw, D[51], p, config=s.cfg(ingest={"rotation_days": 1}))
    assert not r.excluded and r.report["ingest"]["rotation_deferred"] == {"1000": "refresh_error"}
    assert r.report["status"]["1000"]["verification"] == "verified"


def test_transient_error_reuses_settled_bar():
    raw, p, st = setup()
    p.errors = {"1000.T": None}
    r = s.update(st, raw, D[50], p)
    assert not r.excluded and r.report["status"]["1000"]["verification"] == "reused"


def decision(kind, r, **kw):
    return [{"code": "1000", "type": kind, "mismatch": r.store.mismatches()[0]["id"], "note": "n",
             "evidence": "e", **kw}]


def test_keep_stored_decision():
    raw, p, r = disputed()
    ov = decision("keep_stored", r)
    u = s.update(r.store, raw, D[51], p, overrides=ov)
    assert not u.excluded and u.store.mismatches()[0]["state"] == "kept"
    assert s.close(u.store, "1000", D[51]).iloc[45] == raw["1000"]["Close"].iloc[45]
    v = s.update(u.store, raw, D[52], p, overrides=ov)
    assert not v.excluded and not v.report["ingest"]["refetched"]
    p.set("1000", bump(raw["1000"], 45, 1.03))  # 別の観測は新しい食い違い
    assert s.update(v.store, raw, D[53], p, overrides=ov).excluded == {"1000": "unverified"}


def test_accept_refresh_decision():
    raw, p, st = setup()
    p.set("1000", s.jump(raw["1000"], 45, 0.5))
    r = s.update(st, raw, D[51], p)
    assert r.store.mismatches()[0]["cause"].startswith("gate_rejected")
    other = decision("accept_refresh", r, mismatch="other")
    assert s.update(r.store, raw, D[51], p, overrides=other).excluded == {"1000": "unverified"}
    u = s.update(r.store, raw, D[51], p, overrides=decision("accept_refresh", r))
    assert not u.store.mismatches() and u.report["unverified"]["resolved"][0]["resolution"] == "accept_refresh"


@pytest.mark.parametrize("e", [
    {"type": "keep_stored", "mismatch": "x"},
    {"type": "accept_refresh", "evidence": "e"},
    {"type": "accept_short_history", "evidence": "e", "max_missing": 0},
    {"type": "defer_build", "evidence": " "},
    {"type": "defer_build", "evidence": "e", "mismatch": "x"},
])
def test_decisions_need_evidence(e):
    with pytest.raises(PipelineError, match="preflight_failed"):
        load_overrides([{"code": "1000", "note": "n", **e}])


# ---- ベンチマーク

def test_required_benchmark_must_be_confirmed():
    p = s.provider(idx_raw())
    st = idx(p, D[50]).store
    p.errors = {"1475.T": None}
    assert "benchmark_missing" in idx(p, D[50], st).outcome.reasons
    r = idx(p, D[50], st, attempt="replay")
    assert not r.outcome.failed and r.report["status"]["1475.T"]["verification"] == "reused"
    p.errors, p.empty = {}, {"1475.T": None}
    assert "benchmark_missing" in idx(p, D[50], st, attempt="replay").outcome.reasons


def test_rejected_peer_is_unverified():
    raw = idx_raw()
    acts = {"1306.T": [(D[i], "dividend", 10.0) for i in (10, 20, 30)]}
    st = idx(s.provider(raw, acts), D[50]).store
    r = idx(s.provider(raw), D[51], st)
    assert not r.outcome.failed and r.report["status"]["1306.T"]["verification"] == "unverified"
    assert r.store.load_view(["1306.T"], D[51]).unavailable == {"1306.T": "unverified"}
    assert not idx(s.provider(raw, acts), D[52], r.store).store.mismatches()


def test_decisions_apply_after_failed_run():
    raw = {str(1000 + i): s.bars(80) for i in range(12)}
    bad = list(raw)[:10]
    st = s.build(raw, s.provider(raw, {c: [(D[i], "dividend", 10.0) for i in (10, 20, 45)] for c in bad}), D[50]).store
    p = s.provider(raw)
    r = s.update(st, raw, D[51], p)
    assert "price_exclusions_exceeded" in r.outcome.reasons and not r.store.mismatches()
    ov = [{"code": m["code"], "type": "keep_stored" if i % 2 else "accept_refresh", "mismatch": m["id"],
           "note": "n", "evidence": "e"} for i, m in enumerate(r.report["unverified"]["active"])]
    u = s.update(r.store, raw, D[51], p, overrides=ov)
    assert not u.excluded and not u.outcome.failed
    assert len(u.report["unverified"]["resolved"]) == 10
    assert [m["state"] for m in u.store.mismatches()] == ["kept"] * 5


@pytest.mark.parametrize("kind", ["keep_stored", "accept_refresh"])
def test_decision_recovers_required_benchmark(kind):
    raw = idx_raw()
    acts = {"1475.T": [(D[i], "dividend", 10.0) for i in (10, 20, 30)]}
    st = idx(s.provider(raw, acts), D[50]).store
    r = idx(s.provider(raw), D[51], st)
    assert "benchmark_missing" in r.outcome.reasons
    m = r.report["unverified"]["active"][0]
    ov = [{"code": m["code"], "type": kind, "mismatch": m["id"], "note": "n", "evidence": "e"}]
    u = idx(s.provider(raw), D[51], r.store, overrides=ov)
    assert not u.outcome.failed and u.report["unverified"]["resolved"][0]["resolution"] == kind
    assert bool(u.store._state().series["1475.T"].actions) == (kind == "keep_stored")
    assert not idx(s.provider(raw), D[52], u.store, overrides=ov).outcome.failed


# ---- 旧データ扱い

def legacy_case(kind):
    full = s.bars(60)
    raw = {"1000": full}
    kw = {}
    if kind == "error":
        raw["1001"], kw = full, {"errors": ["1001"]}
    elif kind == "truncated":
        raw["1001"] = full.iloc[30:]
    return s.provider(raw, **kw), [{"1001": full.iloc[:50]}]


@pytest.mark.parametrize("kind", ["empty", "error", "truncated"])
def test_listed_code_failure_stops_build(kind):
    p, leg = legacy_case(kind)
    for gone in ({}, {"1001": D[59] + timedelta(days=1)}):  # 廃止予定も上場中
        r = s.build(["1000", "1001"], p, D[59], legacy=leg, delisted=gone, delisted_source="jpx")
        assert r.outcome.reasons == ("price_build_incomplete",) and r.store.codes() == []
        assert r.report["incomplete"][0]["reason"] == kind
    r = s.build(["1000", "1001"], p, D[59], legacy=leg, delisted={"1001": D[50]}, delisted_source="jpx")
    st = api.PriceStore.from_bytes(r.store.to_bytes())
    assert st.legacy_codes() == {"1001": {"delisted": str(D[50]), "reason": kind, "source": "jpx"}}


def test_build_decisions():
    p, leg = legacy_case("truncated")
    ov = {"code": "1001", "type": "accept_short_history", "max_missing": 29, "note": "n", "evidence": "e"}
    assert s.build(["1000", "1001"], p, D[59], legacy=leg, overrides=[ov]).outcome.failed
    r = s.build(["1000", "1001"], p, D[59], legacy=leg, overrides=[{**ov, "max_missing": 30}])
    assert not r.outcome.failed and not r.store.legacy_codes() and "1001" in r.store.codes()
    ov = {"code": "1001", "type": "defer_build", "note": "n", "evidence": "e"}
    r = s.build(["1000", "1001"], p, D[59], legacy=leg, overrides=[ov])
    assert r.store.codes() == ["1000"] and r.report["build_decisions"] == {"1001": "defer_build"}


def test_legacy_code_revives_only_with_full_history():
    p, leg = legacy_case("empty")
    st = s.build(["1000", "1001"], p, D[55], legacy=leg, delisted={"1001": D[50]}, delisted_source="jpx").store
    before = s.update(st, ["1000", "1001"], D[45], p, today=D[55], attempt="recover")
    assert not before.excluded
    assert s.update(st, ["1000", "1001"], D[56], p).excluded == {"1001": "legacy_only"}
    p.set("1001", s.bars(60).iloc[30:])
    assert s.update(st, ["1000", "1001"], D[56], p).excluded == {"1001": "legacy_only"}
    p.set("1001", s.bars(60))
    r = s.update(st, ["1000", "1001"], D[56], p)
    assert not r.excluded and r.report["ingest"]["revived"] == ["1001"] and not r.store.legacy_codes()
    assert not r.store.load_series(["1001"], D[56])["1001"].legacy_adjusted
