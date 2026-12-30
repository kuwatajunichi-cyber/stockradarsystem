"""保守処理の確認タスクと、タスクを独立に実行して集約する実行器。

python -m stockradar.ops.checks [--day YYYY-MM-DD] [--apply] [--force] [--only NAME ...]
"""
from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from stockradar.core import calendar as cal, interrupt
from stockradar.core.outcome import FAILED, Outcome, PipelineError, judge, severity
from stockradar.core.settings import load_config
from stockradar.ops import dist, healthchecks, slots
from stockradar.ops.common import (as_date, emit, env_get, env_of, log, now_utc, open_default_store,
                                   outcome_from_error, safe_error, setup_cli, utc)
from stockradar.ops.github import GitHub, github_from_env
from stockradar.ops.http import Http, HttpError, RequestsHttp, with_retry
from stockradar.ops.schedule import Schedule, calendar_end, generated_horizon, load_schedule
from stockradar.store.api import ConflictError

CADENCES = ("daily", "weekly", "monthly")
_CONCLUSION = {"cancelled": "cancelled", "timed_out": "timeout"}


def _cfg(schedule: Schedule | None) -> Mapping[str, Any]:
    return (schedule or load_schedule()).maintenance


def task_error(exc: BaseException) -> Outcome:
    """例外を failed の結果にする。"""
    if isinstance(exc, PipelineError) and severity(exc.code) == FAILED:
        return outcome_from_error(exc)
    codes = ["maintenance_task_failed"] + ([exc.code] if isinstance(exc, PipelineError) else [])
    return Outcome.of(codes, error=safe_error(exc))


# ---------------------------------------------------------------- 滞留 run

def stale_candidates(rows: Iterable[Mapping[str, Any]], now: datetime, minutes: int) -> list[Mapping[str, Any]]:
    cutoff = utc(now) - timedelta(minutes=minutes)
    return [r for r in rows if r.get("status", "running") == "running" and utc(r["started_at"]) <= cutoff]


def reap_stale_runs(store: Any, github: GitHub, now: datetime | None = None, *, dry_run: bool = False,
                    schedule: Schedule | None = None) -> Outcome:
    """GitHub 上で終了しているのに running のままの run を閉じ、その run が握る枠も解放する。"""
    sched, t = schedule or load_schedule(), now_utc(now)
    minutes = int(sched.maintenance["stale_run_minutes"])
    closed: list[str] = []
    released: list[str] = []
    active: list[str] = []
    errors: dict[str, str] = {}
    verdicts: dict[int, str | None] = {}

    def verdict(run_id: Any) -> str | None:
        """閉じてよければ理由コード、実行中なら None。"""
        rid = int(run_id or 0)
        if rid not in verdicts:
            run = github.get_run(rid) if rid > 0 else None
            if run is None:
                verdicts[rid] = "stale_run"
            elif run.active:
                verdicts[rid] = None
            else:
                verdicts[rid] = _CONCLUSION.get(run.conclusion or "", "stale_run")
        return verdicts[rid]

    for r in stale_candidates(store.running_runs(), t, minutes):
        label = f"{r.get('workflow')}#{r.get('github_run_id')}"
        try:
            code = verdict(r.get("github_run_id"))
            if code is None:
                active.append(label)
                continue
            if not dry_run:
                store.finish_run(str(r["id"]), Outcome.of([code], reaped=True))
            closed.append(label)
            log.warning("stale run %s: %s (%s)", "found" if dry_run else "closed", label, code)
        except ConflictError:
            log.info("run %s finished concurrently", label)
        except Exception as exc:
            errors[label] = safe_error(exc)

    try:
        held = slots.list_slots(store, statuses=["claimed"])
    except Exception as exc:
        held = []
        errors["scheduled_slots"] = safe_error(exc)
    for s in held:
        if s.github_run_id is None or s.claimed_at is None or s.claimed_at > t - timedelta(minutes=minutes):
            continue
        try:
            code = verdict(s.github_run_id)
            if code is None:
                continue
            if not dry_run:
                slots.finish_slot(store, s.slot_id, Outcome.of([code]), github_run_id=s.github_run_id, now=t)
            released.append(s.slot_id)
        except ConflictError:
            log.info("slot %s finished concurrently", s.slot_id)
        except Exception as exc:
            errors[s.slot_id] = safe_error(exc)

    codes = (["stale_runs_closed"] if (closed or released) and not dry_run else [])
    if errors:
        codes.append("maintenance_task_failed")
    return Outcome.of(codes, closed=closed, released_slots=released, still_running=active, errors=errors,
                      dry_run=dry_run)


# ---------------------------------------------------------------- 設定の確認

