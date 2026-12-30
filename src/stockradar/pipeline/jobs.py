"""日次以外の予定ジョブ。"""
from __future__ import annotations

from datetime import date
from typing import Any

from stockradar.core.outcome import Outcome
from stockradar.pipeline.context import Deps, aggregate, in_publish_window, save_run_artifact, stage
from stockradar.pipeline.overlay import OverlayStore


def run_patch(deps: Deps, day: date, mode: str, **kw: Any) -> Outcome:
    if mode == "replay":
        return deps.selection.run_patch(OverlayStore(deps.store), day, force=True, **kw).merge(
            Outcome.of(["replay_only"]))
    return deps.selection.run_patch(deps.store, day, **kw)


def run_monthly(deps: Deps, month: date, mode: str, *, approve: str | None = None,
                replace: str | None = None, **kw: Any) -> Outcome:
    month = month.replace(day=1)
    dry = mode == "replay"
    res = deps.selection.run_monthly(deps.store, month, provider=deps.provider, approve=approve or None,
                                     replace=replace or None, dry_run=dry, now=deps.now(), **kw)
    if dry:
        for name, data in res.files.items():
            save_run_artifact(deps, name, data, ".csv")
        return res.outcome.merge(Outcome.of(["replay_only"]))
    if res.outcome.failed:
        return res.outcome
    results: dict[str, Outcome | None] = {"select": res.outcome}
    if res.obj is None:
        return Outcome.of(["unexpected_skip"], error="monthly result has no committed object")
    if in_publish_window(month, deps.today):
        with stage(results, "mirrors", "mirrors_all_failed"):
            results["mirrors"] = deps.distribute(deps.store, res.obj, res.files, month)
    else:
        results["mirrors"] = Outcome.of(["check_skipped"])
    return aggregate(results, ("select", "mirrors"))
