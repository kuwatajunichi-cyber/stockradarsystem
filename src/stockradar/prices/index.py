"""ベンチマークの取込と検査。"""
from __future__ import annotations

import time
import warnings
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd

from stockradar.core.outcome import Outcome, PipelineError
from stockradar.prices.adjust import apply_factors, expand, factors
from stockradar.prices.config import iso, load_settings, session_days
from stockradar.prices.ingest import Discrepancy, fetch_parsed, first_ingest, merge_full
from stockradar.prices.model import Finding
from stockradar.prices.overrides import Overrides, load_overrides
from stockradar.prices.provider import ERROR, OK, Provider
from stockradar.prices.series import POLICY_SPLIT_AND_DIVIDEND
from stockradar.prices.store import IndexStore, State, mismatch_dict
from stockradar.prices.update import (ATTEMPTS, UpdateResult, _covers, check_run, failed, mark_settled, new_state,
                                      roll_forward, waiter)


def closes(st: State, sym: str, run: int, cfg: dict) -> pd.Series | None:
    s = st.series.get(sym)
    if s is None:
        return None
    v = st.overrides.view(s)
    n = int(np.searchsorted(v.days, run, side="right"))
    if n == 0:
        return None
    ex = expand(v.days[:n], v.values[:n, 3], v.actions, cfg["gate"]["invalid_dividend_yield"])
    sc, ss = factors(v.values[:n, 3], ex, POLICY_SPLIT_AND_DIVIDEND)
    return pd.Series(apply_factors(v.values[:n], sc, ss)[:, 3], index=v.days[:n].astype(np.int64))


def check_benchmarks(series: dict[str, pd.Series], run: int, cfg: dict, ov: Overrides
                     ) -> tuple[list[str], dict[str, Any], list[Finding]]:
    """停止条件は全履歴、縮退条件は当日だけを見る。"""
    b = cfg["benchmark"]
    syms = b["symbols"]
    reasons: list[str] = []
    rep: dict[str, Any] = {"invalid": [], "missing": [], "accepted_missing": [], "divergence": []}
    fnd: list[Finding] = []
    sess = session_days()
    for name, sym in syms.items():
        c = series.get(sym)
        if c is None or int(c.index[-1]) != run:
            rep["missing"].append({"benchmark": name, "symbol": sym, "date": iso(run)})
            continue
        d = c.index.to_numpy()
        span = sess[(sess >= d[0]) & (sess <= d[-1])]
        ok = ov.missing_ok(sym)
        for g in np.setdiff1d(span, d).tolist():
            item = {"benchmark": name, "symbol": sym, "date": iso(g)}
            if g in ok:
                rep["accepted_missing"].append(item)
                fnd.append(Finding(sym, g, "accepted_missing"))
            else:
                rep["missing"].append(item)
        r = (c / c.shift(1) - 1).dropna()
        rep.setdefault("move", {})[name] = round(float(r.iloc[-1]), 6) if len(r) else None
        for g, x in r[r.abs() > b["move_fail"]].items():
            if not ov.accepted(sym, int(g)):
                rep["invalid"].append({"benchmark": name, "date": iso(g), "kind": "move", "value": round(float(x), 6)})

    top = syms.get("topix")
    if top in series:
        c = series[top]
        r = c / c.shift(1) - 1
        # 比較先は 1475.T と同じ区間の騰落で比べる
        peers = {}
        for p in b["peers"]:
            if p in series:
                pc = series[p].reindex(c.index)
                peers[p] = pc / pc.shift(1) - 1
        if peers:
            pm = pd.DataFrame(peers)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                med = pd.Series(np.nanmedian(pm.to_numpy(), axis=1), index=pm.index)
            dev = (r - med).abs().dropna()
            rep["peers_available"] = int(pm.iloc[-1].notna().sum())
        else:
            dev = pd.Series(dtype=float)
            rep["peers_available"] = 0
        rep["divergence_today"] = round(float(dev[run]), 6) if run in dev.index else None
        for g, x in dev[dev > b["divergence_degraded"]].items():
            g = int(g)
            if ov.accepted(top, g):
                continue
            item = {"benchmark": "topix", "date": iso(g), "kind": "divergence", "value": round(float(x), 6)}
            if x > b["divergence_fail"]:
                rep["invalid"].append(item)
            else:
                rep["divergence"].append(item)
                fnd.append(Finding(top, g, "benchmark_divergence", f"{x:.4f}"))
                if g == run:
                    reasons.append("benchmark_divergence")
    if rep["missing"]:
        reasons.append("benchmark_missing")
    if rep["invalid"]:
        reasons.append("benchmark_invalid")
    return reasons, rep, fnd


