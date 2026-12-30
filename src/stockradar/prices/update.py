"""日次の価格更新。"""
from __future__ import annotations

import logging
import math
import time
import zlib
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any

from stockradar.core import calendar as cal
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.prices import gate
from stockradar.prices.adjust import Parsed
from stockradar.prices.config import (clock as read_clock, elapsed, from_day, iso, load_settings, norm_code,
                                      session_pos, shift_day, to_date, to_day, to_symbol)
from stockradar.prices.ingest import Discrepancy, Fetched, Merged, fetch_parsed, first_ingest, merge_full, \
    merge_incremental
from stockradar.prices.legacy import missing_days
from stockradar.prices.model import Exclusion, Exemption, Mismatch, SeriesData, make_series
from stockradar.prices.overrides import Overrides, load_overrides
from stockradar.prices.policy import decide, parse_approval
from stockradar.prices.provider import ERROR, OK, FetchResult, Provider
from stockradar.prices.quarantine import OPERATOR_HOLD, Transitions, advance, apply_holds, evaluate, reconcile
from stockradar.prices.store import UNVERIFIED, PriceStore, State, mismatch_dict, quarantine_dict

log = logging.getLogger(__name__)
ATTEMPTS = ("normal", "retry_late", "recover", "replay")
MISSING, FETCH_ERROR, NO_DATA = "missing_bar", "fetch_error", "no_data"
QUARANTINED, LONG_HOLD, EXEMPTED = "quarantined", "long_hold", "exempted"
LEGACY_ONLY = "legacy_only"
_GAP_REASONS = (MISSING, FETCH_ERROR, NO_DATA, EXEMPTED)


@dataclass
class UpdateResult:
    store: Any
    excluded: dict[str, str]
    outcome: Outcome
    report: dict[str, Any]


def failed(store: Any, e: PipelineError, report: dict | None = None, excluded: dict | None = None) -> UpdateResult:
    rep = {**(report or {}), "error": e.detail or e.code, **e.data}
    return UpdateResult(store, excluded or {}, Outcome.of([e.code], error=e.detail or e.code), rep)


def waiter(provider: Any, sleep: Callable[[float], Any] | None) -> Callable[[float], Any]:
    """Fake 提供元に対しては既定の実待機をしない。"""
    if sleep is None or (sleep is time.sleep and not getattr(provider, "realtime", True)):
        return lambda _s: None
    return sleep


def clean_codes(codes: Iterable[Any]) -> list[str]:
    out = sorted({norm_code(c) for c in codes})
    if not out or "" in out:
        raise PipelineError("invalid_request", "codes must be a non-empty list")
    return out


def check_run(run_date: Any, now: Any, cfg: dict) -> tuple[int, int, int]:
    """(対象日, 観測日, 取込上限日)。確定前の営業日は受け付けない。"""
    seen, limit = read_clock(now, cfg)
    try:
        r = to_date(run_date)
        is_open = cal.is_session(r)
    except (TypeError, ValueError) as e:
        raise PipelineError("invalid_request", str(e)) from e
    if not is_open:
        raise PipelineError("invalid_request", f"run_date {r} is not a trading session")
    if to_day(r) > limit:
        raise PipelineError("invalid_request", f"run_date {r} is not settled yet (settled through {iso(limit)})")
    return to_day(r), seen, limit


def mark_settled(st: State, limit: int) -> None:
    st.meta["settled_through"] = str(max(limit, st.geti("settled_through")))


# ---------------------------------------------------------------- 保持期間

def target_start(run: int, cfg: dict) -> int:
    """保持中の最古の出力日 − 助走。5 年分が溜まるまでは初回の開始日。"""
    h = cfg["history"]
    init, first = to_day(h["initial_start"]), to_day(h["first_output_date"])
    r = from_day(run)
    y = r.year - int(h["retention_years"])
    oldest = to_day(date(y, r.month, min(r.day, 28) if (r.month, r.day) == (2, 29) else r.day))
    if oldest <= first:
        return init
    return max(init, shift_day(oldest, -int(h["warmup_sessions"])))


