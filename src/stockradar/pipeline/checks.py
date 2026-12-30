"""保守処理のうち、日次の成果物を見る検査と履歴投影。"""
from __future__ import annotations

import time
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from stockradar.core import calendar
from stockradar.core.codec import read_csv
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.pipeline import daily, inputs
from stockradar.pipeline.context import BUNDLE, SNAPSHOT, Deps, cfg, flag_date, pack_json, window_start
from stockradar.pipeline.regenerate import incomplete, published_index
from stockradar.selection.bundle import CORE_FILE


def find_gaps(deps: Deps, through: date) -> dict[str, list[str]]:
    """営業日ごとに欠けている成果物。訂正が途中で止まった過去日も含む。"""
    start = max(flag_date("recover_enabled_from"), window_start(deps.today))
    ms = deps.store.active_set()
    gens = {p: {g.trade_date: g for g in deps.store.generations(ms.id, p)} for p in (SNAPSHOT, BUNDLE)}
    inputs = {o.slot: o for o in deps.store.list("daily_input")}
    gaps: dict[str, list[str]] = {}
    expected = {d.isoformat() for d in calendar.sessions(start, through)} if start <= through else set()
    for s in sorted(expected):
        if s not in inputs:
            gaps[s] = ["daily_input"]
    pub = published_index(deps)
    for s, inp in inputs.items():
        if s in expected or (daily.is_replacement(inp) and s <= through.isoformat()):
            missing = incomplete(deps, inp, gens, pub)
            if missing:
                gaps[s] = missing
    return dict(sorted(gaps.items()))


def check_gaps(deps: Deps, through: date) -> Outcome:
    gaps = find_gaps(deps, through)
    if not gaps:
        return Outcome.of()
    return Outcome.of(["missing_days"], count=len(gaps), gaps=dict(list(gaps.items())[:30]))


def project(deps: Deps, start: date | None = None, end: date | None = None,
            codes: list[str] | None = None) -> tuple[pd.DataFrame, list[Any], float]:
    """active セットの全 committed 日 × 現在の Core。"""
    ms, catalog = daily.active(deps)
    gens = [g for g in deps.store.generations(ms.id, SNAPSHOT)
            if (start is None or g.trade_date >= start) and (end is None or g.trade_date <= end)]
    if not gens:
        raise PipelineError("invalid_request", "no committed days in range")
    days = [g.trade_date for g in gens]
    if codes is None:
        months = deps.store.list("monthly")
        if not months:
            raise PipelineError("monthly_missing", "no monthly universe")
        codes = list(read_csv(deps.selection.monthly_files(deps.store, months[-1])[CORE_FILE])["code"])
    pobj, iobj = daily.current_stores(deps)
    t = time.monotonic()
    series, benches, blocked, missing = inputs.load_projection(
        inputs.load_prices(deps, pobj), inputs.load_index(deps, iobj), codes, days[-1])
    proj = deps.engine.build_projection(series, benches, catalog, days, blocked=blocked)
    proj.attrs["unavailable_codes"] = missing
    return proj, gens, time.monotonic() - t


def record_projection_quality(deps: Deps) -> Outcome:
    ms = deps.store.active_set()
    gens = deps.store.generations(ms.id, SNAPSHOT)
    if not gens:
        return Outcome.of(["check_skipped"], reason="no committed days")
    slot = gens[-1].trade_date.isoformat()
    if deps.store.get("history_quality", slot):
        return Outcome.of(["already_complete"], day=slot)
    proj, gens, elapsed = project(deps)
    n = int(cfg()["projection"]["compare_days"])
    snaps = {g.trade_date: deps.engine.read_snapshot(deps.store.read_part(g, "snapshot")) for g in gens[-n:]}
    rec, out = deps.engine.projection_quality(proj, elapsed=elapsed, snapshots=snaps)
    rec = {**rec, "unavailable_codes": proj.attrs.get("unavailable_codes", []), "outcome": out.to_dict()}
    deps.store.put("history_quality", slot, pack_json(rec), meta={"status": out.status})
    return out


def export_projection(deps: Deps, path: Path, start: date | None, end: date | None,
                      codes: list[str] | None) -> Outcome:
    if path.suffix not in (".csv", ".parquet"):
        raise PipelineError("invalid_request", "output must end with .csv or .parquet")
    proj, _, elapsed = project(deps, start, end, codes)
    rec, out = deps.engine.projection_quality(proj, elapsed=elapsed, snapshots=None)
    if out.failed:
        return out
    tmp = path.with_name(path.name + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".csv":
        proj.to_csv(tmp, index=False, encoding="utf-8-sig")
    else:
        proj.to_parquet(tmp, index=False)
    tmp.replace(path)
    return out.merge(Outcome.of(rows=len(proj), file=path.name))
