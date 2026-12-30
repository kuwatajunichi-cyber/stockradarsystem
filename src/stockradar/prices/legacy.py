"""移行時の旧キャッシュ取込（継ぎ足しと個別足の補完）。"""
from __future__ import annotations

import io
import zipfile
from collections.abc import Iterable, Mapping
from pathlib import PurePosixPath

import numpy as np
import pandas as pd

from stockradar.core.outcome import PipelineError
from stockradar.prices import gate
from stockradar.prices.adjust import apply_factors, expand, factors, snap, snap_volume, split_valid
from stockradar.prices.config import index_to_days, is_session_day, iso, norm_code, shift_day
from stockradar.prices.model import SeriesData, make_series
from stockradar.prices.overrides import Overrides
from stockradar.prices.series import OHLCV, POLICY_SPLIT_AND_DIVIDEND

Bars = tuple[np.ndarray, np.ndarray]


def read_legacy_zip(b: bytes) -> dict[str, pd.DataFrame]:
    """旧 ohlc_store.zip（<code>.csv）を読む。壊れていれば price_store_corrupt。"""
    out: dict[str, pd.DataFrame] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(b)) as zf:
            for name in sorted(zf.namelist()):
                p = PurePosixPath(name.replace("\\", "/"))
                if p.suffix.lower() != ".csv" or p.stem.startswith("_"):
                    continue
                df = pd.read_csv(io.BytesIO(zf.read(name)), encoding="utf-8-sig")
                if df.empty:
                    continue
                idx = pd.DatetimeIndex(pd.to_datetime(df.iloc[:, 0].astype(str).str[:10], format="%Y-%m-%d"))
                vals = df[list(OHLCV)].apply(pd.to_numeric, errors="coerce").to_numpy(dtype=float)
                f = pd.DataFrame(vals, index=idx.rename("Date"), columns=list(OHLCV)).sort_index(kind="stable")
                out[norm_code(p.stem)] = f[~f.index.duplicated(keep="last")]
    except Exception as e:
        raise PipelineError("price_store_corrupt", f"legacy zip: {type(e).__name__}: {e}") from e
    return out


def _bars(df: pd.DataFrame, start: int, tol: float) -> Bars:
    days = index_to_days(df.index)
    v = df[list(OHLCV)].to_numpy(dtype=float)
    order = np.argsort(days, kind="stable")
    days, v = days[order], v[order]
    uniq = np.r_[days[1:] != days[:-1], True] if len(days) else np.zeros(0, bool)
    m = uniq & (days >= start)
    days, v = days[m], v[m]
    ok = is_session_day(days)
    d2, v2, _ = split_valid(days[ok], v[ok], tol)
    return d2, v2


class LegacySet:
    """旧世代の集まり。新しい世代から順に使う（渡す順序に依存しない）。"""

    def __init__(self, gens: Iterable[Mapping[str, pd.DataFrame]], start: int, cfg: dict, *, limit: int):
        self.start, self.cfg, self.limit = start, cfg, limit
        keyed = []
        for i, g in enumerate(gens or ()):
            g = {norm_code(k): v for k, v in g.items() if v is not None and len(v)}
            if g:
                end = max(int(index_to_days(v.index[-1:])[0]) for v in g.values())
                keyed.append((-end, i, g))
        self.gens = [g for *_, g in sorted(keyed, key=lambda x: x[:2])]

    def get(self, code: str) -> list[Bars]:
        tol = self.cfg["gate"]["ohlc_tolerance"]
        out = [_bars(g[code], self.start, tol) for g in self.gens if code in g]
        out = [(d[d <= self.limit], v[d <= self.limit]) for d, v in out]
        out = [b for b in out if len(b[0])]
        return sorted(out, key=lambda b: -int(b[0][-1]))


def _ratio(a: np.ndarray, b: np.ndarray, tol: float, *, optional: bool = False) -> float | None:
    """a/b が一定ならその中央値。"""
    m = (a > 0) & (b > 0)
    if not m.any():
        return 1.0 if optional else None
    r = a[m] / b[m]
    if r.max() / r.min() - 1 > tol:
        return None
    return float(np.median(r))


def _scaled(v: np.ndarray, k: float, kv: float) -> np.ndarray:
    out = v.copy()
    out[:, :4] *= k
    out[:, 4] *= kv
    return out


def splice(gens: list[Bars], cfg: dict) -> tuple[Bars, list[str]]:
    """最新世代を基に、重なりの比が一定な古い世代を前へ継ぎ足す。"""
    lc = cfg["legacy"]
    n, tol = int(lc["splice_overlap"]), lc["spread_tolerance"]
    days, vals = gens[0]
    notes: list[str] = []
    for gd, gv in gens[1:]:
        cut = int(np.searchsorted(gd, days[0]))
        if cut == 0:
            continue
        common, i, j = np.intersect1d(days, gd, assume_unique=True, return_indices=True)
        tag = iso(gd[0])
        if len(common) < n:
            notes.append(f"splice_skipped:{tag}:overlap={len(common)}")
            continue
        i, j = i[:n], j[:n]
        k = _ratio(vals[i, 3], gv[j, 3], tol)
        kv = _ratio(vals[i, 4], gv[j, 4], tol, optional=True)
        if k is None or kv is None:
            notes.append(f"splice_skipped:{tag}:unstable_ratio")
            continue
        days = np.concatenate([gd[:cut], days])
        vals = np.concatenate([_scaled(gv[:cut], k, kv), vals])
        notes.append(f"spliced:{tag}:bars={cut}")
    return (days, vals), notes