def new_state(run: int, cfg: dict, ov: Overrides) -> State:
    return State(meta={"start": str(target_start(run, cfg)), "built": str(run),
                       "invalid_dividend_yield": repr(float(cfg["gate"]["invalid_dividend_yield"]))},
                 overrides=ov)


def roll_forward(st: State, run: int, cfg: dict) -> dict | None:
    """年 1 回だけ開始日を繰り上げる。上場前判定はやり直さない。"""
    year = str(from_day(run).year)
    cur, new = st.geti("start"), target_start(run, cfg)
    if new <= cur or st.meta.get("rolled_year") == year:
        return None
    dropped = []
    for c, s in list(st.series.items()):
        i = int(s.days.searchsorted(new))
        if i == 0:
            continue
        if i >= len(s):
            del st.series[c]
            st.findings.pop(c, None)
            st.legacy.pop(c, None)
            dropped.append(c)
            continue
        st.series[c] = make_series(c, s.days[i:], s.values[i:], ledger=tuple(a for a in s.ledger if a.day >= new),
                                   legacy=s.legacy, listing=s.listing, trim_before=s.trim_before,
                                   filled=frozenset(d for d in s.filled if d >= new))
        if c in st.findings:
            st.findings[c] = tuple(f for f in st.findings[c] if f.day >= new)
    st.quarantine = {k: q for k, q in st.quarantine.items() if (k[1] >= new or k[1] == 0) and k[0] in st.series}
    st.mismatches = {k: m for k, m in st.mismatches.items() if k[0] in st.series and m.last >= new}
    for k, m in list(st.mismatches.items()):
        if m.first < new:
            d = Discrepancy.of(m)
            d.bars = {x: v for x, v in d.bars.items() if x >= new}
            d.actions = {x: v for x, v in d.actions.items() if x[0] >= new}
            d.span = (new, m.last)
            st.mismatches[k] = replace(m, first=d.first, observed=d.dump())
    st.meta["start"], st.meta["rolled_year"] = str(new), year
    return {"from": iso(cur), "to": iso(new), "dropped_codes": sorted(dropped)}


# ---------------------------------------------------------------- 巡回照合

def rotation(st: State, codes: list[str], run: int, cfg: dict) -> list[str]:
    g = cfg["ingest"]
    n = int(g["rotation_days"])
    if n <= 0 or not codes:
        return []
    pos = session_pos(run)
    r = from_day(run)
    for m in g["priority_months"]:
        exd = to_day(cal.shift(cal.last_session_of_month(r.year, m), -1))
        k = elapsed(exd, run)
        if 0 < k <= n:
            # 権利落ちのあった銘柄を先頭に並べ、1 日あたり 1/n ずつ照合する
            pri = [c for c in codes if any(exd - 3 <= d <= exd + 3 for d, _ in st.series[c].actions)]
            ps = set(pri)
            order = pri + [c for c in codes if c not in ps]
            size = math.ceil(len(order) / n)
            return sorted(order[(k - 1) * size:k * size])
    return [c for c in codes if zlib.crc32(c.encode()) % n == pos % n]


# ---------------------------------------------------------------- 取込

@dataclass
class Track:
    outcome: str = "not_needed"
    detail: str = ""
    attempts: int = 0
    mode: str = ""
    start: int = 0
    changed: int | None = None
    full: bool = False
    new: bool = False
    skipped_retry: bool = False
    confirmed: bool = False      # この実行で受け入れた応答が対象日の足を含んだ
    notes: list[str] = field(default_factory=list)


