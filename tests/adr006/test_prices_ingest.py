"""取込規則と遅れて届くイベント（F02, F03, F05, X11）。"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from stockradar.prices import api, gate
from stockradar.prices.config import index_to_days, load_settings, to_day
from stockradar.prices.ingest import first_ingest
from stockradar.prices.adjust import Parsed, expand
from tests.fixtures.adr006.prices import synth as s

pytestmark = pytest.mark.unit
D = s.DAYS
ROT = s.cfg(ingest={"rotation_days": 5})


def _setup(kind="split", k=2.0, at=30, n=80):
    df = s.split(s.bars(n), at, k) if kind == "split" else s.bars(n)
    p = s.provider({"1000": df}, {"1000": [(D[at], kind, k)]})
    truth = s.build(["1000"], p, D[n - 1]).store
    full = s.hide(p, "1000", D[at], kind)
    st = s.build(["1000"], p, D[at - 1]).store
    return p, full, st, truth


def test_fetch_window_is_ten_sessions_through_now():
    raw = {"1000": s.bars(60), "1001": s.bars(60)}
    p = s.provider(raw)
    st = s.build(["1000"], p, D[40]).store
    p.calls.clear()
    s.update(st, raw, D[41], p)
    assert (("1000.T",), D[30]) in p.calls
    assert (("1001.T",), s.START) in p.calls  # 新規編入は全期間


def test_x11_past_run_undoes_later_split():
    df = s.split(s.bars(60), 50, 2.0)
    p = s.provider({"1000": df}, {"1000": [(D[50], "split", 2)]})
    r = s.update(None, ["1000"], D[40], p, today=D[59], attempt="recover")
    assert not r.excluded
    np.testing.assert_allclose(s.close(r.store, "1000", D[40]), df["Close"].iloc[:41])
    # 再生は既にある足を取り直さず、入力を変えない
    b = r.store.to_bytes()
    p.calls.clear()
    rp = s.update(r.store, ["1000"], D[35], p, today=D[59], attempt="replay")
    assert not p.calls and rp.report["status"]["1000"]["fetch_outcome"] == "not_needed"
    assert r.store.to_bytes() == b


@pytest.mark.parametrize("delay", [3, 15])
def test_f02_late_split(delay):
    p, full, st, truth = _setup()
    r = s.walk(st, ["1000"], p, 30, 30 + delay - 1, config=ROT)
    assert r.excluded == {"1000": "quarantined" if delay < 10 else "long_hold"}
    assert r.store.load_series(["1000"], D[30 + delay - 1]) == {}
    p.set("1000", full)
    r = s.update(r.store, ["1000"], D[30 + delay], p, config=ROT)
    assert not r.excluded and r.report["quarantine"]["released"][0]["date"] == D[30].isoformat()
    assert r.store.fingerprint(["1000"], D[30 + delay]) == truth.fingerprint(["1000"], D[30 + delay])


@pytest.mark.parametrize("delay", [3, 15])
def test_f02_late_dividend(delay):
    p, full, st, truth = _setup("dividend", 40.0)
    r = s.walk(st, ["1000"], p, 30, 30 + delay - 1, config=ROT)
    assert not r.store.actions("1000")
    p.set("1000", full)
    end = 30 + delay + (0 if delay < 10 else 5)
    r = s.walk(r.store, ["1000"], p, 30 + delay, end, config=ROT)
    if delay < 10:
        assert r.report["ingest"]["refetched"] in ({"1000": "action_mismatch"}, {})
    assert r.store.fingerprint(["1000"], D[end]) == truth.fingerprint(["1000"], D[end])


def test_f02_dividend_revision():
    df = s.bars(50)
    p = s.provider({"1000": df}, {"1000": [(D[30], "dividend", 170)]})
    st = s.build(["1000"], p, D[32]).store
    p2 = s.provider({"1000": df}, {"1000": [(D[30], "dividend", 200)]})
    r = s.update(st, ["1000"], D[33], p2)
    assert r.report["ingest"]["refetched"] == {"1000": "action_mismatch"}
    assert [(a["value"], a["revision"], a["first_seen"]) for a in r.store.actions("1000")] == [
        (170, 0, D[32].isoformat()), (200, 1, D[32].isoformat())]
    assert r.store.fingerprint(["1000"], D[33]) == s.build(["1000"], p2, D[33]).store.fingerprint(["1000"], D[33])


def test_rotation_prioritises_ex_rights_codes():
    from stockradar.prices.update import rotation
    ex = pd.Timestamp("2026-09-29").date()
    i = D.index(ex)
    raw = {str(1000 + j): s.bars(i + 5) for j in range(20)}
    acts = {c: [(ex, "dividend", 20)] for c in list(raw)[10:]}
    st = s.build(raw, s.provider(raw, acts), D[i]).store._state()
    cfg = load_settings(s.cfg(ingest={"rotation_days": 20}))
    got = [rotation(st, sorted(raw), to_day(D[i + k]), cfg) for k in range(1, 21)]
    assert sorted(c for g in got for c in g) == sorted(raw)
    assert all(g[0] in acts for g in got[:10])


def _mismatch_hook(shape):
    def hook(sym, start, f):
        f = f.copy()
        if start > s.START:
            f.iloc[0, :4] *= 1.01
            return f
        return shape(f)
    return hook


@pytest.mark.parametrize("shape,key", [
    (lambda f: f.iloc[-20:], "short"),
    (lambda f: f.iloc[:-5], "short"),
    (lambda f: f.iloc[:0], "refresh_empty"),
    (lambda f: api.FetchResult("error", None, "boom"), "refresh_error"),
])
def test_f05_short_or_empty_refetch_keeps_history(shape, key):
    p = s.provider({"1000": s.bars(60)})
    st = s.build(["1000"], p, D[50]).store
    p.hook = _mismatch_hook(shape)
    r = s.update(st, ["1000"], D[51], p)
    ing = r.report["ingest"]
    assert ing["refetched"] == {"1000": "price_mismatch"}
    if key == "short":
        assert ing["notes"]["1000"][0].startswith("short_response")
    else:
        assert ing["kept_existing"] == {"1000": key}
    assert r.store.fingerprint(["1000"], D[50]) == st.fingerprint(["1000"], D[50])


def test_f03_bad_refetch_keeps_good_bars():
    df = s.bars(60)
    p = s.provider({"1000": df})
    st = s.build(["1000"], p, D[50]).store
    bad = df.copy()
    bad.iloc[45, :4] *= 1000
    p.set("1000", bad)
    r = s.update(st, ["1000"], D[51], p)
    assert r.report["ingest"]["kept_existing"]["1000"].startswith("gate_rejected")
    assert r.store.fingerprint(["1000"], D[50]) == st.fingerprint(["1000"], D[50])

    bad = df.copy()
    bad.iloc[45, 3] = -1
    bad.iloc[46, 1] = 1.0
    bad.iloc[47, 0] = np.nan
    p.set("1000", bad)
    r = s.update(st, ["1000"], D[51], p)
    assert {x["reason"] for x in r.report["ingest"]["invalid_bars"]} == {
        "non_positive", "ohlc_inconsistent", "non_finite"}
    assert not r.excluded
    assert r.store.fingerprint(["1000"], D[50]) == st.fingerprint(["1000"], D[50])


def test_f03_absurd_bar_and_invalid_dividend_stay_out():
    raw = {"1000": s.jump(s.bars(40), 30, 1e6), "1001": s.bars(40)}
    p = s.provider(raw, {"1001": [(D[30], "dividend", 2e8)]})
    st = s.build(raw, p, D[29]).store
    r = s.update(st, raw, D[30], p)
    assert r.excluded == {"1000": "quarantined"}
    assert r.report["ingest"]["refetched"] == {"1000": "gate"}
    assert r.report["quarantine"]["opened"][0]["kind"] == "absurd"
    out = r.store.load_series(list(raw), D[30])
    assert list(out) == ["1001"]
    np.testing.assert_allclose(out["1001"].bars["Close"], raw["1001"]["Close"].iloc[:31])
    assert r.store.flags()["1001"][0]["kind"] == "invalid_dividend"


def test_f03_transient_anomaly_clears_on_refetch():
    p = s.provider({"1000": s.bars(40)})
    st = s.build(["1000"], p, D[29]).store
    p.hook = lambda sym, start, f: s.jump(f, len(f) - 1, 0.5) if start > s.START else f
    r = s.update(st, ["1000"], D[30], p)
    assert r.report["ingest"]["refetched"] == {"1000": "gate"} and not r.excluded


def test_f03_delayed_25x_split():
    p, full, st, truth = _setup(k=25.0)
    r = s.update(st, ["1000"], D[30], p)
    assert r.report["quarantine"]["opened"][0]["kind"] == "absurd"
    p.set("1000", full)
    r = s.update(r.store, ["1000"], D[31], p)
    assert not r.excluded
    assert r.store.fingerprint(["1000"], D[31]) == truth.fingerprint(["1000"], D[31])


def test_delisted_codes_are_kept():
    raw = {"1000": s.bars(40), "1001": s.bars(30)}
    p = s.provider(raw)
    st = s.build(raw, p, D[35]).store
    r = s.update(st, ["1000"], D[36], p)
    assert "1001" in r.store.codes() and len(s.close(r.store, "1001", D[29])) == 30


@pytest.mark.parametrize("offset,lead,run,cut", [(20, 0, 25, 25), (20, 4, 20, 24), (20, 5, 25, 0),
                                                 (20, 0, 19, 0), (0, 0, 25, 25)])
def test_f03_prelisting_rule(offset, lead, run, cut):
    df = s.bars(80, start=offset)
    df.iloc[lead:lead + run, 4] = 0
    parsed = Parsed(index_to_days(df.index), df.to_numpy(), {})
    got = first_ingest("1000", parsed, to_day(s.START), 0, load_settings())
    assert len(got) == 80 - cut
    assert got.trim_before == (to_day(D[offset + cut]) if cut else 0)
    if cut:
        assert got.listing == ("trimmed" if offset else "trimmed_boundary")


def _scan(c, acts=None, listed=False, vol=None):
    df = s.frame(D[:len(c)], c)
    v = df.to_numpy().copy()
    if vol is not None:
        v[:, 4] = vol
    a = {(to_day(D[i]), k): x for i, k, x in (acts or [])}
    return [h.kind for h in gate.scan(index_to_days(df.index), v, a, load_settings(), listed=listed)]


# 2000 円の値幅は 500 円
@pytest.mark.parametrize("last,kind", [(2400, None), (2550, "minor"), (2700, "moderate"),
                                       (1000, "large"), (50000, "absurd"), (50, "absurd")])
def test_gate_classes(last, kind):
    assert _scan([2000.0] * 10 + [last]) == ([kind] if kind else [])


def test_gate_other_classes():
    assert _scan([2000, 2000, 2500, 3000, 4000]) == ["expanded_limit"]
    assert _scan([2000, 2000, 1000], listed=True) == ["post_listing"]
    assert _scan([2000.0] * 10 + [1000.0] * 5, [(12, "split", 2.0)]) == ["split_misaligned"] * 2
    cfg = load_settings()
    df = s.frame(D[:40], [2000.0] * 30 + [1000.0] * 10)
    days, v = index_to_days(df.index), df.to_numpy().copy()
    v[20, 4] = 12345
    acts = {(to_day(D[10]), "dividend"): 30.0, (to_day(D[30]), "split"): 2.0, (to_day(D[30]), "dividend"): 30.0}
    kinds = {f.kind for f in gate.review("1000", days, v, expand(days, v[:, 3], acts), cfg)}
    assert kinds == {"unscaled_dividend", "partial_adjustment"}