def update_index(store: IndexStore | None, run_date: date, provider: Provider, *, now: datetime,
                 attempt: str = "normal", sleep: Callable[[float], Any] = time.sleep, config: dict | None = None,
                 overrides: Any = None) -> UpdateResult:
    """ベンチマークと比較用 ETF を取り込む。本数が少ないので毎回全期間を照合する。
    必須のベンチマークは、この実行で受け入れた応答に当日足があることを要する。"""
    base = store if store is not None else IndexStore()
    try:
        if attempt not in ATTEMPTS:
            raise PipelineError("invalid_request", f"unknown attempt: {attempt}")
        cfg = load_settings(config)
        run, seen, cap = check_run(run_date, now, cfg)
        ov = load_overrides(overrides)
        return _update(base, run, seen, cap, provider, attempt, waiter(provider, sleep), cfg, ov)
    except PipelineError as e:
        return failed(base, e)


def _update(base: IndexStore, run: int, now: int, cap: int, provider: Provider, attempt: str,
            sleep: Callable, cfg: dict, ov: Overrides) -> UpdateResult:
    b = cfg["benchmark"]
    required = list(b["symbols"].values())
    syms = required + [p for p in b["peers"] if p not in required]
    st = base._state().copy() if base._state().meta else new_state(run, cfg, ov)
    st.overrides = ov
    for k in [k for k in st.meta if k.startswith("bench.")]:
        del st.meta[k]
    st.meta.update({f"bench.{n}": s for n, s in b["symbols"].items()})
    rolled = roll_forward(st, run, cfg)
    start = st.geti("start")
    clock = max(run, st.geti("last_run"))
    status: dict[str, dict[str, Any]] = {}
    disputed = st.unresolved()
    resolved: list[dict[str, Any]] = []
    confirmed: set[str] = set()
    transient: set[str] = set()
    unsettled = 0
    for sym, m in list(disputed.items()):
        dec = ov.decision(sym, m.id)
        if dec is not None and dec["type"] == "keep_stored":
            del disputed[sym]
            st.mismatches[(sym, m.id)] = replace(m, state="kept")
            resolved.append({**mismatch_dict(m), "resolution": "keep_stored"})

    def pull(todo: list[str]) -> None:
        nonlocal unsettled
        for sym, f in fetch_parsed(provider, todo, start, cap, cfg, index_mode=True).items():
            r, p = f.result, f.parsed
            unsettled += f.unsettled
            info: dict[str, Any] = {"fetch_outcome": "ok", "detail": r.detail,
                                    "attempts": status.get(sym, {}).get("attempts", 0) + max(1, r.attempts)}
            status[sym] = info
            transient.discard(sym)
            if r.status != OK:
                info["fetch_outcome"] = "error" if r.status == ERROR else "no_new_data"
                if r.status == ERROR:
                    transient.add(sym)
                continue
            if p is None:
                info.update(fetch_outcome="error", detail=f.error)
                continue
            if p.invalid:
                info["invalid_bars"] = [{"date": iso(d), "reason": w} for d, w in p.invalid]
            s = st.series.get(sym)
            if s is None:
                ns = first_ingest(sym, p, start, now, cfg, index_mode=True)
                if ns is None:
                    info.update(fetch_outcome="no_new_data", detail="no_valid_bars")
                else:
                    st.series[sym] = ns
                    if ns.pos(run) >= 0:
                        confirmed.add(sym)
                continue
            cur = disputed.get(sym)
            dec = ov.decision(sym, cur.id) if cur else None
            force = dec is not None and dec["type"] == "accept_refresh"
            # 検査は後段のベンチマーク検査に任せる
            m = merge_full(s, p, start, now, cfg, ov, guard=False, kept=st.kept(sym), force=force)
            st.series[sym] = m.series
            info["notes"] = m.notes
            if m.status != "refreshed":
                info.update(fetch_outcome="no_new_data", detail=m.reason)
            if m.status != "kept":
                if cur is not None:
                    del disputed[sym], st.mismatches[(sym, cur.id)]
                    resolved.append({**mismatch_dict(cur), "resolution": "accept_refresh" if force else "refreshed"})
                if _covers(p, run):
                    confirmed.add(sym)
            elif m.reason != "empty_response":
                if cur is None:
                    days = [int(d) for d in p.days if d >= start]
                    gone = {(d, k): 0.0 for d, k in s.actions if days[0] <= d <= days[-1]} \
                        if m.reason == "actions_lost" else {}
                    cur = Discrepancy("rejected", actions=gone, span=(int(s.days[0]), int(s.days[-1]))
                                      ).record(sym, clock)
                    # 必須のベンチマークで失敗した実行は保存されないので、検出したその場でも判断を当てる
                    dec = ov.decision(sym, cur.id)
                    if dec is not None:
                        force = dec["type"] == "accept_refresh"
                        if not force:
                            st.mismatches[(sym, cur.id)] = replace(cur, state="kept", cause=m.reason)
                        m = merge_full(s, p, start, now, cfg, ov, guard=False, kept=st.kept(sym), force=force)
                        resolved.append({**mismatch_dict(cur), "resolution": dec["type"]})
                        st.series[sym] = m.series
                        info.update(fetch_outcome="ok", detail=r.detail, notes=m.notes)
                        if _covers(p, run):
                            confirmed.add(sym)
                        continue
                disputed[sym] = st.mismatches[(sym, cur.id)] = replace(cur, cause=m.reason)

    def usable(sym: str) -> bool:
        if sym in disputed or sym not in st.series or st.series[sym].pos(run) < 0:
            return False
        return sym in confirmed or (attempt == "replay" and sym in transient)

    def lacking() -> list[str]:
        return [s for s in required if not usable(s)]

    pull(syms)
    for _ in range(int(b["retry_count"])):
        todo = lacking()
        if not todo:
            break
        sleep(b["retry_wait_sec"])
        pull(todo)
    series = {s: c for s in syms if s not in disputed and (c := closes(st, s, run, cfg)) is not None}
    reasons, rep, fnd = check_benchmarks(series, run, cfg, ov)
    for name, s in b["symbols"].items():
        c = series.get(s)
        if c is not None and int(c.index[-1]) == run and not usable(s):
            rep["missing"].append({"benchmark": name, "symbol": s, "date": iso(run), "reason": "unconfirmed"})
            if "benchmark_missing" not in reasons:
                reasons.insert(0, "benchmark_missing")
    for s in syms:
        c = series.get(s)
        status[s]["freshness"] = "absent" if c is None else "current" if int(c.index[-1]) == run else "missing_run_date"
        status[s]["verification"] = ("unverified" if s in disputed else "verified" if s in confirmed
                                     else "reused" if c is not None else "none")
    rep.update(run_date=iso(run), status=status, rolled_forward=rolled, start=iso(start),
               settled_through=iso(cap), unsettled_dropped=unsettled,
               unverified={"active": [mismatch_dict(disputed[s]) for s in sorted(disputed)], "resolved": resolved})
    rep["overrides_skipped"] = [s for s in syms if s in st.series and ov.view(st.series[s]).skipped]
    outcome = Outcome.of(reasons, missing=len(rep["missing"]), invalid=len(rep["invalid"]))
    excluded = {n: "benchmark_missing" for n, s in b["symbols"].items() if s in lacking()}
    if outcome.failed:
        return UpdateResult(base, excluded, outcome, rep)
    keep = [f for fs in st.findings.values() for f in fs if f.day > run]
    st.findings = {}
    for f in sorted({*keep, *fnd}):
        st.findings[f.code] = (*st.findings.get(f.code, ()), f)
    st.meta["last_run"] = str(clock)
    mark_settled(st, cap)
    return UpdateResult(IndexStore(st), {}, outcome, rep)