class Ingestor:
    def __init__(self, st: State, provider: Provider, cfg: dict, seen: int, limit: int, run: int, clock: int):
        self.st, self.provider, self.cfg, self.seen = st, provider, cfg, seen
        self.limit, self.run, self.clock = limit, run, clock
        self.start = st.geti("start")
        self.tracks: dict[str, Track] = {}
        self.invalid: list[dict[str, str]] = []
        self.refetch: dict[str, str] = {}
        self.kept: dict[str, str] = {}
        self.deferred: dict[str, str] = {}
        self.revised: list[dict[str, Any]] = []
        self.unsettled = 0
        self.open: dict[str, Mismatch] = st.unresolved()
        self.opened: set[str] = set()
        self.resolved: list[dict[str, Any]] = []
        self.revived: list[str] = []

    def fetch(self, codes: list[str], start: int) -> dict[str, tuple[FetchResult, Parsed | None]]:
        syms = {to_symbol(c): c for c in codes}
        got: dict[str, Fetched] = fetch_parsed(self.provider, list(syms), start, self.limit, self.cfg)
        out = {}
        for s, c in syms.items():
            f = got[s]
            t = self.tracks[c]
            t.attempts += max(1, f.result.attempts)
            self.unsettled += f.unsettled
            if f.result.status != OK:
                self._miss(c, f.result)
            elif f.parsed is None:
                t.outcome, t.detail = "error", f.error
            else:
                self.invalid += [{"code": c, "date": iso(d), "reason": why} for d, why in f.parsed.invalid]
            out[c] = (f.result, f.parsed)
        return out

    def _apply(self, c: str, m: Merged, p: Parsed) -> None:
        t = self.tracks[c]
        t.notes += m.notes
        for a in m.actions:
            self.revised.append({"code": c, "date": iso(a.day), "kind": a.kind, "value": a.value,
                                 "revision": a.revision})
        if m.status == "kept":
            self.kept[c] = m.reason
            t.outcome = "no_new_data" if t.changed is None else "ok"
            t.detail = m.reason
            return
        self.st.series[c] = m.series
        if _covers(p, self.run):
            t.confirmed = True
        if m.changed_from is not None:
            t.changed = m.changed_from if t.changed is None else min(t.changed, m.changed_from)
            t.outcome = "ok"
        elif m.actions:
            t.outcome = "ok"
        elif t.changed is None:
            t.outcome = "no_new_data"

    def _miss(self, c: str, r: FetchResult) -> None:
        t = self.tracks[c]
        t.detail = r.detail
        if r.status == ERROR:
            t.outcome = "error"
        elif t.changed is None:
            t.outcome = "no_new_data"

    # ---- 未照合
    def _put(self, m: Mismatch) -> None:
        self.open[m.code] = self.st.mismatches[(m.code, m.id)] = m

    def _dispute(self, c: str, d: Discrepancy) -> None:
        self.refetch[c] = d.kind
        cur = self.open.get(c)
        if cur is None:
            self.opened.add(c)
            self._put(d.record(c, self.clock))
            return
        u = Discrepancy.of(cur).union(d)
        self._put(replace(cur, kind=u.kind, first=u.first, last=u.last, observed=u.dump()))

    def _close(self, c: str, how: str) -> None:
        m = self.open.pop(c)
        del self.st.mismatches[(c, m.id)]
        fresh = c in self.opened
        self.opened.discard(c)
        if not fresh or how == "accept_refresh":
            self.resolved.append({**mismatch_dict(m), "resolution": how})

    def _fail(self, c: str, cause: str) -> None:
        if c in self.open:
            self._put(replace(self.open[c], cause=cause))

    def settle_kept(self, codes: list[str]) -> bool:
        """運用者が保存値を採った食い違いを閉じる。"""
        done = False
        for c in codes:
            m = self.open.get(c)
            dec = self.st.overrides.decision(c, m.id) if m else None
            if m is not None and dec is not None and dec["type"] == "keep_stored":
                done = True
                del self.open[c]
                self.opened.discard(c)
                self.refetch.pop(c, None)
                self.st.mismatches[(c, m.id)] = replace(m, state="kept")
                self.resolved.append({**mismatch_dict(m), "resolution": "keep_stored"})
        return done

    def forced(self, c: str) -> bool:
        m = self.open.get(c)
        dec = self.st.overrides.decision(c, m.id) if m else None
        return dec is not None and dec["type"] == "accept_refresh"

    # ---- 取得
    def full(self, codes: list[str]) -> list[str]:
        """全期間を取得して併合する。既存銘柄で受け入れられなかったものを返す。"""
        if not codes:
            return []
        rejected: list[str] = []
        for c, (r, p) in self.fetch(codes, self.start).items():
            t = self.tracks[c]
            t.full, t.mode, t.start = True, "full", self.start
            s = self.st.series.get(c)
            if s is None:
                ns = first_ingest(c, p, self.start, self.seen, self.cfg) if p is not None else None
                if ns is not None:
                    self.st.series[c] = ns
                    t.outcome, t.new, t.changed, t.detail = "ok", True, int(ns.days[0]), ""
                    t.confirmed = ns.pos(self.run) >= 0
                elif p is not None:
                    t.outcome, t.detail = "no_new_data", "no_valid_bars"
                continue
            if p is None:
                self.kept[c] = f"refresh_{r.status if r.status != OK else 'invalid'}"
                self._fail(c, self.kept[c])
                rejected.append(c)
                continue
            cur = self.open.get(c)
            force = self.forced(c)
            m = merge_full(s, p, self.start, self.seen, self.cfg, self.st.overrides, kept=self.st.kept(c),
                           require=Discrepancy.of(cur) if cur else None, force=force)
            self._apply(c, m, p)
            if m.status == "kept":
                self._fail(c, m.reason)
                rejected.append(c)
            elif cur is not None:
                self._close(c, "accept_refresh" if force else "refreshed")
        return rejected

    def incremental(self, codes: list[str], start: int) -> None:
        if not codes:
            return
        again: list[str] = []
        for c, (_, p) in self.fetch(codes, start).items():
            t = self.tracks[c]
            t.mode, t.start = "incremental", start
            if p is None:
                continue
            s = self.st.series[c]
            m = merge_incremental(s, p, start, self.seen, self.cfg, self.st.kept(c))
            if isinstance(m, Discrepancy):
                self._dispute(c, m)
                # 失敗した実行の食い違いは保存されないので、検出したその場でも判断を当てる
                if not self.settle_kept([c]):
                    again.append(c)
                    continue
                m = merge_incremental(s, p, start, self.seen, self.cfg, self.st.kept(c))
                if isinstance(m, Discrepancy):
                    self._dispute(c, m)
                    again.append(c)
                    continue
            if c in self.open:
                if m.status != "kept" and Discrepancy.of(self.open[c]).covered_by(p, s):
                    self._apply(c, m, p)
                    self._close(c, "agreed")
                else:
                    again.append(c)
            else:
                self._apply(c, m, p)
        self.full(again)

    def recheck(self, codes: list[str], win: int) -> None:
        """前回から残る未照合を確かめる。対象範囲の差分が一致すれば解除し、しなければ全期間を取り直す。"""
        groups: dict[int, list[str]] = {}
        direct: list[str] = []
        for c in codes:
            m = self.open[c]
            if self.forced(c):
                direct.append(c)
            else:
                groups.setdefault(max(self.start, min(win, shift_day(m.first, -1))), []).append(c)
        for start in sorted(groups):
            self.incremental(groups[start], start)
        self.full(direct)

    def revive(self, codes: list[str]) -> None:
        """廃止日以降に求められた旧データ扱いの銘柄を、履歴が揃えば通常の銘柄に切り替える。"""
        if not codes:
            return
        cap = int(self.cfg["legacy"]["max_fill_bars"])
        for c, (_, p) in self.fetch(codes, self.start).items():
            t = self.tracks[c]
            t.mode, t.start = "revive", self.start
            old = self.st.series[c]
            ns = first_ingest(c, p, self.start, self.seen, self.cfg) if p is not None else None
            if ns is None:
                if p is not None:
                    t.outcome, t.detail = "no_new_data", "no_valid_bars"
                continue
            gap = len(missing_days(ns, [(old.days, old.values)]))
            if gap > cap or ns.pos(self.run) < 0:
                t.outcome = "no_new_data"
                t.detail = f"legacy_incomplete:{gap}" if gap > cap else "legacy_no_run_bar"
                continue
            self.st.series[c] = ns
            del self.st.legacy[c]
            self.st.findings.pop(c, None)
            self.st.quarantine = {k: q for k, q in self.st.quarantine.items()
                                  if k[0] != c or q.kind == OPERATOR_HOLD}
            t.outcome, t.new, t.full, t.changed, t.detail = "ok", True, True, int(ns.days[0]), ""
            t.confirmed = True
            self.revived.append(c)