def check_calendar(today: date, *, horizon: date | None = None, schedule: Schedule | None = None) -> Outcome:
    """カレンダー（Worker に埋め込んだ分を含む）の残り日数。"""
    warn = int(_cfg(schedule)["calendar_warn_days"])
    end = horizon or min(calendar_end(), generated_horizon())
    left = (end - today).days
    return Outcome.of(["calendar_expiring"] if left < warn else [], calendar_end=end.isoformat(),
                      remaining_days=left, warn_days=warn)


def check_feature_flags(today: date, *, flags: Mapping[str, Any] | None = None) -> Outcome:
    """remove_after を過ぎた、または期限のない機能フラグ。"""
    flags = load_config("feature_flags.yaml")["flags"] if flags is None else flags
    expired, invalid = [], []
    for name, body in sorted(flags.items()):
        try:
            if today > as_date((body or {}).get("remove_after") or ""):
                expired.append(name)
        except (ValueError, AttributeError):
            invalid.append(name)
    return Outcome.of(["config_drift"] if expired or invalid else [], expired_flags=expired, invalid_flags=invalid)


def check_signup_disabled(*, env: Mapping[str, str] | None = None, http: Http | None = None,
                          sleep: Callable[[float], None] = time.sleep) -> Outcome:
    """Supabase Auth の新規登録が無効か。"""
    e = env_of(env)
    url = env_get(e, "SUPABASE_URL").rstrip("/")
    key = env_get(e, "SUPABASE_PUBLISHABLE_KEY") or env_get(e, "SUPABASE_SECRET_KEY")
    if not url.startswith("https://") or not key:
        raise PipelineError("preflight_failed", "SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY are required")
    r = with_retry(http or RequestsHttp(), "GET", f"{url}/auth/v1/settings", what="auth settings", sleep=sleep,
                   headers={"apikey": key})
    if not r.ok:
        raise HttpError("auth settings", r.status)
    body = r.json_or_none()
    if not isinstance(body, dict) or not isinstance(body.get("disable_signup"), bool):
        return Outcome.of(["maintenance_task_failed"], error="disable_signup missing from auth settings")
    return Outcome.of([] if body["disable_signup"] else ["signup_enabled"], disable_signup=body["disable_signup"])


def check_stale_issues(github: GitHub, now: datetime | None = None, *,
                       schedule: Schedule | None = None) -> Outcome:
    days = int(_cfg(schedule)["stale_issue_days"])
    cutoff = now_utc(now) - timedelta(days=days)
    issues = [i for i in github.open_issues() if "pull_request" not in i]
    stale = sorted(int(i["number"]) for i in issues if utc(i["updated_at"]) < cutoff)
    return Outcome.of(["issues_stale"] if stale else [], stale_issues=stale, open_issues=len(issues), days=days)


def check_readonly_workflows(github: GitHub, hooks: Mapping[str, Callable[[], Outcome]] | None = None, *,
                             schedule: Schedule | None = None) -> Outcome:
    """手動 workflow が有効かを確かめ、渡された読取専用の事前検査を実行する。"""
    hooks = dict(hooks or {})
    names = list(dict.fromkeys([*_cfg(schedule).get("readonly_checks", []), *hooks]))
    results: dict[str, Outcome | None] = {}
    for wf in names:
        try:
            state = github.workflow_state(wf)
            if state != "active":
                results[wf] = Outcome.of(["config_drift"], workflow_state=state or "missing")
            elif wf in hooks:
                results[wf] = _run_one(wf, hooks[wf])
            else:
                results[wf] = Outcome.of(workflow_state=state, preflight="not_provided")
        except Exception as exc:
            results[wf] = task_error(exc)
    return judge({n: True for n in names}, results)


# ---------------------------------------------------------------- 実行器

@dataclass(frozen=True)
class Task:
    name: str
    run: Callable[[], Outcome]
    cadence: str = "daily"  # daily | weekly | monthly

    def __post_init__(self) -> None:
        if self.cadence not in CADENCES:
            raise PipelineError("invalid_request", f"unknown cadence: {self.cadence}")


def is_due(cadence: str, day: date, schedule: Schedule | None = None) -> bool:
    """day は保守枠の対象日。"""
    m = _cfg(schedule)
    if cadence == "weekly":
        return day.weekday() == int(m["weekly_check_weekday"])
    if cadence == "monthly":
        return day.day == int(m["monthly_check_day"])
    return cadence == "daily"


def _run_one(name: str, fn: Callable[[], Outcome]) -> Outcome:
    interrupt.checkpoint()
    try:
        out = fn()
    except Exception as exc:
        out = task_error(exc)
    interrupt.checkpoint()
    if not isinstance(out, Outcome):
        out = Outcome.of(["unexpected_skip"], error=f"{name} returned {type(out).__name__}")
    (log.info if out.status == "success" else log.warning)("task %s: %s %s", name, out.status,
                                                           ",".join(out.reasons))
    return out


