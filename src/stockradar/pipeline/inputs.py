"""価格ストアから計算入力を作る唯一の入口。

日次・再生成・訂正・backfill・バンドル生成は load_day を通す。どの経路でも、同じストアと同じ日からは
同じ入力ができる。複数日をまとめて読むのは、事前計算（キャッシュ）と履歴投影だけ。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from stockradar.core.outcome import Outcome, PipelineError
from stockradar.pipeline.context import Deps, cfg, load_cached
from stockradar.store.api import StoredObject


def load_prices(deps: Deps, obj: StoredObject) -> Any:
    return load_cached(deps, obj, deps.prices.PriceStore.from_bytes)


def load_index(deps: Deps, obj: StoredObject) -> Any:
    return load_cached(deps, obj, deps.prices.IndexStore.from_bytes)


@dataclass(frozen=True)
class DayInputs:
    day: date
    series: dict[str, Any]
    benchmarks: dict[str, Any]
    unavailable: dict[str, str]  # 銘柄 -> absent / no_bars / quarantined / unverified


def load_day(pstore: Any, istore: Any, codes: Iterable[str], day: date) -> DayInputs:
    """day 時点の計算入力。"""
    view = pstore.load_view(sorted(set(codes)), day)
    return DayInputs(day, view.series, istore.load_benchmarks(day), dict(sorted(view.unavailable.items())))


def load_for_input(deps: Deps, inp: StoredObject, codes: Iterable[str]) -> DayInputs:
    """確定済みの入力が使ったストアから、その日の計算入力を読み直す。"""
    day = date.fromisoformat(inp.slot)
    pstore = load_prices(deps, deps.store.get_by_id(inp.meta["price_store_id"]))
    istore = load_index(deps, deps.store.get_by_id(inp.meta["index_store_id"]))
    got = load_day(pstore, istore, codes, day)
    if got.unavailable:
        raise PipelineError("input_invalid", f"{len(got.unavailable)} codes of input {day} are unavailable",
                            {"unavailable": dict(list(got.unavailable.items())[:50])})
    return got


def check_loss(inputs: DayInputs, expected: Iterable[str], produced: Iterable[str],
               report: Mapping[str, Any]) -> tuple[dict[str, str], Outcome | None]:
    """原本から欠けた行と理由。上限を超えれば失敗の結果も返す。"""
    dropped = report.get("excluded") or {}
    lost = {c: inputs.unavailable.get(c) or dropped.get(c) or "not_computed"
            for c in sorted(set(expected) - set(produced))}
    if len(lost) > int(cfg()["regenerate"]["max_missing_rows"]):
        return lost, Outcome.of(["price_exclusions_exceeded"], lost=list(lost)[:50], lost_count=len(lost),
                                lost_reasons=dict(list(lost.items())[:50]))
    return lost, None


def segments(days: list[date], cuts: Iterable[date]) -> list[list[date]]:
    """cuts の各日をまたがないように days を区切る。"""
    marks = sorted(set(cuts))
    out: list[list[date]] = []
    prev = -1
    for d in sorted(days):
        k = sum(1 for m in marks if m <= d)
        if k != prev:
            out.append([])
            prev = k
        out[-1].append(d)
    return out


class Batch:
    """複数日で共有するストアと事前計算。事前計算はベンチマークの権利イベントで区切る。"""

    def __init__(self, deps: Deps, catalog: Any, pstore: Any, istore: Any, days: list[date], codes: Iterable[str]):
        self.deps, self.catalog, self.pstore, self.istore = deps, catalog, pstore, istore
        self.codes = sorted(set(codes))
        last = max(days)
        self._events = pstore.action_days(self.codes, min(days), last)
        cuts = [d for ds in istore.action_days(sorted(catalog.benchmarks), min(days), last).values() for d in ds]
        self.segments = segments(list(days), cuts)
        self._seg: list[date] | None = None
        self._cache: Any = None

    def cache(self, day: date) -> Any:
        seg = next((s for s in self.segments if s[0] <= day <= s[-1]), None)
        if seg is None or len(seg) < 2:
            return None
        if seg is not self._seg:
            self._seg, self._cache = seg, None
            benches = self.istore.load_benchmarks(seg[-1])
            if any(b not in benches for b in self.catalog.benchmarks):
                return None  # 失敗の判定は日ごとの計算に任せる
            series = self.pstore.load_range(self.codes, seg[-1]).series
            variants = []
            for c, ds in self._events.items():
                for e in ds:
                    if seg[0] < e <= seg[-1]:
                        before = self.pstore.load_range([c], e - timedelta(days=1)).series.get(c)
                        if before is not None:
                            variants.append((c, before))
            self._cache = self.deps.engine.precompute_history(series, benches, self.catalog, seg[0],
                                                              variants=variants)
        return self._cache

    def load(self, codes: Iterable[str], day: date) -> DayInputs:
        return load_day(self.pstore, self.istore, codes, day)


def load_projection(pstore: Any, istore: Any, codes: Iterable[str], last: date
                    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[str]]:
    """履歴投影の入力 (系列, ベンチマーク, 利用できない期間, ストアにない銘柄)。"""
    want = sorted(set(codes))
    view = pstore.load_range(want, last)
    bench = istore.load_benchmark_range(last)
    benches = dict(bench.series)
    for name, stops in bench.blocked.items():
        if name in benches:
            cut = min(d for d, _ in stops) - timedelta(days=1)
            benches[name] = benches[name].at(cut)
    missing = sorted(c for c in want if c not in view.series and c not in view.blocked)
    return view.series, benches, view.blocked, missing
