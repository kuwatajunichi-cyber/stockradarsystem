"""取込規則（初回取込、差分併合、全期間の非破壊併合）。純関数。"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field

import numpy as np

from stockradar.prices import gate
from stockradar.prices.adjust import Parsed, parse_frame
from stockradar.prices.config import from_day, is_session_day, iso
from stockradar.prices.model import SPLIT, Action, Mismatch, SeriesData, close_enough, make_series, revise
from stockradar.prices.overrides import Overrides
from stockradar.prices.provider import EMPTY, OK, FetchResult, Provider, safe_fetch

EXTREME_SPLIT = "extreme_split"


@dataclass
class Fetched:
    """取得と解析の結果。parsed は status が ok で解析できたときだけ入る。"""
    result: FetchResult
    parsed: Parsed | None = None
    error: str = ""
    unsettled: int = 0   # 上限日より後なので捨てた足とイベントの数
    rejected: str = ""   # 応答全体を採らなかった理由。このとき result は empty


def extreme_split(p: Parsed, cfg: dict) -> str:
    """極端な株式併合があれば説明を返す。提供元が併合を過去の足へ反映したかが定まらず、
    未調整値へ戻すと価格の精度と配当が失われる。"""
    lo = cfg["ingest"]["min_split_ratio"]
    for (d, kind), v in sorted(p.actions.items()):
        if kind == SPLIT and v < lo:
            return f"{EXTREME_SPLIT}:{iso(d)}:{v:g}"
    return ""


def fetch_parsed(provider: Provider, symbols: list[str], start: int, limit: int, cfg: dict, *,
                 index_mode: bool = False) -> dict[str, Fetched]:
    """提供元から取り込む唯一の入口。取得は現在まで行い、上限日より後は解析後に捨てる。
    極端な株式併合を含む応答は、上限日より後の併合も含めて判定し、空応答として扱う。"""
    out: dict[str, Fetched] = {}
    for sym, r in safe_fetch(provider, symbols, from_day(start)).items():
        f = out[sym] = Fetched(r)
        if r.status != OK:
            continue
        try:
            whole = parse_frame(r.frame, cfg["gate"]["ohlc_tolerance"], index_mode=index_mode)
            why = "" if index_mode else extreme_split(whole, cfg)
            if why:
                out[sym] = Fetched(FetchResult(EMPTY, None, why, r.attempts), rejected=EXTREME_SPLIT)
                continue
            f.parsed, f.unsettled = _settle(whole, limit)
        except (ValueError, TypeError, KeyError) as e:
            f.error = f"bad_frame: {e}"
    return out


def parse_result(r: FetchResult, cfg: dict, limit: int, *, index_mode: bool = False) -> tuple[Parsed, int]:
    """後の分割を戻してから、limit より後の足・イベント・不正値を捨てる。"""
    if r.status != OK or r.frame is None:
        raise ValueError("result has no frame")
    return _settle(parse_frame(r.frame, cfg["gate"]["ohlc_tolerance"], index_mode=index_mode), limit)


def _settle(p: Parsed, limit: int) -> tuple[Parsed, int]:
    n = int(np.searchsorted(p.days, limit, side="right"))
    acts = {k: v for k, v in p.actions.items() if k[0] <= limit}
    inv = [x for x in p.invalid if x[0] <= limit]
    dropped = (len(p.days) - n) + (len(p.actions) - len(acts)) + (len(p.invalid) - len(inv))
    if dropped:
        p = Parsed(p.days[:n], p.values[:n], acts, inv)
    if len(p.days):
        ok = is_session_day(p.days)
        if not ok.all():
            p.invalid += [(int(d), "non_session") for d in p.days[~ok]]
            p.days, p.values = p.days[ok], p.values[ok]
    return p, dropped


def clip(p: Parsed, start: int) -> Parsed:
    i = int(np.searchsorted(p.days, start))
    return Parsed(p.days[i:], p.values[i:], {k: v for k, v in p.actions.items() if k[0] >= start},
                  [x for x in p.invalid if x[0] >= start])


def first_ingest(code: str, p: Parsed, start: int, seen: int, cfg: dict, *, index_mode: bool = False
                 ) -> SeriesData | None:
    """ストアにない銘柄の初回取込。上場前判定はここだけで行う。"""
    p = clip(p, start)
    if not len(p.days):
        return None
    days, vals, acts = p.days, p.values, p.actions
    listing, trim = "boundary", 0
    if not index_mode:
        listing, cut = gate.detect_prelisting(days, vals[:, 4], start, cfg)
        if cut:
            trim = int(days[cut])
            days, vals = days[cut:], vals[cut:]
            acts = {k: v for k, v in acts.items() if k[0] > trim}
    ledger, _ = revise((), acts, seen, 0.0)
    return make_series(code, days, vals, ledger=ledger, listing=listing, trim_before=trim)


def _price_diff(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return (np.abs(a[:, :4] - b[:, :4]) / np.maximum(np.abs(a[:, :4]), 1e-12)).max(axis=1)


def _vol_diff(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return np.abs(a[:, 4] - b[:, 4]) / np.maximum(np.maximum(a[:, 4], b[:, 4]), 1.0)


@dataclass
class Merged:
    series: SeriesData
    status: str                      # appended / unchanged / refreshed / kept
    reason: str = ""
    changed_from: int | None = None  # 値が変わった最初の日
    notes: list[str] = field(default_factory=list)
    actions: list[Action] = field(default_factory=list)


def _diff_actions(old: dict, new: dict, lo: int, hi: int, tol: float) -> dict[tuple[int, str], float]:
    ch: dict[tuple[int, str], float] = {}
    for k in set(old) | set(new):
        if lo <= k[0] <= hi:
            a, b = old.get(k, 0.0), new.get(k, 0.0)
            if not close_enough(a, b, tol):
                ch[k] = b
    return ch


_INF = 2**31 - 1


@dataclass
class Discrepancy:
    """保存値と応答の食い違い。"""
    kind: str
    bars: dict[int, float] = field(default_factory=dict)                 # 日 -> 応答の終値
    actions: dict[tuple[int, str], float] = field(default_factory=dict)  # イベント -> 応答の値
    span: tuple[int, int] = (0, 0)                                       # 対象日を持たない場合の範囲

    @property
    def first(self) -> int:
        ds = [*self.bars, *(d for d, _ in self.actions)]
        return min(ds) if ds else self.span[0]

    @property
    def last(self) -> int:
        ds = [*self.bars, *(d for d, _ in self.actions)]
        return max(ds) if ds else self.span[1]

    def dump(self) -> str:
        return json.dumps({"bars": [[d, v] for d, v in sorted(self.bars.items())],
                           "actions": [[d, k, v] for (d, k), v in sorted(self.actions.items())]},
                          separators=(",", ":"))

    @classmethod
    def of(cls, m: Mismatch) -> "Discrepancy":
        o = json.loads(m.observed) if m.observed else {}
        return cls(m.kind, {int(d): float(v) for d, v in o.get("bars", [])},
                   {(int(d), k): float(v) for d, k, v in o.get("actions", [])}, (m.first, m.last))

    def union(self, other: "Discrepancy") -> "Discrepancy":
        kind = self.kind if self.kind != "price_mismatch" else other.kind
        return Discrepancy(kind, {**self.bars, **other.bars}, {**self.actions, **other.actions},
                           (min(self.first, other.first), max(self.last, other.last)))

    def record(self, code: str, since: int, cause: str = "") -> Mismatch:
        body = self.dump()
        # 補正表（YAML）で数値と解釈されないよう英字で始める
        ident = "m" + hashlib.sha256(f"{code}|{self.kind}|{self.first}|{body}".encode()).hexdigest()[:12]
        return Mismatch(code, ident, self.kind, self.first, self.last, since, "open", cause, body)

    def covered_by(self, p: Parsed, s: SeriesData) -> bool:
        """応答が食い違いの対象をすべて含むか。"""
        if not len(p.days):
            return False
        if self.bars and not np.isin(np.fromiter(self.bars, np.int32, len(self.bars)), p.days).all():
            return False
        lo, hi = int(p.days[0]), int(p.days[-1])
        top = _INF if hi >= int(s.days[-1]) else hi
        if any(not lo <= d <= top for d, _ in self.actions):
            return False
        if not self.bars and not self.actions:
            return bool(np.isin(p.days, s.days).any())
        return True


def _same_as_kept(kept: list[Discrepancy]) -> tuple[dict[int, list[float]], dict[tuple[int, str], list[float]]]:
    bars: dict[int, list[float]] = {}
    acts: dict[tuple[int, str], list[float]] = {}
    for k in kept:
        for d, v in k.bars.items():
            bars.setdefault(d, []).append(v)
        for key, v in k.actions.items():
            acts.setdefault(key, []).append(v)
    return bars, acts


def _drop_kept(diff: Discrepancy, kept: Iterable[Mismatch], g: dict) -> Discrepancy:
    """運用者が保存値を採った食い違いと同じ観測は、食い違いに数えない。"""
    ks = [Discrepancy.of(m) for m in kept]
    if not ks:
        return diff
    bars, acts = _same_as_kept(ks)
    diff.bars = {d: v for d, v in diff.bars.items()
                 if not any(close_enough(v, x, g["price_tolerance"]) for x in bars.get(d, ()))}
    diff.actions = {k: v for k, v in diff.actions.items()
                    if not any(close_enough(v, x, g["action_tolerance"]) for x in acts.get(k, ()))}
    return diff


def _kept_mask(common: np.ndarray, new_close: np.ndarray, kept: list[Mismatch], g: dict) -> np.ndarray:
    bars, _ = _same_as_kept([Discrepancy.of(m) for m in kept])
    return np.array([any(close_enough(float(v), x, g["price_tolerance"]) for x in bars.get(int(d), ()))
                     for d, v in zip(common, new_close)], dtype=bool)


def merge_incremental(s: SeriesData, p: Parsed, start: int, seen: int, cfg: dict,
                      kept: Iterable[Mismatch] = ()) -> Merged | Discrepancy:
    """差分併合。過去の足は書き換えない。食い違えば全期間再取得が要る食い違いを返す。"""
    g = cfg["ingest"]
    kept = list(kept)
    lo = max(start, s.trim_before)
    p = clip(p, lo)
    if not len(p.days):
        return Merged(s, "kept", "empty_response")
    last = int(s.days[-1])
    common, io_, in_ = np.intersect1d(s.days, p.days, assume_unique=True, return_indices=True)
    if not len(common):
        return Discrepancy("no_overlap", span=(last, last))
    keep = np.array([int(d) not in s.filled for d in common], dtype=bool) if s.filled else np.ones(len(common), bool)
    if kept:
        keep = keep & ~_kept_mask(common, p.values[in_, 3], kept, g)
    ov, nv = s.values[io_][keep], p.values[in_][keep]
    bad = _price_diff(ov, nv) > g["price_tolerance"] if len(ov) else np.zeros(0, bool)
    first = int(p.days[0])
    # 応答の先頭より前のイベントは比較しない
    diff = _drop_kept(Discrepancy("price_mismatch",
                                  {int(d): float(v) for d, v in zip(common[keep][bad], nv[bad, 3])},
                                  _diff_actions(s.actions, p.actions, first, last, g["action_tolerance"])),
                      kept, g)
    if diff.actions:
        diff.kind = "action_mismatch"
    if diff.bars or diff.actions:
        return diff
    changed: int | None = None
    notes: list[str] = []
    vals = s.values
    if len(ov):
        vd = _vol_diff(ov, nv) > g["volume_tolerance"]
        if vd.any():
            # 出来高だけの修正は全期間再取得をせず、その足だけ更新する
            vals = s.values.copy()
            idx = io_[keep][vd]
            vals[idx, 4] = nv[vd, 4]
            changed = int(s.days[idx[0]])
            notes.append(f"volume_revised:{int(vd.sum())}")
    # 新しい足と、遅れて届いた途中の足を加える
    tail = (p.days > s.days[0]) & ~np.isin(p.days, common, assume_unique=True)
    # 最終足より後に先着していたイベントが消えた場合も反映する
    ch = _diff_actions(s.actions, p.actions, last + 1, _INF, g["action_tolerance"])
    ledger, added = revise(s.ledger, ch, seen, g["action_tolerance"])
    days = s.days
    if tail.any():
        days = np.concatenate([s.days, p.days[tail]])
        vals = np.concatenate([vals, p.values[tail]])
        if p.days[tail][0] < last:
            order = np.argsort(days, kind="stable")
            days, vals = days[order], vals[order]
        t0 = int(p.days[tail][0])
        changed = t0 if changed is None else min(changed, t0)
    if changed is None and not added:
        return Merged(s, "unchanged")
    out = make_series(s.code, days, vals, ledger=ledger, legacy=s.legacy, listing=s.listing,
                      trim_before=s.trim_before, filled=s.filled)
    return Merged(out, "appended", changed_from=changed, notes=notes, actions=added)


def _qhits(s: SeriesData, ov: Overrides, cfg: dict) -> dict[int, gate.Hit]:
    v = ov.view(s)
    return {h.day: h for h in gate.scan(v.days, v.values, v.actions, cfg, listed=gate.is_listing(s.listing))
            if h.quarantine and not ov.accepted(s.code, h.day, h.ratio)}


def merge_full(s: SeriesData, p: Parsed, start: int, seen: int, cfg: dict, ov: Overrides,
               *, guard: bool = True, kept: Iterable[Mismatch] = (), require: Discrepancy | None = None,
               force: bool = False
               ) -> Merged:
    """全期間の取り直しを足単位で併合する。既存の正常な足は失わない。"""
    g = cfg["ingest"]
    kept = list(kept)
    p = clip(p, max(start, s.trim_before))
    if s.trim_before:
        p.actions = {k: v for k, v in p.actions.items() if k[0] > s.trim_before}
    if not len(p.days):
        return Merged(s, "kept", "empty_response")
    if not len(s):
        raise ValueError("empty series")
    first, last_new, last_old = int(p.days[0]), int(p.days[-1]), int(s.days[-1])
    common, io_, in_ = np.intersect1d(s.days, p.days, assume_unique=True, return_indices=True)
    if not len(common):
        return Merged(s, "kept", "no_overlap")
    notes: list[str] = []
    invalid = {d for d, _ in p.invalid}
    lost = [int(d) for d in np.setdiff1d(s.days, p.days, assume_unique=True)
            if int(d) not in s.filled and int(d) not in invalid]
    if lost:
        notes.append(f"short_response:kept={len(lost)}")
    kept_bad = [d for d in invalid if s.pos(d) >= 0]
    if kept_bad:
        notes.append(f"invalid_bars_kept={len(kept_bad)}")

    if require is not None and not require.covered_by(p, s):
        return Merged(s, "kept", "mismatch_not_covered", notes=notes)
    hi = _INF if last_new >= last_old else last_new
    ch = _diff_actions(s.actions, p.actions, first, hi, g["action_tolerance"])
    in_range = sum(1 for k in s.actions if first <= k[0] <= hi)
    if kept:
        ch = _drop_kept(Discrepancy("action_mismatch", actions=ch), kept, g).actions
    if not force and ch and in_range >= g["mass_action_loss"] \
            and not any(first <= k[0] <= hi for k in p.actions):
        return Merged(s, "kept", "actions_lost", notes=notes)
    ledger, added = revise(s.ledger, ch, seen, g["action_tolerance"])

    ov_, nv = s.values[io_], p.values[in_]
    diff = (_price_diff(ov_, nv) > g["price_tolerance"]) | (_vol_diff(ov_, nv) > g["volume_tolerance"])
    if s.filled:
        diff &= np.array([int(d) not in s.filled for d in common], dtype=bool)
    if kept:
        diff &= ~_kept_mask(common, nv[:, 3], kept, g)
    vals = s.values.copy()
    vals[io_[diff]] = nv[diff]
    extra = ~np.isin(p.days, common, assume_unique=True)
    days = s.days
    if extra.any():
        days = np.concatenate([s.days, p.days[extra]])
        vals = np.concatenate([vals, p.values[extra]])
        order = np.argsort(days, kind="stable")
        days, vals = days[order], vals[order]
    touched = [int(d) for d in common[diff]] + [int(d) for d in p.days[extra]] + [a.day for a in added]
    if not touched:
        return Merged(s, "unchanged", notes=notes)
    out = make_series(s.code, days, vals, ledger=ledger, legacy=s.legacy, listing=s.listing,
                      trim_before=s.trim_before, filled=s.filled)
    n_rev = int(diff.sum())
    if n_rev:
        notes.append(f"bars_revised={n_rev}")
    if guard and not force and n_rev:
        revised = set(int(d) for d in common[diff])
        before = _qhits(s, ov, cfg)
        w = int(cfg["gate"]["misalign_window"])
        act_pos = [int(np.searchsorted(out.days, a.day)) for a in added]
        for d, h in _qhits(out, ov, cfg).items():
            if d in before or d > last_old:
                continue
            prev = int(out.days[h.i - 1])
            if (d in revised or prev in revised) and not any(abs(h.i - ap) <= w for ap in act_pos):
                return Merged(s, "kept", f"gate_rejected:{iso(d)}:{h.kind}", notes=notes)
    return Merged(out, "refreshed", changed_from=min(touched), notes=notes, actions=added)