def run_tasks(tasks: Iterable[Task], day: date, *, force: bool = False,
              schedule: Schedule | None = None) -> Outcome:
    """各タスクを独立に実行し、core.outcome.judge の形で集約する。force で周期を無視する。"""
    tasks = list(tasks)
    names = [t.name for t in tasks]
    if len(set(names)) != len(names):
        raise PipelineError("invalid_request", "duplicate task names")
    results: dict[str, Outcome | None] = {}
    for t in tasks:
        results[t.name] = (_run_one(t.name, t.run) if force or is_due(t.cadence, day, schedule)
                           else Outcome.of(["check_skipped"], cadence=t.cadence))
    out = judge({n: True for n in names}, results)
    codes = [c for c in out.reasons if c != "check_skipped"]  # 周期外のタスクは全体の結果に影響させない
    return Outcome.of(codes, **out.detail,
                      failed_tasks=[n for n, r in results.items() if r is not None and r.failed])


def default_tasks(store: Any, now: datetime, *, dry_run: bool, github: GitHub | None = None,
                  env: Mapping[str, str] | None = None, http: Http | None = None,
                  readonly_hooks: Mapping[str, Callable[[], Outcome]] | None = None,
                  mirrors: Mapping[str, Any] | None = None, schedule: Schedule | None = None) -> list[Task]:
    """ops が持つ保守タスク。dry_run では DB とミラーに書かない。"""
    sched, t, e = schedule or load_schedule(), utc(now), env_of(env)
    today = cal.today_jst(t)
    opened: list[GitHub] = [github] if github is not None else []

    def gh() -> GitHub:
        if not opened:
            opened.append(github_from_env(e, http))
        return opened[0]

    def write(fn: Callable[[], Outcome]) -> Callable[[], Outcome]:
        return (lambda: Outcome.of(["check_skipped"], skipped="dry_run")) if dry_run else fn

    return [
        Task("stale_runs", lambda: reap_stale_runs(store, gh(), t, dry_run=dry_run, schedule=sched)),
        Task("missed_slots", write(lambda: slots.mark_missed(store, t, schedule=sched))),
        Task("mirror_resend", write(lambda: dist.resend_failed(store, mirrors=mirrors, today=today, env=e))),
        Task("mirror_cleanup", lambda: dist.cleanup_mirrors(today, dry_run, mirrors=mirrors, env=e)),
        Task("calendar", lambda: check_calendar(today, schedule=sched)),
        Task("feature_flags", lambda: check_feature_flags(today)),
        Task("healthchecks_drift", lambda: healthchecks.check_drift(env=e, http=http, schedule=sched)),
        Task("signup", lambda: check_signup_disabled(env=e, http=http), "weekly"),
        Task("stale_issues", lambda: check_stale_issues(gh(), t, schedule=sched), "monthly"),
        Task("readonly_workflows", lambda: check_readonly_workflows(gh(), readonly_hooks, schedule=sched),
             "monthly"),
    ]


def run_maintenance(store: Any, now: datetime | None = None, *, day: date, dry_run: bool,
                    extra: Iterable[Task] = (), force: bool = False, **kw: Any) -> Outcome:
    """ops のタスクに、呼出し側のタスク（削除、照合、容量、欠損検知など）を加えて実行する。"""
    tasks = default_tasks(store, now_utc(now), dry_run=dry_run, **kw)
    return run_tasks([*tasks, *extra], day, force=force, schedule=kw.get("schedule"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m stockradar.ops.checks")
    ap.add_argument("--day", help="保守枠の対象日（既定は今日の UTC 日付）")
    ap.add_argument("--apply", action="store_true", help="書込みを行う（既定は dry-run）")
    ap.add_argument("--force", action="store_true", help="週次・月次の確認も実行する")
    ap.add_argument("--only", nargs="+", help="実行するタスク名")
    args = ap.parse_args(argv)
    setup_cli()
    try:
        now = now_utc()
        day = as_date(args.day) if args.day else now.date()
        tasks = default_tasks(open_default_store(), now, dry_run=not args.apply)
        if args.only:
            unknown = set(args.only) - {t.name for t in tasks}
            if unknown:
                raise PipelineError("invalid_request", f"unknown tasks: {sorted(unknown)}")
            tasks = [t for t in tasks if t.name in args.only]
        out = run_tasks(tasks, day, force=args.force or bool(args.only))
    except ValueError as exc:
        out = Outcome.of(["invalid_request"], error=str(exc))
    except Exception as exc:
        out = outcome_from_error(exc)
    return emit(out)


if __name__ == "__main__":
    sys.exit(main())
