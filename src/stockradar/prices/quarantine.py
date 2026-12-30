"""検査結果の反映と隔離の状態遷移。"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

from stockradar.prices import gate
from stockradar.prices.adjust import expand
from stockradar.prices.config import elapsed, shift_day, to_day
from stockradar.prices.model import Finding, Quarantine, close_enough
from stockradar.prices.store import State

OPERATOR_HOLD = "operator_hold"


@dataclass
class Evaluation:
    hits: list[gate.Hit]
    findings: list[Finding]
    since: int | None


@dataclass
class Transitions:
    opened: list[Quarantine] = field(default_factory=list)
    released: list[Quarantine] = field(default_factory=list)
    auto_released: list[Quarantine] = field(default_factory=list)
    long_held: list[Quarantine] = field(default_factory=list)
    review: list[Finding] = field(default_factory=list)


def evaluate(st: State, code: str, cfg: dict, since: int | None = None) -> Evaluation:
    s = st.series[code]
    ov = st.overrides
    v = ov.view(s)
    ex = expand(v.days, v.values[:, 3], v.actions, cfg["gate"]["invalid_dividend_yield"])
    if since is not None:
        # 後から届いた分割で、直前の足の分類が変わりうる
        since = shift_day(since, -int(cfg["gate"]["misalign_window"]) - 1)
    hits = gate.scan(v.days, v.values, v.actions, cfg, listed=gate.is_listing(s.listing), since=since, ex=ex)
    out, fnd = [], []
    for h in hits:
        if ov.accepted(code, h.day, h.ratio):
            fnd.append(Finding(code, h.day, gate.ACCEPTED, f"{h.kind} ratio={h.ratio:.4f}"))
            continue
        out.append(h)
        if not h.quarantine:
            fnd.append(h.finding(code))
    if not s.legacy:
        fixed = ov.corrected_days(code)
        for f in gate.review(code, v.days, v.values, ex, cfg):
            if f.kind in gate.REVIEW_KINDS and (f.day in fixed or ov.accepted(code, f.day)):
                continue
            fnd.append(f)
    return Evaluation(out, fnd, since)


def record(st: State, code: str, ev: Evaluation, tr: Transitions) -> None:
    old = st.findings.get(code, ())
    keep = [] if ev.since is None else [
        f for f in old if f.day < ev.since and f.kind in (*gate.PASS_KINDS, gate.ACCEPTED)]
    new = tuple(sorted({*keep, *ev.findings}))
    seen = {(f.day, f.kind) for f in old}
    tr.review += [f for f in ev.findings if f.kind in gate.REVIEW_KINDS and (f.day, f.kind) not in seen]
    if new:
        st.findings[code] = new
    else:
        st.findings.pop(code, None)


def reconcile(st: State, code: str, ev: Evaluation, run: int, cfg: dict, tr: Transitions, *,
              new_code: bool = False) -> None:
    """検査結果と隔離状態を突き合わせる。"""
    q = cfg["quarantine"]
    hold = int(q["hold_sessions"])
    record(st, code, ev, tr)
    cur = {h.day: h for h in ev.hits if h.quarantine}
    old: Quarantine | None
    for key in [k for k in st.quarantine if k[0] == code]:
        old = st.quarantine[key]
        if old.kind == OPERATOR_HOLD or (ev.since is not None and old.day < ev.since) or old.day in cur:
            continue
        if old.state in ("released", "accepted"):
            continue
        acc = st.overrides.accepted(code, old.day, old.ratio)
        done = replace(old, state="accepted" if acc else "released", closed=run,
                       note=acc["note"] if acc else "resolved")
        st.quarantine[key] = done
        if old.blocking:
            tr.released.append(done)
    for d, h in sorted(cur.items()):
        key = (code, d)
        old = st.quarantine.get(key)
        if old is not None and old.kind == OPERATOR_HOLD and old.blocking:
            continue
        same = old is not None and close_enough(old.ratio, h.ratio, q["change_tolerance"])
        if old is not None and old.state == "auto_released" and same and h.kind == gate.MODERATE:
            continue
        if old is not None and old.blocking:
            upd = replace(old, kind=h.kind, ratio=h.ratio)
            if not same and h.kind == gate.MODERATE:
                upd = replace(upd, stable_since=max(old.stable_since, run))
            if upd.state == "long_hold" and h.kind == gate.MODERATE:
                upd = replace(upd, state="active", stable_since=run)
            st.quarantine[key] = upd
            continue
        # 直近の異常と新規編入銘柄の過去の異常は発生日から数える。
        # 既存銘柄で遅れて見つかった古い異常は発見日から数える。
        since = d if (new_code or elapsed(d, run) < hold) else run
        nq = Quarantine(code, d, h.kind, h.ratio, since, since, "active")
        st.quarantine[key] = nq
        tr.opened.append(nq)


def apply_holds(st: State, code: str, run: int, tr: Transitions) -> None:
    """運用者の「除外継続」。"""
    want = {}
    for e in st.overrides.held(code):
        d = to_day(e["date"]) if "date" in e else 0
        want[(code, d)] = e
    old: Quarantine | None
    for key in [k for k in st.quarantine if k[0] == code and st.quarantine[k].kind == OPERATOR_HOLD]:
        old = st.quarantine[key]
        if old.blocking and key not in want:
            done = replace(old, state="released", closed=run, note="hold_removed")
            st.quarantine[key] = done
            tr.released.append(done)
    for key, e in want.items():
        old = st.quarantine.get(key)
        if old is not None and old.kind == OPERATOR_HOLD and old.blocking:
            continue
        st.quarantine[key] = Quarantine(code, key[1], OPERATOR_HOLD, old.ratio if old else 0.0,
                                        old.since if old else run, run, "long_hold", 0, e["note"])


def advance(st: State, code: str, run: int, cfg: dict, tr: Transitions) -> None:
    """経過営業日による自動解除と長期保留への移行。"""
    hold = int(cfg["quarantine"]["hold_sessions"])
    for key in [k for k in st.quarantine if k[0] == code]:
        q = st.quarantine[key]
        if q.state != "active":
            continue
        if q.kind == gate.MODERATE:
            if elapsed(q.stable_since, run) >= hold:
                done = replace(q, state="auto_released", closed=run, note=f"unchanged_{hold}_sessions")
                st.quarantine[key] = done
                tr.auto_released.append(done)
        elif elapsed(q.since, run) >= hold:
            done = replace(q, state="long_hold")
            st.quarantine[key] = done
            tr.long_held.append(done)