def _covers(p: Parsed, day: int) -> bool:
    i = int(p.days.searchsorted(day))
    return i < len(p.days) and int(p.days[i]) == day


def _has(s: SeriesData | None, day: int) -> bool:
    return s is not None and s.pos(day) >= 0


def _visible(st: State, c: str, day: int) -> tuple[int, bool]:
    """補正を重ねた後の (day までの本数, day の足があるか)。"""
    s = st.series.get(c)
    if s is None:
        return 0, False
    if not st.overrides.for_code(c):
        return s.upto(day), s.pos(day) >= 0
    d = st.overrides.view(s).days
    n = int(d.searchsorted(day, side="right"))
    return n, n > 0 and int(d[n - 1]) == day


def _week(d: int) -> tuple[int, int]:
    y, w, _ = from_day(d).isocalendar()
    return y, w


def update_prices(store: PriceStore | None, codes: list[str], run_date: date, provider: Provider, *,
                  now: datetime, attempt: str = "normal", approval: dict | None = None,
                  sleep: Callable[[float], Any] = time.sleep, config: dict | None = None,
                  overrides: Any = None) -> UpdateResult:
    """run_date の足を取り込み、検査・隔離・除外判定を行う。入力の store は変更しない。"""
    base = store if store is not None else PriceStore()
    try:
        if attempt not in ATTEMPTS:
            raise PipelineError("invalid_request", f"unknown attempt: {attempt}")
        cfg = load_settings(config)
        run, seen, cap = check_run(run_date, now, cfg)
        want = clean_codes(codes)
        ov = load_overrides(overrides)
        used = set(filter(None, base._state().meta.get("approvals_used", "").split(",")))
        limit = parse_approval(approval, run, used)
        return _update(base, want, run, seen, cap, provider, attempt, limit, used, waiter(provider, sleep), cfg,
                       ov, approval is not None)
    except PipelineError as e:
        return failed(base, e)