def legacy_series(code: str, gens: list[Bars], cfg: dict) -> tuple[SeriesData, list[str]]:
    (days, vals), notes = splice(gens, cfg)
    return make_series(code, days, vals, legacy=True), notes


def missing_days(s: SeriesData, gens: list[Bars]) -> np.ndarray:
    """旧キャッシュにあって提供元にない日（除去した上場前区間は除く）。"""
    d = gens[0][0]
    d = d[d >= max(s.trim_before, 0)]
    return np.setdiff1d(d, s.days, assume_unique=True)


def _absurd_bars(s: SeriesData, gens: list[Bars], cfg: dict, ov: Overrides) -> list[int]:
    """提供元で桁違いになった孤立した足のうち、旧キャッシュに同じ日の足があるもの。"""
    v = ov.view(s)
    hits = [h for h in gate.scan(v.days, v.values, v.actions, cfg, listed=gate.is_listing(s.listing))
            if h.kind == gate.ABSURD and not ov.accepted(s.code, h.day, h.ratio)]
    have = set(gens[0][0].tolist()) if hits else set()
    out: list[int] = []
    skip = -1
    big = cfg["gate"]["absurd_ratio"]
    for h in hits:
        if h.i == skip or h.day not in have:
            continue
        if h.i + 1 < len(v.days):
            back = v.values[h.i + 1, 3] / v.values[h.i - 1, 3]
            if not 1 / big < back < big:
                continue  # 水準が戻らない段差は個別足の誤りとみなさない
            skip = h.i + 1
        out.append(h.day)
    return out


def fill_missing(s: SeriesData, gens: list[Bars], cfg: dict, ov: Overrides) -> tuple[SeriesData, list[str]]:
    """提供元から消えた、または桁違いになった個別の足を、前後の比が一定な場合だけ旧キャッシュから補う。"""
    bad = _absurd_bars(s, gens, cfg, ov)
    if bad and len(bad) <= cfg["legacy"]["max_fill_bars"]:
        keep = ~np.isin(s.days, bad)
        cut = make_series(s.code, s.days[keep], s.values[keep], ledger=s.ledger, listing=s.listing,
                          trim_before=s.trim_before)
        out, notes = _fill(cut, gens, cfg, ov)
        if set(bad) <= out.filled:
            return out, [*(f"replaced_absurd:{iso(d)}" for d in bad), *notes]
        out, rest = _fill(s, gens, cfg, ov)
        return out, [*notes, *rest]
    return _fill(s, gens, cfg, ov)


def _fill(s: SeriesData, gens: list[Bars], cfg: dict, ov: Overrides) -> tuple[SeriesData, list[str]]:
    lc = cfg["legacy"]
    w, tol = int(lc["fill_window"]), lc["spread_tolerance"]
    miss = missing_days(s, gens)
    if not len(miss):
        return s, []
    gd, gv = gens[0]
    view = ov.view(s)
    ex = expand(view.days, view.values[:, 3], view.actions, cfg["gate"]["invalid_dividend_yield"])
    scale, ss = factors(view.values[:, 3], ex, POLICY_SPLIT_AND_DIVIDEND)
    adj = apply_factors(view.values, scale, ss)
    common, ci, cj = np.intersect1d(view.days, gd, assume_unique=True, return_indices=True)
    add_d, add_v, notes = [], [], []
    for d in miss.tolist():
        pos = int(np.searchsorted(common, d))
        left, right = slice(max(0, pos - w), pos), slice(pos, pos + w)
        sides = [x for x in (left, right) if len(common[x])]
        need = min(w, 3)
        if not sides or any(len(common[x]) < need for x in sides):
            notes.append(f"fill_skipped:{iso(d)}:no_neighbors")
            continue
        sel = slice(max(0, pos - w), pos + w)
        k = _ratio(adj[ci[sel], 3], gv[cj[sel], 3], tol)
        kv = _ratio(adj[ci[sel], 4], gv[cj[sel], 4], tol, optional=True)
        if k is None or kv is None:
            notes.append(f"fill_skipped:{iso(d)}:unstable_ratio")
            continue
        at = int(np.searchsorted(view.days, d))
        # 補う日の尺度。直後の足との間にイベントがなければ直後の足と同じ
        if at < len(view.days):
            if any(d < a <= view.days[at] for a, _ in view.actions):
                notes.append(f"fill_skipped:{iso(d)}:action_nearby")
                continue
            sc, sp = scale[at], ss[at]
        else:
            if any(view.days[-1] < a <= d for a, _ in view.actions):
                notes.append(f"fill_skipped:{iso(d)}:action_nearby")
                continue
            sc = sp = 1.0
        row = _scaled(gv[[int(np.searchsorted(gd, d))]], k, kv)
        row[:, :4] = snap(row[:, :4] * sc)
        row[:, 4] = snap_volume(row[:, 4] / sp)
        add_d.append(d)
        add_v.append(row[0])
    if not add_d:
        return s, notes
    days = np.concatenate([s.days, np.array(add_d, np.int32)])
    vals = np.concatenate([s.values, np.array(add_v)])
    o = np.argsort(days, kind="stable")
    out = make_series(s.code, days[o], vals[o], ledger=s.ledger, listing=s.listing,
                      trim_before=s.trim_before, filled=frozenset(add_d))
    v2 = ov.view(out)
    bad = [h for h in gate.scan(v2.days, v2.values, v2.actions, cfg, listed=gate.is_listing(s.listing),
                                since=min(add_d))
           if h.quarantine and h.day <= shift_day(max(add_d), 3)]
    if bad:
        return s, [*notes, f"fill_skipped:{iso(bad[0].day)}:gate"]
    return out, [*notes, *(f"filled:{iso(d)}" for d in add_d)]
