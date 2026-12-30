"""初回構築と、月次選定向けの取得。"""
from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd

from stockradar.core.outcome import Outcome, PipelineError
from stockradar.prices import gate
from stockradar.prices.adjust import derive
from stockradar.prices.config import clock, iso, load_settings, norm_code, shift_day, to_day, to_symbol
from stockradar.prices.ingest import EXTREME_SPLIT, Fetched, fetch_parsed, first_ingest
from stockradar.prices.legacy import LegacySet, fill_missing, legacy_series, missing_days
from stockradar.prices.model import TRIMMED, TRIMMED_BOUNDARY, LegacyBasis, Quarantine, SeriesData
from stockradar.prices.overrides import load_overrides
from stockradar.prices.provider import EMPTY, ERROR, OK, FetchResult, Provider
from stockradar.prices.quarantine import Transitions, apply_holds, evaluate, record
from stockradar.prices.series import PriceSeries
from stockradar.prices.store import PriceStore, State
from stockradar.prices.update import (FETCH_ERROR, NO_DATA, UpdateResult, clean_codes, failed, mark_settled,
                                      new_state, target_start, waiter)


def _ingest(c: str, f: Fetched, start: int, seen: int, cfg: dict,
            invalid: list) -> tuple[SeriesData | None, FetchResult]:
    r, p = f.result, f.parsed
    if r.status != OK:
        return None, r
    if p is None:
        return None, FetchResult(ERROR, None, f.error)
    invalid += [{"code": c, "date": iso(d), "reason": w} for d, w in p.invalid if d >= start]
    s = first_ingest(c, p, start, seen, cfg)
    return s, r if s is not None else FetchResult(EMPTY, None, "no_valid_bars")