def _update(base: PriceStore, codes: list[str], run: int, now: int, cap: int, provider: Provider, attempt: str,
            limit: int | None, used: set[str], sleep: Callable, cfg: dict, ov: Overrides,
            had_approval: bool) -> UpdateResult:
    g, exc = cfg["ingest"], cfg["exclusion"]
    st = base._state().copy() if base._state().meta else new_state(run, cfg, ov)
    prev_ov = st.overrides
    st.overrides = ov
    st.meta["invalid_dividend_yield"] = repr(float(cfg["gate"]["invalid_dividend_yield"]))
    prev_run = st.geti("last_run")
    forward = run >= prev_run
    rolled = roll_forward(st, run, cfg) if forward and attempt != "replay" else None

    clock = max(run, prev_run)
    ing = Ingestor(st, provider, cfg, now, cap, run, clock)
    ing.tracks = {c: Track() for c in codes}
    ing.settle_kept(codes)
    blocked = st.blocking()
    overlap = int(g["overlap_sessions"])

    live = [c for c in codes if c in st.series and not st.series[c].legacy]
    new = [c for c in codes if c not in st.series]
    revive: list[str] = []
    for c in codes:
        if c in st.legacy:
            if run >= st.legacy[c].delisted:
                revive.append(c)
            else:
                ing.tracks[c].detail = "legacy_adjusted"
    disputed = [c for c in live if c in ing.open]
    live = [c for c in live if c not in ing.open]
    if attempt == "replay":
        # 再生では既にある足をそのまま使う
        live = [c for c in live if not _has(st.series[c], run)]
        rot: set[str] = set()
    else:
        rot = set(rotation(st, live, run, cfg)) if forward else set()
    anchor = max((int(st.series[c].days[-1]) for c in [*live, *disputed]), default=run)
    win = max(ing.start, shift_day(min(anchor, run), -overlap))
    full, inc, check = list(new), [], []
    for c in live:
        if c in blocked or int(st.series[c].days[-1]) < win:
            full.append(c)
        elif c in rot:
            check.append(c)
        else:
            inc.append(c)
    ing.incremental(inc, win)
    ing.recheck(disputed, win)
    ing.full(full)
    ing.revive(revive)
    # 巡回照合ができなかった銘柄は差分取得で確かめる
    missed = ing.full(check)
    for c in missed:
        ing.deferred[c] = ing.kept[c]
        ing.tracks[c].full = False
    ing.incremental(missed, win)
    full += check

    # 当日足がない銘柄と未照合の銘柄を再試行
    late_from = shift_day(run, -int(exc["late_window_sessions"]))
    no_trade = Counter(e.code for e in st.exclusions.values() if e.late == "late_no_trade" and late_from <= e.day < run)

    def pending() -> list[str]:
        out = []
        for c in codes:
            s, t = st.series.get(c), ing.tracks[c]
            if c in ing.open and t.mode:
                if ing.open[c].state == "open":
                    out.append(c)
                continue
            if _has(s, run) or (s is not None and s.legacy) or not t.mode:
                continue
            if no_trade[c] >= exc["late_no_trade_skip"] and t.outcome != "error":
                t.skipped_retry = True
                continue
            out.append(c)
        return out

    retries = 0 if attempt == "replay" and run < prev_run else int(g["retry_count"])
    for _ in range(retries):
        todo = pending()
        if not todo:
            break
        sleep(g["retry_wait_sec"])
        whole = {c for c in todo if ing.tracks[c].full or c in ing.open}
        ing.incremental([c for c in todo if c not in whole], win)
        ing.full([c for c in todo if c in whole])

    # 検査。新しい異常は全期間を取り直してから隔離する
    evals = {}
    recheck = []
    for c in codes:
        if c not in st.series:
            continue
        t = ing.tracks[c]
        ov_changed = prev_ov.for_code(c) != ov.for_code(c)
        if t.full or c in blocked or ov_changed or c in ing.kept:
            if t.changed is None and not ov_changed and c not in blocked and not t.new:
                continue
            ev = evaluate(st, c, cfg)
        elif t.changed is not None:
            ev = evaluate(st, c, cfg, since=t.changed)
            if any(h.quarantine and (c, h.day) not in st.quarantine for h in ev.hits):
                ing.refetch[c] = "gate"
                recheck.append(c)
                continue
        else:
            continue
        evals[c] = ev
    if recheck:
        before = {c: ing.tracks[c].outcome for c in recheck}
        ing.full(recheck)
        for c in recheck:
            if ing.tracks[c].outcome == "error":
                ing.tracks[c].outcome = before[c]
            evals[c] = evaluate(st, c, cfg)

    tr = Transitions()
    qcodes = {k[0] for k in st.quarantine} | {norm_code(e["code"]) for e in ov.entries if e["type"] == "hold"}
    for c in codes:
        if c in qcodes:
            apply_holds(st, c, clock, tr)  # 取り下げた保留は直後の reconcile で再判定する
        if c in evals:
            reconcile(st, c, evals[c], clock, cfg, tr, new_code=ing.tracks[c].new)
        if c in qcodes or c in evals:
            advance(st, c, clock, cfg, tr)

    # 遅れて届いた足の事後分類
    late = []
    for k, e in sorted(st.exclusions.items()):
        if e.late or e.reason not in _GAP_REASONS or e.day >= run:
            continue
        s = st.series.get(e.code)
        i = s.pos(e.day) if s is not None else -1
        if i >= 0:
            kind = "late_no_trade" if s.values[i, 4] == 0 else "late_arrival"  # type: ignore[union-attr]
            st.exclusions[k] = replace(e, late=kind)
            late.append({"code": e.code, "date": iso(e.day), "kind": kind})

    # 状態と除外
    blocked = st.blocking()
    hold = int(cfg["quarantine"]["hold_sessions"])
    aged = []
    for c, m in sorted(ing.open.items()):
        if c in ing.tracks and m.state == "open" and elapsed(m.since, clock) >= hold:
            ing._put(replace(m, state="long_hold"))
            aged.append(mismatch_dict(ing.open[c]))
    status: dict[str, dict[str, Any]] = {}
    counted: dict[str, str] = {}
    long_held: dict[str, str] = {}
    large: dict[str, int] = {}
    exempt_now: dict[str, str] = {}
    for c in codes:
        t = ing.tracks[c]
        n, has = _visible(st, c, run)
        fresh = "absent" if n == 0 else "current" if has else "missing_run_date"
        mm = ing.open.get(c)
        if mm is not None and mm.affects_from > run:
            mm = None
        check_state = ("unverified" if mm is not None else "verified" if t.confirmed
                       else "reused" if has else "none")
        status[c] = {"fetch_outcome": t.outcome, "freshness": fresh, "verification": check_state,
                     "history": "sufficient" if n >= cfg["history"]["sufficient_bars"] else "short",
                     "bars": n, "attempts": t.attempts}
        if t.detail:
            status[c]["detail"] = t.detail
        if t.skipped_retry:
            status[c]["retry_skipped"] = True
        qs = [q for q in blocked.get(c, ()) if q.day <= run]
        ex = st.exemptions.get(c)
        if ex is not None and ex.since > run:
            ex = None
        if qs:
            act = [q for q in qs if q.state == "active"]
            if not act:
                long_held[c] = LONG_HOLD
                if ex is not None:
                    del st.exemptions[c]
                continue
            if ex is not None:
                if elapsed(ex.since, run) >= hold:
                    for q in act:
                        st.quarantine[(c, q.day)] = replace(q, state="long_hold")
                    long_held[c] = LONG_HOLD
                    del st.exemptions[c]
                else:
                    exempt_now[c] = ex.kind
                continue
            counted[c] = QUARANTINED
            big = [q.day for q in act if q.kind in gate.LARGE_KINDS]
            if big:
                large[c] = max(big)
            continue
        if mm is not None or c in revive and c in st.legacy:
            if mm is not None and mm.state == "long_hold":
                long_held[c] = LONG_HOLD
                st.exemptions.pop(c, None)
                continue
            if ex is not None and ex.kind == "split_delay":
                del st.exemptions[c]
                ex = None
            if ex is not None:
                if elapsed(ex.since, run) >= hold:
                    long_held[c] = LONG_HOLD
                else:
                    exempt_now[c] = ex.kind
                continue
            counted[c] = UNVERIFIED if mm is not None else LEGACY_ONLY
            continue
        if fresh == "current":
            if ex is not None:
                del st.exemptions[c]
            st.exclusions.pop((c, run), None)
            continue
        reason = FETCH_ERROR if t.outcome == "error" else NO_DATA if fresh == "absent" else MISSING
        if ex is not None:
            if ex.kind == "split_delay":
                del st.exemptions[c]  # 分割は解消した。欠損は通常の除外
            elif elapsed(ex.since, run) >= hold:
                long_held[c] = LONG_HOLD
                continue
            else:
                exempt_now[c] = ex.kind
                continue
        counted[c] = reason

    n_err = sum(1 for r in counted.values() if r == FETCH_ERROR)
    n_unv = sum(1 for r in counted.values() if r == UNVERIFIED)
    dec = decide(counted, large, n_err, len(codes), run, now, attempt, limit, cfg)
    reasons = list(dec.reasons)
    for c, kind in dec.exempt.items():
        st.exemptions[c] = Exemption(c, run, kind)
        exempt_now[c] = kind
        del counted[c]
    if dec.approval_used:
        st.meta["approvals_used"] = ",".join(sorted(used | {iso(run)}))
    for c, kind in exempt_now.items():
        same_day = kind == "split_delay" and st.exemptions[c].since == run
        reasons.append("price_split_delay_exempted" if same_day else "price_exempted")
    if len(long_held) >= cfg["quarantine"]["long_hold_degraded"]:
        reasons.append("price_long_hold")

    excluded = {**counted, **long_held, **{c: EXEMPTED for c in exempt_now}}
    excluded = dict(sorted(excluded.items()))
    for c, r in excluded.items():
        st.exclusions[(c, run)] = Exclusion(c, run, r)

    notices: list[dict[str, Any]] = []
    rep_n = int(exc["repeat_notice"])
    repeated = []
    for c in counted:
        streak, d = 0, run
        while (c, d) in st.exclusions:
            streak += 1
            d = shift_day(d, -1)
        if streak >= rep_n and streak % rep_n == 0:
            repeated.append({"code": c, "sessions": streak, "reason": counted[c]})
    if repeated:
        reasons.append("price_repeated_exclusion")
        notices.append({"type": "repeated_exclusion", "items": repeated})
    if tr.auto_released:
        reasons.append("price_quarantine_released")
        notices.append({"type": "quarantine_auto_released", "items": [quarantine_dict(q) for q in tr.auto_released]})
    if tr.review:
        reasons.append("price_review_pending")
        notices.append({"type": "review_pending", "items": [_f(f) for f in tr.review]})
    last_notice = st.geti("long_hold_notice")
    if long_held and forward and (not last_notice or last_notice == run or _week(last_notice) != _week(run)):
        st.meta["long_hold_notice"] = str(run)
        notices.append({"type": "long_hold_weekly", "count": len(long_held), "codes": sorted(long_held)})

    detail: dict[str, Any] = {"excluded": len(counted), "exempted": len(exempt_now),
                              "long_hold": len(long_held), "fetch_errors": n_err}
    if n_unv:
        detail["unverified"] = n_unv
    if notices:
        detail["notices"] = [n["type"] for n in notices]
    outcome = Outcome.of(reasons, **detail)
    report: dict[str, Any] = {
        "run_date": iso(run), "attempt": attempt, "codes": len(codes), "start": iso(st.geti("start")),
        "settled_through": iso(cap),
        "summary": {k: dict(sorted(Counter(v[k] for v in status.values()).items()))
                    for k in ("fetch_outcome", "freshness", "history", "verification")},
        "status": status,
        "decision": dec.info,
        "excluded": excluded,
        "exempted": dict(sorted(exempt_now.items())),
        "long_hold": sorted(long_held),
        "quarantine": {
            "active": [quarantine_dict(q) for c in codes for q in st.blocking().get(c, ())],
            "opened": [quarantine_dict(q) for q in tr.opened],
            "released": [quarantine_dict(q) for q in tr.released],
            "auto_released": [quarantine_dict(q) for q in tr.auto_released],
            "moved_to_long_hold": [quarantine_dict(q) for q in tr.long_held],
        },
        "unverified": {
            "active": [mismatch_dict(ing.open[c]) for c in codes if c in ing.open],
            "opened": sorted(ing.opened),
            "resolved": ing.resolved,
            "moved_to_long_hold": aged,
        },
        "gate": [_f(f) for c in sorted(evals) for f in evals[c].findings
                 if f.kind in gate.PASS_KINDS and f.day >= (ing.tracks[c].changed or run)],
        "review_pending": [_f(f) for c in codes for f in st.findings.get(c, ()) if f.kind in gate.REVIEW_KINDS],
        "late": late,
        "ingest": {"new": len(new), "incremental": len(inc), "full": len(full), "rotation": len(rot),
                   "refetched": dict(sorted(ing.refetch.items())), "kept_existing": dict(sorted(ing.kept.items())),
                   "notes": {c: t.notes for c, t in ing.tracks.items() if t.notes},
                   "invalid_bars": ing.invalid, "actions": ing.revised,
                   "rotation_deferred": dict(sorted(ing.deferred.items())),
                   "unsettled_dropped": ing.unsettled, "revived": sorted(ing.revived)},
        "rolled_forward": rolled,
        "notices": notices,
    }
    if had_approval and limit is None:
        report["decision"]["approval"] = "already_used"
    if outcome.failed:
        log.warning("price update failed: %s %s", outcome.reasons, dec.info)
        return UpdateResult(base, excluded, outcome, report)
    cutoff = shift_day(run, -int(exc["log_retention_sessions"]))
    st.exclusions = {k: e for k, e in st.exclusions.items() if e.day >= cutoff}
    st.meta["last_run"] = str(clock)
    mark_settled(st, cap)
    return UpdateResult(PriceStore(st), excluded, outcome, report)


def _f(f: Any) -> dict[str, str]:
    return {"code": f.code, "date": iso(f.day), "kind": f.kind, "detail": f.detail}
