"""workflow ごとの事前検査。書き込みは行わない。

static() は設定ファイルだけを見る。CI は全 workflow 分を実行する。
check() は加えて保存層を読む。各実行の開始時と、保守処理の月次確認で使う。
"""
from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from datetime import date, time
from functools import partial
from typing import Any

from stockradar.core import calendar
from stockradar.core.outcome import REASONS, Outcome, PipelineError
from stockradar.core.settings import flag, load_config, repo_root
from stockradar.ops import dist
from stockradar.ops.mirror import enabled_targets, load_distribution
from stockradar.ops.schedule import calendar_end, load_schedule
from stockradar.pipeline import daily
from stockradar.pipeline.context import Deps, cfg, error_outcome, flag_date, scrub
from stockradar.store import lifecycle

# workflow -> 使うデータ源
SOURCES: dict[str, tuple[str, ...]] = {
    "daily.yml": ("yfinance",),
    "daily_universe_patch.yml": ("jpx",),
    "monthly.yml": ("jpx", "yfinance"),
    "maintenance.yml": (),
    "fallback_dispatch.yml": (),
    "regenerate.yml": ("jpx", "yfinance"),
    "derived_backfill.yml": (),
}
USES_EVENTS = ("daily.yml", "regenerate.yml")
USES_PRICES = ("daily.yml", "monthly.yml", "regenerate.yml")
USES_UNIVERSE = ("daily.yml", "daily_universe_patch.yml", "monthly.yml", "regenerate.yml")
USES_MIRRORS = ("daily.yml", "monthly.yml", "maintenance.yml", "regenerate.yml")
NEEDS_STORES = ("daily.yml", "regenerate.yml", "derived_backfill.yml")


def validate_config() -> None:
    c = cfg()
    for v in (c["pin_days"], c["regenerate"]["max_days"], c["regenerate"]["bytes_per_day"],
              c["backfill"]["max_days"], c["projection"]["compare_days"]):
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            raise ValueError(f"pipeline.yaml: positive integer expected, got {v!r}")
    a, b = (time.fromisoformat(x) for x in c["regenerate"]["blackout_jst"])
    if a >= b:
        raise ValueError("pipeline.yaml: blackout window is empty")
    first = date.fromisoformat(str(c["migration"]["import_from"]))
    if first < date.fromisoformat(str(load_config("price_store.yaml")["history"]["first_output_date"])):
        raise ValueError("migration.import_from precedes price_store first_output_date")
    flag_date("quality_gate_enforce_from")
    flag_date("recover_enabled_from")
    if flag("gc_mode") not in ("apply", "dry_run"):
        raise ValueError("gc_mode must be apply or dry_run")
    if not isinstance(flag("bundle_columnar_encoding"), bool):
        raise ValueError("bundle_columnar_encoding must be a bool")
    life = lifecycle.load()
    errs = lifecycle.validate(life)
    if errs:
        raise ValueError(f"storage_lifecycle.yaml: {errs[:3]}")
    months = int(load_distribution()["retention"]["months"])
    for k in ("published_csv", "published_xlsx"):
        if int(life["objects"][k]["retention"]["months"]) != months:
            raise ValueError(f"retention of {k} differs from distribution.yaml")
    if load_schedule().manual_recover_months > months:
        raise ValueError("manual recover reaches beyond the retention window")
    from stockradar.pipeline import limits
    limits.validate(c, load_schedule())


def check_settle_schedule(sched: Any, margin: int, today: date) -> None:
    """日次の定時起動が、対象日の日足の確定より前にならないこと。"""
    job = sched.job_for_workflow("daily.yml")
    end = calendar_end()
    first = max(today, job.enabled_from)
    for d in calendar.sessions(first, end) if first <= end else ():
        if job.fires_on(d) and sched.slot(job.id, d).scheduled_at < calendar.settle_time(d, margin):
            raise ValueError(f"daily schedule on {d} starts before prices settle")


def _prices() -> None:
    from stockradar.prices.config import limit_table, load_settings
    from stockradar.prices.overrides import load_overrides

    load_settings()
    load_overrides()
    limit_table()


def _settle(today: date) -> None:
    from stockradar.prices.api import settle_minutes

    check_settle_schedule(load_schedule(), settle_minutes(), today)


def _universe() -> None:
    from stockradar.selection.config import load_universe_config

    load_universe_config()


def _render() -> None:
    c = load_config("render_sheet.yaml")
    if "sheet_protection_password" in c:
        raise ValueError("sheet_protection_password is retired")
    if not (repo_root() / c["template_path"]).is_file():
        raise ValueError("render template is missing")


