"""値幅制限に基づく検査と、上場前の埋め草の判定（純関数）。"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from stockradar.prices.adjust import Expanded, expand
from stockradar.prices.config import limit_range
from stockradar.prices.model import BOUNDARY, LISTED, TRIMMED, TRIMMED_BOUNDARY, Finding

EXPANDED = "expanded_limit"
MINOR = "minor"
POST_LISTING = "post_listing"
MODERATE = "moderate"
LARGE = "large"
ABSURD = "absurd"
MISALIGNED = "split_misaligned"
INVALID_DIV = "invalid_dividend"
UNSCALED_DIV = "unscaled_dividend"
PARTIAL = "partial_adjustment"
ACCEPTED = "accepted"

PASS_KINDS = (EXPANDED, MINOR, POST_LISTING)
QUARANTINE_KINDS = (MODERATE, LARGE, ABSURD, MISALIGNED)
LARGE_KINDS = (LARGE, ABSURD, MISALIGNED)
REVIEW_KINDS = (UNSCALED_DIV, PARTIAL)


@dataclass(frozen=True)
class Hit:
    i: int
    day: int
    kind: str
    ratio: float
    excess: float

    @property
    def quarantine(self) -> bool:
        return self.kind in QUARANTINE_KINDS

    def finding(self, code: str) -> Finding:
        return Finding(code, self.day, self.kind, f"ratio={self.ratio:.4f} excess={self.excess:.2f}")


def detect_prelisting(days: np.ndarray, volume: np.ndarray, start: int, cfg: dict) -> tuple[str, int]:
    """(判定, 除去する先頭本数)。開始日の境界から続く埋め草も除去し、区別して記録する。
    判定は初回取込の一度だけで、開始日を繰り上げた後には行わない。"""
    p = cfg["prelisting"]
    head, run = int(p["head_bars"]), int(p["min_run"])
    n = len(days)
    boundary = n == 0 or int(days[0]) <= start + int(p["boundary_days"])
    z = volume == 0
    for st in range(min(head, n)):
        if n > st + run and z[st:st + run].all():
            nz = np.nonzero(~z[st:])[0]
            if len(nz) == 0:
                break
            return (TRIMMED_BOUNDARY if boundary else TRIMMED), st + int(nz[0])
    return (BOUNDARY if boundary else LISTED), 0


def is_listing(listing: str) -> bool:
    return listing in (LISTED, TRIMMED, TRIMMED_BOUNDARY)


class _Stats:
    def __init__(self, v: np.ndarray, ex: Expanded):
        self.o, self.h, self.l, self.c, self.v = (v[:, k] for k in range(5))
        self.sp = ex.split * ex.spin
        self.dv = ex.div
        n = len(v)
        self.base = np.full(n, np.nan)
        self.r = np.full(n, np.nan)
        prev = self.c[:-1] / self.sp[1:]
        self.base[1:] = prev - self.dv[1:]
        self.r[1:] = self.c[1:] / prev
        self.L = limit_range(np.nan_to_num(self.base, nan=100.0))
        self.up = (self.h - self.base) / self.L
        self.dn = (self.base - self.l) / self.L
        self.exc = np.maximum(self.up, self.dn)


def _classify(s: _Stats, i: int, g: dict, offset: int, listed: bool) -> str:
    r, exc = float(s.r[i]), float(s.exc[i])
    big = g["absurd_ratio"]
    if exc > big or r > big or r < 1 / big:
        return ABSURD
    w = int(g["misalign_window"])
    lo = max(0, i - w)
    lr = math.log(r)
    for j in np.nonzero(s.sp[lo:i + w + 1] != 1)[0] + lo:
        ls = math.log(s.sp[j])
        if abs(lr + ls) < g["misalign_log_tol"] or abs(lr - ls) < g["misalign_log_tol"]:
            return MISALIGNED
    sgn = 1 if s.up[i] > s.dn[i] else -1

    def at_limit(j: int) -> bool:
        if j < 1:
            return False
        return bool((s.c[j] - s.base[j]) / s.L[j] * sgn >= g["at_limit"] or s.v[j] == 0)

    if exc <= g["expanded_max"] and at_limit(i - 1) and at_limit(i - 2):
        return EXPANDED
    if listed and i + offset <= g["post_listing_bars"]:
        return POST_LISTING
    if exc <= g["minor_max"]:
        return MINOR
    return MODERATE if g["moderate_low"] < r < g["moderate_high"] else LARGE


def scan(days: np.ndarray, v: np.ndarray, actions: dict, cfg: dict, *, listed: bool = False,
         since: int | None = None, ex: Expanded | None = None) -> list[Hit]:
    """値幅を超えた足を分類する。since を与えるとその日以降だけ返す。"""
    g = cfg["gate"]
    n = len(days)
    if n < 2:
        return []
    if ex is None:
        ex = expand(days, v[:, 3], actions, g["invalid_dividend_yield"])
    off = 0
    if since is not None:
        first = int(np.searchsorted(days, since))
        if first >= n:
            return []
        off = max(0, first - int(g["misalign_window"]) - 3)
        if off:
            days, v = days[off:], v[off:]
            ex = Expanded(ex.split[off:], ex.spin[off:], ex.div[off:], ex.invalid_div, ex.has_events)
    s = _Stats(v, ex)
    out = []
    with np.errstate(invalid="ignore"):
        idx = np.nonzero(s.exc > g["tolerance"])[0]
    for i in idx.tolist():
        d = int(days[i])
        if since is not None and d < since:
            continue
        out.append(Hit(i + off, d, _classify(s, i, g, off, listed), float(s.r[i]), float(s.exc[i])))
    return out


def review(code: str, days: np.ndarray, v: np.ndarray, ex: Expanded, cfg: dict) -> list[Finding]:
    """値は通したまま記録する項目（不正配当、分割日の過大配当、部分調整）。"""
    g = cfg["gate"]
    out = [Finding(code, d, INVALID_DIV, f"dividend={val:g}") for d, val in ex.invalid_div]
    u = g["unscaled_dividend"]
    sp, dv, c, o = ex.split, ex.div, v[:, 3], v[:, 0]
    cand = np.nonzero((dv > 0) & (sp >= u["min_split"]))[0]
    if len(cand):
        di = np.nonzero(dv > 0)[0]
        yl = {int(i): float(dv[i] / (c[i - 1] / sp[i])) for i in di}
        for i in cand.tolist():
            k = float(sp[i])
            others = [y for j, y in yl.items() if j != i and abs(j - i) < u["window_bars"]]
            if not others:
                continue
            ref, y = float(np.median(others)), yl[i]
            drop = 1 - o[i] / (c[i - 1] / k)
            prev = [j for j in yl if j < i]
            same = bool(prev) and sp[prev[-1]] == 1 and \
                abs(dv[i] / (dv[prev[-1]] / np.prod(sp[prev[-1] + 1:i])) - 1) < u["same_tol"]
            if (same and y > u["same_min_yield"]) or (
                    y > u["min_yield"] and y / ref > max(u["min_multiple"], u["split_factor"] * k)
                    and drop < (y + y / k) / 2):
                out.append(Finding(code, int(days[i]), UNSCALED_DIV,
                                   f"yield={y:.4f} ref={ref:.4f} split={k:g} open_drop={drop:.4f}"))
    p = g["partial_adjust"]
    lots = v[:, 4] / p["lot"]
    off = np.abs(lots - np.round(lots)) > 1e-4
    cnt = int(off.sum())
    if cnt and cnt / len(lots) < p["max_share"]:
        out.append(Finding(code, int(days[int(np.argmax(off))]), PARTIAL, f"bars={cnt}"))
    return out
