"""根拠付きの補正表。提供元の値は残し、読み出しと検査の時に重ねる。"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from stockradar.core.codec import canonical_json
from stockradar.core.outcome import PipelineError
from stockradar.core.settings import load_config
from stockradar.prices.config import norm_code, to_date, to_day
from stockradar.prices.model import DIVIDEND, SPINOFF, SPLIT, SeriesData, close_enough

# 種別 -> 必須項目
SCHEMA: dict[str, tuple[str, ...]] = {
    "accept": ("date",),
    "hold": (),
    "accept_missing": ("date",),
    "scale_bars": ("price_factor",),
    "drop_bars": (),
    "set_dividend": ("date", "value"),
    "set_split": ("date", "value"),
    "set_spinoff": ("date", "value"),
    "move_split": ("date", "to"),
    # 食い違い 1 件への判断と、初回構築での判断
    "keep_stored": ("mismatch", "evidence"),
    "accept_refresh": ("mismatch", "evidence"),
    "accept_short_history": ("max_missing", "evidence"),
    "defer_build": ("evidence",),
}
# 読み出す値を変えない判断。指紋には含めない
DECISIONS = ("keep_stored", "accept_refresh", "accept_short_history", "defer_build")
CORRECTIONS = ("scale_bars", "drop_bars", "set_dividend", "set_split", "set_spinoff", "move_split")
_DATE_KEYS = ("date", "start", "end", "to", "expect_date", "reviewed")
_NUM_KEYS = ("price_factor", "volume_factor", "value", "expect_value", "expect_close", "expect_ratio", "tolerance")
_ALLOWED = {"code", "type", "note", "evidence", "scale_dividends", "verified", "mismatch", "max_missing",
            *_DATE_KEYS, *_NUM_KEYS}
_META_ONLY = ("note", "evidence", "reviewed", "verified")
_SET = {"set_dividend": DIVIDEND, "set_split": SPLIT, "set_spinoff": SPINOFF}


def _bad(i: int, msg: str) -> PipelineError:
    return PipelineError("preflight_failed", f"price_overrides[{i}]: {msg}")


def normalize(entries: list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    out = []
    for i, e in enumerate(entries or []):
        if not isinstance(e, dict):
            raise _bad(i, "must be a mapping")
        t = e.get("type")
        if t not in SCHEMA:
            raise _bad(i, f"unknown type {t!r}")
        unknown = set(e) - _ALLOWED
        if unknown:
            raise _bad(i, f"unknown keys {sorted(unknown)}")
        for k in ("code", "note", *SCHEMA[t]):
            if e.get(k) in (None, ""):
                raise _bad(i, f"{k} is required")
        if t in ("scale_bars", "drop_bars") and "start" not in e and "end" not in e:
            raise _bad(i, "start or end is required")
        if ("expect_close" in e) != ("expect_date" in e):
            raise _bad(i, "expect_close and expect_date go together")
        n: dict[str, Any] = {}
        try:
            for k, v in e.items():
                if k in _DATE_KEYS:
                    n[k] = to_date(v).isoformat()
                elif k in _NUM_KEYS:
                    n[k] = float(v)
                    if not math.isfinite(n[k]) or n[k] < 0:
                        raise ValueError(f"{k}={v}")
                elif k == "max_missing":
                    if isinstance(v, bool) or int(v) != v or int(v) < 1:
                        raise ValueError(f"{k}={v}")
                    n[k] = int(v)
                elif k == "code":
                    n[k] = norm_code(v)
                elif k in ("scale_dividends", "verified"):
                    n[k] = bool(v)
                else:
                    n[k] = str(v).strip()
        except (TypeError, ValueError) as ex:
            raise _bad(i, str(ex)) from ex
        for k in ("mismatch", "max_missing"):
            if k in n and k not in SCHEMA[t]:
                raise _bad(i, f"{k} does not apply to {t}")
        if t in DECISIONS and any(not n[k] for k in ("note", "evidence", *SCHEMA[t])):
            raise _bad(i, "note and evidence are required")
        for k in ("price_factor", "volume_factor"):
            if k in n and n[k] <= 0:
                raise _bad(i, f"{k} must be positive")
        out.append(n)
    seen: set[tuple[str, str]] = set()
    for i, e in enumerate(out):
        if e["type"] in DECISIONS:
            key = (e["code"], e.get("mismatch", "build"))
            if key in seen:
                raise _bad(i, f"conflicting decisions for {key[0]} {key[1]}")
            seen.add(key)
    # 補正の適用順は記載順に意味があるので並べ替えない
    return tuple(out)


def load_overrides(src: Any = None) -> "Overrides":
    if isinstance(src, Overrides):
        return src
    if src is None:
        try:
            src = load_config("price_overrides.yaml")
        except (OSError, ValueError) as e:
            raise PipelineError("preflight_failed", f"price_overrides.yaml: {e}") from e
    if isinstance(src, dict):
        src = src.get("overrides") or []
    return Overrides(normalize(list(src)))


def _in_range(e: dict, days: np.ndarray) -> np.ndarray:
    lo = to_day(e["start"]) if "start" in e else -(2**31)
    hi = to_day(e["end"]) if "end" in e else 2**31
    return (days >= lo) & (days <= hi)


def _range_has(e: dict, d: int) -> bool:
    return ("start" not in e or d >= to_day(e["start"])) and ("end" not in e or d <= to_day(e["end"]))


def anchor(e: dict) -> int:
    """この補正が効き始める日。"""
    for k in ("start", "date"):
        if k in e:
            return to_day(e[k])
    return 0


@dataclass(frozen=True, eq=False)
class View:
    """補正を重ねた系列。"""
    days: np.ndarray
    values: np.ndarray
    actions: dict[tuple[int, str], float]
    applied: tuple[int, ...] = ()
    skipped: tuple[int, ...] = ()


class Overrides:
    def __init__(self, entries: tuple[dict[str, Any], ...] = ()):
        self.entries = tuple(entries)
        self._by: dict[str, list[dict[str, Any]]] = {}
        for e in self.entries:
            self._by.setdefault(e["code"], []).append(e)

    def for_code(self, code: str) -> list[dict[str, Any]]:
        return self._by.get(norm_code(code), [])

    def dump(self) -> list[tuple[str, str]]:
        return [(e["code"], canonical_json(e).decode()) for e in self.entries]

    @classmethod
    def restore(cls, rows: list[str]) -> "Overrides":
        return cls(normalize([json.loads(r) for r in rows]))

    def logical(self, code: str, asof: int) -> bytes:
        rel = [{k: v for k, v in e.items() if k not in _META_ONLY}
               for e in self.for_code(code) if e["type"] not in DECISIONS and anchor(e) <= asof]
        return canonical_json(rel) if rel else b""

    def accepted(self, code: str, day: int, ratio: float | None = None) -> dict | None:
        for e in self.for_code(code):
            if e["type"] == "accept" and to_day(e["date"]) == day:
                exp = e.get("expect_ratio")
                if exp and ratio is not None and not close_enough(exp, ratio, e.get("tolerance", 0.05)):
                    continue
                return e
        return None

    def decision(self, code: str, mismatch: str) -> dict | None:
        """食い違い 1 件への運用者の判断。"""
        for e in self.for_code(code):
            if e["type"] in ("keep_stored", "accept_refresh") and e["mismatch"] == mismatch:
                return e
        return None

    def build_decision(self, code: str) -> dict | None:
        for e in self.for_code(code):
            if e["type"] in ("accept_short_history", "defer_build"):
                return e
        return None

    def held(self, code: str) -> list[dict]:
        return [e for e in self.for_code(code) if e["type"] == "hold"]

    def missing_ok(self, code: str) -> set[int]:
        return {to_day(e["date"]) for e in self.for_code(code) if e["type"] == "accept_missing"}

    def corrected_days(self, code: str) -> set[int]:
        out: set[int] = set()
        for e in self.for_code(code):
            if e["type"] in CORRECTIONS:
                out |= {to_day(e[k]) for k in ("date", "to") if k in e}
        return out

    def view(self, s: SeriesData) -> View:
        corr = [e for e in self.for_code(s.code) if e["type"] in CORRECTIONS]
        if not corr:
            return View(s.days, s.values, s.actions)
        days, vals, acts = s.days, s.values.copy(), dict(s.actions)
        applied, skipped = [], []
        for i, e in enumerate(corr):
            res = _apply(e, days, vals, acts, s.legacy)
            if res is None:
                skipped.append(i)
            else:
                days, vals = res
                applied.append(i)
        return View(days, vals, dict(sorted(acts.items())), tuple(applied), tuple(skipped))


def _guard_ok(e: dict, days: np.ndarray, vals: np.ndarray) -> bool:
    """提供元が後から直した場合に二重補正しないための前提確認。"""
    if "expect_close" not in e:
        return True
    d = to_day(e["expect_date"])
    i = int(np.searchsorted(days, d))
    if i >= len(days) or days[i] != d:
        return False
    return close_enough(float(vals[i, 3]), e["expect_close"], e.get("tolerance", 0.02))


def _apply(e: dict, days: np.ndarray, vals: np.ndarray, acts: dict, legacy: bool):
    t = e["type"]
    if t in ("scale_bars", "drop_bars"):
        m = _in_range(e, days)
        if not m.any() or not _guard_ok(e, days, vals):
            return None
        if t == "drop_bars":
            return days[~m], vals[~m]
        pf = e["price_factor"]
        vf = e.get("volume_factor", 1.0 / pf)
        vals[m, :4] *= pf
        vals[m, 4] *= vf
        if e.get("scale_dividends"):
            for k in acts:
                if k[1] == DIVIDEND and _range_has(e, k[0]):
                    acts[k] *= pf
        return days, vals
    if legacy:
        return None
    d = to_day(e["date"])
    kind = _SET.get(t, SPLIT)
    cur = acts.get((d, kind), 0.0)
    if "expect_value" in e and not close_enough(cur, e["expect_value"], e.get("tolerance", 0.01)):
        return None
    if t == "move_split":
        if cur <= 0:
            return None
        to = to_day(e["to"])
        del acts[(d, SPLIT)]
        acts[(to, SPLIT)] = cur
        # 間の配当を移動後の尺度にそろえる
        for k in list(acts):
            if k[1] == DIVIDEND:
                if to <= k[0] < d:
                    acts[k] /= cur
                elif d <= k[0] < to:
                    acts[k] *= cur
        return days, vals
    if e["value"] > 0 and not (kind != DIVIDEND and e["value"] == 1.0):
        acts[(d, kind)] = e["value"]
    else:
        acts.pop((d, kind), None)
    return days, vals