def build_initial(codes: list[str], provider: Provider, *, now: datetime,
                  legacy: Sequence[Mapping[str, pd.DataFrame]] = (), delisted: Mapping[str, date] | None = None,
                  delisted_source: str = "", sleep: Callable[[float], Any] = time.sleep,
                  config: dict | None = None, overrides: Any = None) -> UpdateResult:
    """初回構築。未確認の過去異常が残れば price_store_unreviewed、
    旧データのある上場中の銘柄を取得できなければ price_build_incomplete で失敗する。

    delisted: 銘柄 -> 上場廃止日。観測日までに廃止された銘柄だけを旧データ扱いにできる。
    delisted_source: その一覧の識別子。"""
    try:
        cfg = load_settings(config)
        seen, run = clock(now, cfg)
        want = clean_codes(codes)
        ov = load_overrides(overrides)
        try:
            gone = {norm_code(c): to_day(d) for c, d in (delisted or {}).items()}
        except (TypeError, ValueError) as e:
            raise PipelineError("invalid_request", f"delisted: {e}") from e
        if gone and not str(delisted_source).strip():
            raise PipelineError("invalid_request", "delisted_source is required with delisted")
        gone = {c: d for c, d in gone.items() if d <= seen}
    except PipelineError as e:
        return failed(PriceStore(), e)
    wait = waiter(provider, sleep)
    st = new_state(run, cfg, ov)
    start = st.geti("start")
    leg = LegacySet(legacy, start, cfg, limit=run)
    lc = cfg["legacy"]

    invalid: list[dict[str, str]] = []
    got: dict[str, tuple[SeriesData | None, FetchResult]] = {}
    gens_of = {c: leg.get(c) for c in want}
    unsettled = 0
    rejected: dict[str, str] = {}

    def pull(todo: list[str]) -> dict[str, tuple[SeriesData | None, FetchResult]]:
        nonlocal unsettled
        syms = {to_symbol(c): c for c in todo}
        out = {}
        for sym, f in fetch_parsed(provider, list(syms), start, run, cfg).items():
            unsettled += f.unsettled
            out[syms[sym]] = _ingest(syms[sym], f, start, seen, cfg, invalid)
            if f.rejected:
                rejected[syms[sym]] = f.result.detail
            elif out[syms[sym]][0] is not None:
                rejected.pop(syms[sym], None)
        return out

    def gap(c: str) -> int:
        s = got[c][0]
        return len(missing_days(s, gens_of[c])) if s is not None and gens_of[c] else 0

    def short(c: str) -> bool:
        return got[c][0] is None or gap(c) > lc["max_fill_bars"]

    def decided(c: str) -> str:
        """上場中の銘柄への運用者の判断のうち、この結果に当てはまるもの。"""
        e = ov.build_decision(c)
        if e is None or c in gone or not gens_of[c] or not short(c):
            return ""
        if e["type"] == "accept_short_history" and (got[c][0] is None or gap(c) > e["max_missing"]):
            return ""
        return e["type"]

    got.update(pull(want))
    for _ in range(int(cfg["ingest"]["retry_count"])):
        todo = [c for c in want if short(c) and not decided(c)]
        if not todo:
            break
        wait(cfg["ingest"]["retry_wait_sec"])
        for c, (s, r2) in pull(todo).items():
            old = got[c][0]
            if (s is not None and (old is None or len(s) >= len(old))) or (old is None and r2.status != ERROR):
                got[c] = (s, r2)

    excluded: dict[str, str] = {}
    notes: dict[str, list[str]] = {}
    legacy_codes: dict[str, str] = {}
    incomplete: list[dict[str, Any]] = []
    decisions: dict[str, str] = {}
    err_fallback = 0
    for c in want:
        s, r = got[c]
        gens = gens_of[c]
        if gens and short(c):
            why = "truncated" if s is not None else EXTREME_SPLIT if c in rejected else r.status
            if c in gone:
                st.series[c], n = legacy_series(c, gens, cfg)
                st.legacy[c] = LegacyBasis(c, gone[c], why, str(delisted_source))
                legacy_codes[c] = why
                err_fallback += r.status == ERROR
            else:
                how = decided(c)
                if not how:
                    incomplete.append({"code": c, "reason": why, "missing_bars": gap(c) if s is not None
                                       else len(gens[0][0]), "detail": rejected.get(c, r.detail)[:200]})
                    continue
                decisions[c] = how
                if s is None or how == "defer_build":
                    continue
                st.series[c], n = s, [f"short_history_accepted:{gap(c)}"]
        elif s is not None:
            n = []
            if gens:
                s, n = fill_missing(s, gens, cfg, ov)
            st.series[c] = s
        else:
            excluded[c] = FETCH_ERROR if r.status == ERROR else NO_DATA
            continue
        if n:
            notes[c] = n

    tr = Transitions()
    unreviewed = []
    for c in sorted(st.series):
        ev = evaluate(st, c, cfg)
        record(st, c, ev, tr)
        held = {to_day(e["date"]) if "date" in e else 0 for e in ov.held(c)}
        for h in ev.hits:
            if h.quarantine and h.day not in held and 0 not in held:
                unreviewed.append({"code": c, "date": iso(h.day), "kind": h.kind, "ratio": round(h.ratio, 4),
                                   "excess": round(h.excess, 2), "legacy": st.series[c].legacy})
            elif h.quarantine:
                st.quarantine[(c, h.day)] = Quarantine(c, h.day, h.kind, h.ratio, h.day, h.day, "active")
        apply_holds(st, c, run, tr)

    allf = [f for c in sorted(st.findings) for f in st.findings[c]]
    skipped = [c for c in sorted(st.series) if ov.view(st.series[c]).skipped]
    report: dict[str, Any] = {
        "run_date": iso(run), "start": iso(start), "codes": len(want), "built": len(st.series),
        "bars": sum(len(s) for s in st.series.values()),
        "actions": sum(len(s.actions) for s in st.series.values()),
        "legacy_adjusted": legacy_codes, "legacy_notes": notes,
        "legacy_basis": {c: {"delisted": iso(b.delisted), "source": b.source} for c, b in sorted(st.legacy.items())},
        "incomplete": incomplete, "build_decisions": decisions, "unsettled_dropped": unsettled,
        "rejected_responses": dict(sorted(rejected.items())),
        "prelisting_trimmed": {c: iso(s.trim_before) for c, s in st.series.items() if s.listing == TRIMMED},
        "prelisting_trimmed_at_boundary": {c: iso(s.trim_before) for c, s in st.series.items()
                                           if s.listing == TRIMMED_BOUNDARY},
        "findings": dict(sorted(Counter(f.kind for f in allf).items())),
        "review_pending": [{"code": f.code, "date": iso(f.day), "kind": f.kind, "detail": f.detail}
                           for f in allf if f.kind in gate.REVIEW_KINDS],
        "invalid_bars": invalid, "overrides_skipped": skipped,
        "unreviewed": unreviewed, "excluded": excluded,
    }
    reasons: list[str] = []
    n_err = sum(r == FETCH_ERROR for r in excluded.values())
    if unreviewed:
        reasons.append("price_store_unreviewed")
    if incomplete:
        reasons.append("price_build_incomplete")
    if len(excluded) >= cfg["exclusion"]["fail_from"] or err_fallback > lc["max_error_fallback"] \
            or not (st.series or incomplete):
        reasons.append("price_exclusions_exceeded")
    elif len(excluded) >= cfg["exclusion"]["degraded_from"]:
        reasons.append("price_exclusions")
    if n_err + err_fallback >= cfg["exclusion"]["fetch_error_degraded_from"]:
        reasons.append("price_fetch_error")
    if tr.review:
        reasons.append("price_review_pending")
    outcome = Outcome.of(reasons, unreviewed=len(unreviewed), excluded=len(excluded),
                         legacy=len(legacy_codes), error_fallback=err_fallback, incomplete=len(incomplete))
    if outcome.failed:
        return UpdateResult(PriceStore(), excluded, outcome, report)
    st.meta["last_run"] = str(run)
    mark_settled(st, run)
    return UpdateResult(PriceStore(st), excluded, outcome, report)