def _catalogs() -> None:
    from stockradar.engine.api import all_catalogs

    if not all_catalogs():
        raise ValueError("no metric catalogs")
    load_config("engine.yaml")


def _result(errors: dict[str, str], **detail: Any) -> Outcome:
    if not errors:
        return Outcome.of(**detail)
    # 元の理由コード（monthly_expired など）も残す
    causes = [c for v in errors.values() for c in v.split(" ", 1)[0].split(",") if c in REASONS]
    return Outcome.of(["preflight_failed", *causes], error="; ".join(f"{k}: {v}" for k, v in errors.items())[:500],
                      checks=errors, **detail)


def _collect(checks: Mapping[str, Callable[[], Any]]) -> dict[str, str]:
    errors: dict[str, str] = {}
    for name, fn in checks.items():
        try:
            r = fn()
        except PipelineError as exc:
            errors[name] = scrub(f"{exc.code} {exc.detail}", 200)
            continue
        except Exception as exc:
            errors[name] = scrub(f"{type(exc).__name__}: {exc}", 200)
            continue
        if isinstance(r, Outcome) and r.failed:
            errors[name] = scrub(f"{','.join(r.reasons)} {r.detail or ''}".strip(), 200)
    return errors


def static(workflow: str, *, today: date | None = None, env: Mapping[str, str] | None = None) -> Outcome:
    """設定ファイルと環境変数だけの検査。"""
    if workflow not in SOURCES:
        return Outcome.of(["invalid_request"], error=f"unknown workflow: {workflow}")
    from stockradar.events import api as events
    from stockradar.events.registry import check_sources

    today = today or calendar.today_jst()
    checks: dict[str, Callable[[], Any]] = {"config": validate_config, "catalogs": _catalogs}
    if SOURCES[workflow]:
        checks["sources"] = lambda: check_sources(SOURCES[workflow], today=today)
    if workflow in USES_PRICES:
        checks["prices"] = _prices
    if workflow == "daily.yml":
        checks["settle"] = lambda: _settle(today)
    if workflow in USES_UNIVERSE:
        checks["universe"] = _universe
    if workflow in USES_EVENTS:
        checks["events"] = lambda: events.preflight(today=today, env=env)
        checks["render"] = _render
    return _result(_collect(checks), workflow=workflow)


def mirrors(env: Mapping[str, str] | None = None) -> Outcome:
    """有効な配布先の資格情報が揃っているか。通信はしない。"""
    c = load_distribution()
    e = os.environ if env is None else env
    return _result(_collect({t: partial(dist.open_mirror, t, c, e) for t in enabled_targets(c)}))


def check(deps: Deps, workflow: str, *, day: date | None = None, mode: str = "normal",
          env: Mapping[str, str] | None = None, need_stores: bool | None = None,
          extra: Callable[[], Any] | None = None) -> Outcome:
    """実行前の検査。extra は引数の検査など、その実行に固有の確認。"""
    base = static(workflow, today=deps.today, env=env)
    if base.failed:
        return base
    checks: dict[str, Callable[[], Any]] = {}
    if extra is not None:
        checks["request"] = extra
    if workflow != "fallback_dispatch.yml":
        checks["catalog"] = lambda: daily.active(deps)
    if need_stores if need_stores is not None else workflow in NEEDS_STORES:
        checks["stores"] = lambda: daily.current_stores(deps)
    if workflow in USES_MIRRORS and mode != "replay":
        checks["mirrors"] = lambda: mirrors(env)
    if workflow == "daily.yml" and day is not None and calendar.is_session(day):
        def universe() -> Outcome:
            if mode != "replay" and deps.store.get("daily_input", day.isoformat()):
                return Outcome.of()
            return deps.selection.resolve_universe(deps.store, day).outcome
        checks["universe"] = universe
    if workflow == "daily_universe_patch.yml" and day is not None and calendar.is_session(day):
        checks["universe"] = lambda: deps.selection.resolve_universe(deps.store, day).outcome
    return _result(_collect(checks), workflow=workflow)


def readonly_hook(deps: Deps, workflow: str, env: Mapping[str, str] | None = None) -> Callable[[], Outcome]:
    """保守処理の月次確認。"""
    from stockradar.pipeline import regenerate

    def run() -> Outcome:
        try:
            extra = (lambda: regenerate.pending_days(deps)) if workflow == "regenerate.yml" else None
            return check(deps, workflow, env=env, extra=extra)
        except PipelineError as exc:
            return error_outcome(exc, "preflight_failed")
    return run