@dataclass(frozen=True)
class UniverseFetch:
    status: str                     # "ok" | "error"
    series: PriceSeries | None
    detail: str = ""


def fetch_for_universe(codes: list[str], asof: date, provider: Provider, min_bars: int = 300, *,
                       now: datetime, config: dict | None = None,
                       overrides: Any = None) -> dict[str, UniverseFetch]:
    """月次選定用。日次と同じ取込・検査・調整を通すが、ストアには書かない。"""
    cfg = load_settings(config)
    _, cap = clock(now, cfg)
    day = to_day(asof)
    if day > cap:
        raise PipelineError("invalid_request", f"asof {iso(day)} is not settled yet (settled through {iso(cap)})")
    ov = load_overrides(overrides)
    keys = {to_symbol(str(c)): c for c in codes}
    start = shift_day(day, -(int(min_bars) + int(cfg["universe"]["extra_sessions"]) - 1))
    res = fetch_parsed(provider, list(keys), start, cap, cfg)
    for _ in range(int(cfg["universe"]["retry_count"])):
        again = [s for s, f in res.items() if f.result.status == ERROR]
        if not again:
            break
        res.update(fetch_parsed(provider, again, start, cap, cfg))
    # 短い取得窓の先頭から続く埋め草は、日次ストアと同じ開始日から取り直して判定をそろえる
    full = min(start, target_start(day, cfg))
    parsed = {}
    for sym in keys:
        invalid: list[dict[str, str]] = []
        parsed[sym] = (*_ingest(norm_code(sym), res[sym], start, day, cfg, invalid), invalid)
    again = [sym for sym, (s, _, _) in parsed.items() if s is not None and s.listing == TRIMMED_BOUNDARY]
    if again and full < start:
        for sym, f in fetch_parsed(provider, again, full, cap, cfg).items():
            invalid = []
            s, r2 = _ingest(norm_code(sym), f, full, day, cfg, invalid)
            if s is not None or r2.status == ERROR:
                parsed[sym] = (s, r2, invalid)
    st = State(overrides=ov)
    my = cfg["gate"]["invalid_dividend_yield"]
    out: dict[str, UniverseFetch] = {}
    for sym, req in keys.items():
        c = norm_code(sym)
        s, r, invalid = parsed[sym]
        if r.status == ERROR:
            out[req] = UniverseFetch("error", None, r.detail or "fetch_error")
            continue
        if s is None or s.days[0] > day:
            # 提供元に履歴がないだけの銘柄（上場直後など）は障害と区別する
            empty = derive(c, np.zeros(0, np.int32), np.zeros((0, 5)), {}, day)
            out[req] = UniverseFetch("ok", empty, res[sym].rejected or "no_data")
            continue
        st.series[c] = s
        ev = evaluate(st, c, cfg)
        v = ov.view(s)
        detail = []
        n = int(v.days.searchsorted(day, side="right"))
        if n < min_bars:
            detail.append(f"short:{n}")
        if s.trim_before:
            detail.append(f"prelisting_trimmed:{iso(s.trim_before)}")
        if invalid:
            detail.append(f"invalid_bars:{len(invalid)}")
        detail += [f"anomaly:{iso(h.day)}:{h.kind}" for h in ev.hits if h.quarantine and h.day <= day]
        out[req] = UniverseFetch("ok", derive(c, v.days, v.values, v.actions, day, max_yield=my), ";".join(detail))
    return out
