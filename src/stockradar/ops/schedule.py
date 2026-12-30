"""予定表（config/schedule.yaml）の解釈と生成物。

python -m stockradar.ops.schedule generate|check
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from stockradar.core import calendar as cal
from stockradar.core.outcome import PipelineError
from stockradar.core.settings import flag, load_config, repo_root
from stockradar.ops.common import EXIT_FAILED, EXIT_INVALID, EXIT_OK, as_date, iso, utc

WORKER_JSON = "workers/github-cron-dispatcher/src/schedule.generated.json"
HEALTHCHECKS_JSON = "src/stockradar/ops/healthchecks.generated.json"
DOC_MD = "docs/operations/schedule.md"

INPUT_NAMES = ("slot_id", "run_date", "mode")
MODES = ("normal", "recover", "replay")
_SLOT_RE = re.compile(r"^([a-z][a-z0-9_]*):(\d{4}-\d{2}-\d{2})$")
_TITLE_RE = re.compile(r"\[([a-z][a-z0-9_]*:\d{4}-\d{2}-\d{2})\]")
_CRON_RE = re.compile(r"^(\d{1,2}) (\d{1,2}) (\*|\d{1,2}) \* \*$")


def _invalid(msg: str) -> PipelineError:
    return PipelineError("invalid_request", msg)


# ---------------------------------------------------------------- カレンダー（収録範囲外は平日で代用）

def calendar_end() -> date:
    probe = date(2026, 1, 1)
    return probe + timedelta(days=cal.remaining_days(probe))


def is_session(d: date) -> bool:
    return cal.is_session(d) if d <= calendar_end() else d.weekday() < 5


def is_ex_rights(d: date) -> bool:
    end = calendar_end()
    # 最終月が途中で切れている場合は権利落ち日を決められない。
    if d > end or ((d.year, d.month) == (end.year, end.month) and end.day < 28):
        return False
    return cal.is_ex_rights_day(d)


def add_sessions(d: date, n: int) -> date:
    """core.calendar.shift(d, n) と同じ。収録範囲を超えた分は平日で数える。"""
    cur = d
    while not is_session(cur):
        cur -= timedelta(days=1)
    for _ in range(n):
        cur += timedelta(days=1)
        while not is_session(cur):
            cur += timedelta(days=1)
    return cur


# ---------------------------------------------------------------- 型

@dataclass(frozen=True)
class Dependency:
    job: str
    wait_minutes: int


@dataclass(frozen=True)
class Job:
    id: str
    title: str
    workflow: str
    cron: str
    hour: int
    minute: int
    day_of_month: int | None
    enabled: bool
    enabled_from: date
    trading_days: bool
    ex_rights_retry: bool
    deadline_sessions: int | None
    deadline_hours: int | None
    timeout_minutes: int
    grace_minutes: int
    active_window_minutes: int
    concurrency_group: str
    depends_on: tuple[Dependency, ...]
    monitor_name: str
    monitor_url_env: str | None
    cleanup_mode: str | None

    def fires_on(self, d: date) -> bool:
        return self.day_of_month is None or d.day == self.day_of_month


@dataclass(frozen=True)
class Slot:
    slot_id: str
    job: str
    workflow: str
    target_date: date
    scheduled_at: datetime
    deadline_at: datetime
    lease_seconds: int
    is_session: bool
    ex_rights: bool

    def in_window(self, now: datetime) -> bool:
        return self.scheduled_at <= now < self.deadline_at

    def to_record(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id, "job": self.job, "workflow": self.workflow,
            "target_date": self.target_date.isoformat(), "scheduled_at": iso(self.scheduled_at),
            "deadline_at": iso(self.deadline_at), "lease_seconds": self.lease_seconds,
        }


@dataclass(frozen=True)
class Schedule:
    repository: str
    ref: str
    enabled_from: date
    calendar_from: date
    lookback_days: int
    jobs: dict[str, Job]
    dispatch: dict[str, Any]
    retry: dict[str, Any]
    manual_recover_months: int
    fallback: dict[str, Any]
    monitoring: dict[str, Any]
    maintenance: dict[str, Any]
    workflow_policy: dict[str, Any] = field(default_factory=dict)

    # ---- 参照
    def job(self, job_id: str) -> Job:
        try:
            return self.jobs[job_id]
        except KeyError:
            raise _invalid(f"unknown job: {job_id!r}") from None

    def job_for_workflow(self, workflow: str) -> Job:
        name = normalize_workflow(workflow)
        for job in self.jobs.values():
            if job.workflow == name:
                return job
        raise _invalid(f"workflow is not scheduled: {workflow!r}")

    def enabled_jobs(self) -> list[Job]:
        return [j for j in self.jobs.values() if j.enabled]

    # ---- 枠
    def slot(self, job_id: str, d: date) -> Slot:
        job = self.job(job_id)
        if not job.fires_on(d):
            raise _invalid(f"{job_id} has no slot on {d}")
        start = datetime.combine(d, time(job.hour, job.minute), timezone.utc)
        if job.deadline_sessions is not None:
            end = datetime.combine(add_sessions(d, job.deadline_sessions), time(job.hour, job.minute), timezone.utc)
        else:
            end = start + timedelta(hours=job.deadline_hours or 0)
        lease = (job.timeout_minutes + int(self.dispatch["lease_margin_minutes"])) * 60
        return Slot(f"{job.id}:{d.isoformat()}", job.id, job.workflow, d, start, end, lease,
                    is_session(d), job.ex_rights_retry and is_ex_rights(d))

    def parse_slot(self, slot_id: str) -> Slot:
        m = _SLOT_RE.match(slot_id or "")
        if not m:
            raise _invalid(f"invalid slot_id: {slot_id!r}")
        try:
            d = as_date(m.group(2))
        except ValueError:
            raise _invalid(f"invalid slot_id: {slot_id!r}") from None
        if d < date(2015, 2, 1):
            raise _invalid(f"invalid slot_id: {slot_id!r}")
        return self.slot(m.group(1), d)

    def slots_between(self, start: date, end: date) -> list[Slot]:
        """有効なジョブの枠を開始時刻順に返す（両端を含む。enabled_from より前は除く）。"""
        out: list[tuple[datetime, int, Slot]] = []
        for order, job in enumerate(self.enabled_jobs()):
            d = max(start, job.enabled_from)
            while d <= end:
                if job.fires_on(d):
                    s = self.slot(job.id, d)
                    out.append((s.scheduled_at, order, s))
                d += timedelta(days=1)
        return [s for _, _, s in sorted(out, key=lambda t: (t[0], t[1]))]

    def expected_slots(self, now: datetime) -> list[Slot]:
        """開始時刻を過ぎた、遡り期間内の枠。"""
        now = utc(now)
        today = now.date()
        return [s for s in self.slots_between(today - timedelta(days=self.lookback_days), today)
                if s.scheduled_at <= now]

    def open_slots(self, now: datetime) -> list[Slot]:
        now = utc(now)
        return [s for s in self.expected_slots(now) if s.in_window(now)]

    def latest_slot(self, job_id: str, on_or_before: date) -> Slot:
        job = self.job(job_id)
        d = on_or_before if job.day_of_month is None else on_or_before.replace(day=job.day_of_month)
        if d > on_or_before:
            d = (d.replace(day=1) - timedelta(days=1)).replace(day=job.day_of_month or 1)
        return self.slot(job_id, d)

    def dependency_slot(self, slot: Slot, dep: Dependency) -> Slot | None:
        """slot が待つ先行枠。対象外、または slot の開始時に期限切れなら None。"""
        job = self.job(dep.job)
        s = self.latest_slot(dep.job, slot.target_date)
        if not job.enabled or s.target_date < job.enabled_from or not s.in_window(slot.scheduled_at):
            return None
        return s

    # ---- 判定
    def auto_mode(self, slot: Slot, now: datetime) -> str:
        window = timedelta(hours=int(self.dispatch["normal_window_hours"]))
        return "normal" if utc(now) - slot.scheduled_at < window else "recover"

    def dispatch_inputs(self, slot: Slot, now: datetime) -> dict[str, str]:
        return {"slot_id": slot.slot_id, "run_date": slot.target_date.isoformat(), "mode": self.auto_mode(slot, now)}

    def morning_retry_at(self, slot: Slot) -> datetime:
        hh, mm = _hhmm(self.retry["ex_rights"]["morning_jst"])
        return datetime.combine(slot.target_date + timedelta(days=1), time(hh, mm), cal.JST).astimezone(timezone.utc)

    def is_latest(self, slot: Slot, now: datetime) -> bool:
        """後続の枠（営業日に依存するジョブは営業日の枠だけ）が開始時刻を過ぎていなければ True。"""
        now = utc(now)
        job = self.job(slot.job)
        d = slot.target_date + timedelta(days=1)
        while d <= now.date():
            if job.fires_on(d) and (not job.trading_days or is_session(d)):
                return datetime.combine(d, time(job.hour, job.minute), timezone.utc) > now
            d += timedelta(days=1)
        return True

    def price_attempt(self, slot: Slot, attempt_no: int, now: datetime, mode: str) -> str:
        """prices.update_prices に渡す attempt。"""
        if mode == "replay":
            return "replay"
        if mode == "recover":
            return "recover"
        # 権利落ち日の 3 時間後の再実行は通常扱い、翌朝以降の再実行で特例を許す。
        if slot.ex_rights and attempt_no >= 2 and utc(now) >= self.morning_retry_at(slot):
            return "retry_late"
        return "normal"

    def cleanup_dry_run(self, slot_id: str | None, requested: str | None = None) -> bool:
        """削除処理を dry-run にするか（X16）。

        予定枠からの実行は予定表の cleanup_mode に従う。機能フラグ gc_mode が dry_run なら常に dry-run。
        枠のない手動実行は requested="apply" のときだけ実削除する。
        """
        if requested not in (None, "", "apply", "dry_run"):
            raise _invalid(f"invalid cleanup mode: {requested!r}")
        if flag("gc_mode") != "apply" or requested == "dry_run":
            return True
        if slot_id:
            job = self.job(self.parse_slot(slot_id).job)
            if job.cleanup_mode is None:
                raise _invalid(f"{job.id} has no cleanup_mode")
            return job.cleanup_mode != "apply"
        return requested != "apply"


def normalize_workflow(workflow: str) -> str:
    """'owner/repo/.github/workflows/daily.yml@refs/heads/main' からファイル名を取り出す。"""
    return (workflow or "").split("@", 1)[0].rsplit("/", 1)[-1]


def run_name(slot_id: str) -> str:
    return f"{slot_id.split(':', 1)[0]} [{slot_id}]"


def slot_id_from_title(title: str | None) -> str | None:
    """run-name から枠 ID を取り出す。replay を名乗る実行は枠に数えない。"""
    if not title or "(replay)" in title:
        return None
    m = _TITLE_RE.search(title)
    return m.group(1) if m else None


# ---------------------------------------------------------------- 読込と検証

def _hhmm(text: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{2}):(\d{2})", str(text))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise _invalid(f"invalid time: {text!r}")
    return int(m.group(1)), int(m.group(2))


def _pos(section: Mapping[str, Any], key: str, where: str) -> int:
    v = section.get(key)
    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
        raise _invalid(f"{where}.{key} must be a positive integer")
    return v


def _parse_job(job_id: str, raw: Mapping[str, Any], enabled_from: date, tick: int) -> Job:
    where = f"jobs.{job_id}"
    if not re.fullmatch(r"[a-z][a-z0-9_]*", job_id):
        raise _invalid(f"invalid job id: {job_id!r}")
    m = _CRON_RE.match(str(raw.get("cron", "")))
    if not m:
        raise _invalid(f"{where}.cron must be 'M H * * *' or 'M H D * *'")
    minute, hour = int(m.group(1)), int(m.group(2))
    dom = None if m.group(3) == "*" else int(m.group(3))
    if minute > 59 or hour > 23 or (dom is not None and not 1 <= dom <= 28) or minute % tick:
        raise _invalid(f"{where}.cron out of range or not aligned to tick")
    deadline = raw.get("deadline") or {}
    if set(deadline) not in ({"sessions"}, {"hours"}):
        raise _invalid(f"{where}.deadline needs exactly one of sessions/hours")
    timeout, grace = _pos(raw, "timeout_minutes", where), _pos(raw, "grace_minutes", where)
    if grace < timeout:
        raise _invalid(f"{where}.grace_minutes must be >= timeout_minutes")
    cleanup = raw.get("cleanup_mode")
    if cleanup not in (None, "apply", "dry_run"):
        raise _invalid(f"{where}.cleanup_mode must be apply or dry_run")
    monitor = raw.get("monitor") or {}
    name = str(monitor.get("name", ""))
    if not re.fullmatch(r"[a-z0-9_-]{1,80}", name):
        raise _invalid(f"{where}.monitor.name invalid")
    if not re.fullmatch(r"[\w.-]+\.ya?ml", str(raw.get("workflow", ""))):
        raise _invalid(f"{where}.workflow invalid")
    return Job(
        id=job_id, title=str(raw.get("title", job_id)), workflow=raw["workflow"], cron=raw["cron"],
        hour=hour, minute=minute, day_of_month=dom, enabled=bool(raw.get("enabled", True)),
        enabled_from=as_date(raw.get("enabled_from", enabled_from)),
        trading_days=bool(raw.get("trading_days", False)), ex_rights_retry=bool(raw.get("ex_rights_retry", False)),
        deadline_sessions=_pos(deadline, "sessions", where) if "sessions" in deadline else None,
        deadline_hours=_pos(deadline, "hours", where) if "hours" in deadline else None,
        timeout_minutes=timeout, grace_minutes=grace,
        active_window_minutes=_pos(raw, "active_window_minutes", where),
        concurrency_group=str(raw.get("concurrency_group") or job_id),
        depends_on=tuple(Dependency(str(d["job"]), _pos(d, "wait_minutes", where)) for d in raw.get("depends_on") or []),
        monitor_name=name, monitor_url_env=monitor.get("url_env"), cleanup_mode=cleanup,
    )


def parse_schedule(raw: Mapping[str, Any]) -> Schedule:
    try:
        if raw.get("version") != 1:
            raise _invalid("schedule version must be 1")
        dispatch, retry = dict(raw["dispatch"]), dict(raw["retry"])
        tick = _pos(dispatch, "tick_minutes", "dispatch")
        for k in ("idle_check_minutes", "normal_window_hours", "claim_grace_minutes", "lease_margin_minutes",
                  "max_subrequests", "http_backoff_ms", "http_timeout_ms", "token_expiry_warn_days"):
            _pos(dispatch, k, "dispatch")
        if 60 % tick or dispatch["idle_check_minutes"] % tick or dispatch["max_subrequests"] > 45:
            raise _invalid("dispatch cadence or subrequest budget invalid")
        for k in ("delay_minutes", "max_retries", "max_cancel_restarts"):
            _pos(retry, k, "retry")
        _pos(retry["ex_rights"], "delay_minutes", "retry.ex_rights")
        _hhmm(retry["ex_rights"]["morning_jst"])
        enabled_from = as_date(raw["enabled_from"])
        jobs: dict[str, Job] = {}
        for job_id, body in raw["jobs"].items():
            job = _parse_job(job_id, body, enabled_from, tick)
            for dep in job.depends_on:
                if dep.job not in jobs:
                    raise _invalid(f"jobs.{job_id}: dependency {dep.job} must be defined earlier")
            jobs[job_id] = job
        if not jobs or len({j.workflow for j in jobs.values()}) != len(jobs):
            raise _invalid("jobs must be non-empty with unique workflows")
        sched = Schedule(
            repository=str(raw["repository"]), ref=str(raw["ref"]), enabled_from=enabled_from,
            calendar_from=as_date(raw["calendar_from"]), lookback_days=_pos(raw, "lookback_days", "schedule"),
            jobs=jobs, dispatch=dispatch, retry=retry,
            manual_recover_months=_pos(raw["manual_recover"], "months", "manual_recover"),
            fallback=dict(raw["fallback"]), monitoring=dict(raw["monitoring"]),
            maintenance=dict(raw["maintenance"]), workflow_policy=dict(raw.get("workflow_policy") or {}),
        )
        if sched.ref != "main":
            raise _invalid("ref must be main")
        mon = sched.monitoring["scheduler"]
        if dispatch["idle_check_minutes"] >= mon["period_minutes"] + mon["grace_minutes"]:
            raise _invalid("idle_check_minutes is too long for the scheduler monitor")
        healthchecks_config(sched)
        return sched
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise _invalid(f"invalid schedule: {exc!r}") from exc


@lru_cache(maxsize=4)
def _cached(root: str) -> Schedule:
    return parse_schedule(load_config("schedule.yaml"))


def load_schedule() -> Schedule:
    return _cached(str(repo_root()))


# ---------------------------------------------------------------- 生成物

def healthchecks_config(sched: Schedule) -> dict[str, Any]:
    mon = sched.monitoring
    tag = mon["tag"]

    def cron_check(key: str, name: str, cron: str, grace: int, desc: str, url_env: str | None = None) -> dict:
        return {"key": key, "name": name, "slug": name, "tags": tag, "desc": desc,
                "schedule": cron, "tz": "UTC", "grace": grace * 60, "url_env": url_env}

    def simple_check(key: str, name: str, period_min: int, grace: int, desc: str) -> dict:
        return {"key": key, "name": name, "slug": name, "tags": tag, "desc": desc,
                "timeout": min(period_min * 60, 31536000), "grace": grace * 60, "url_env": None}

    s, r, g = mon["scheduler"], mon["recovery"], mon["degraded"]
    checks = [simple_check("scheduler", s["name"], s["period_minutes"], s["grace_minutes"],
                           "Cloudflare Worker の起動確認")]
    for j in sched.enabled_jobs():
        checks.append(cron_check(j.id, j.monitor_name, j.cron, j.grace_minutes, f"{j.title}（{j.workflow}）",
                                 j.monitor_url_env))
    checks.append(simple_check("recovery", r["name"], r["period_days"] * 1440, r["grace_minutes"],
                               "最新でない枠の復旧実行"))
    checks.append(cron_check("fallback", mon["fallback"]["name"], sched.fallback["cron"],
                             int(sched.fallback["monitor_grace_minutes"]), "GitHub 定時実行による予備起動"))
    for j in sched.enabled_jobs():
        checks.append(simple_check(f"{j.id}-degraded", f"stockradar-{j.id}-degraded", g["period_days"] * 1440,
                                   g["grace_minutes"], f"{j.title}の縮退"))
    if len(checks) > int(mon["max_checks"]):
        raise _invalid(f"too many healthchecks: {len(checks)}")
    if len({c["slug"] for c in checks}) != len(checks):
        raise _invalid("duplicate healthcheck slug")
    return {"checks": checks}


def worker_config(sched: Schedule, horizon: date) -> dict[str, Any]:
    days = cal.sessions(sched.calendar_from, horizon)
    ex = [d for d in days if is_ex_rights(d)]
    hh, mm = _hhmm(sched.retry["ex_rights"]["morning_jst"])
    d, r = sched.dispatch, sched.retry
    owner, repo = sched.repository.split("/")
    return {
        "version": 1,
        "owner": owner, "repo": repo, "ref": sched.ref,
        "dispatch": {k: d[k] for k in ("tick_minutes", "idle_check_minutes", "normal_window_hours",
                                       "max_subrequests", "http_retries", "http_backoff_ms", "http_timeout_ms",
                                       "token_expiry_warn_days")},
        "retry": {"delay_minutes": r["delay_minutes"], "max_retries": r["max_retries"],
                  "max_cancel_restarts": r["max_cancel_restarts"],
                  "ex_rights_delay_minutes": r["ex_rights"]["delay_minutes"],
                  # 対象日 00:00 UTC から翌朝の再実行までの分。
                  "ex_rights_morning_offset_minutes": 1440 + hh * 60 + mm - 540},
        "monitor": {"ping_base": sched.monitoring["ping_base"], "slug": sched.monitoring["scheduler"]["name"]},
        "jobs": [{
            "id": j.id, "workflow": j.workflow, "hour": j.hour, "minute": j.minute,
            "day_of_month": j.day_of_month, "enabled_from": j.enabled_from.isoformat(),
            "trading_days": j.trading_days, "ex_rights_retry": j.ex_rights_retry,
            "deadline_sessions": j.deadline_sessions, "deadline_hours": j.deadline_hours,
            "active_window_minutes": j.active_window_minutes, "concurrency_group": j.concurrency_group,
            "depends_on": [{"job": x.job, "wait_minutes": x.wait_minutes} for x in j.depends_on],
        } for j in sched.enabled_jobs()],
        "calendar": {"start": sched.calendar_from.isoformat(), "end": horizon.isoformat(),
                     "sessions": [x.isoformat() for x in days], "ex_rights": [x.isoformat() for x in ex]},
    }


def _jst(job: Job) -> str:
    total = job.hour * 60 + job.minute + 540
    prefix = "翌日 " if total >= 1440 else ""
    return f"{prefix}{total % 1440 // 60:02d}:{total % 60:02d}"


def render_doc(sched: Schedule) -> str:
    r, d, fb = sched.retry, sched.dispatch, sched.fallback
    lines = [
        "# 実行予定表", "",
        "<!-- 自動生成。編集しないこと。`config/schedule.yaml` を変更して "
        "`python -m stockradar.ops.schedule generate` を実行する。 -->", "",
        "この文書は `config/schedule.yaml` から生成している。契約は "
        "[adr006_ops.md](../contracts/adr006_ops.md) を参照。", "",
        f"自動起動の対象は {sched.enabled_from.isoformat()} 以降の枠。対象日は予定時刻の UTC 日付。", "",
        "## ジョブ", "",
        "| ジョブ | 内容 | workflow | UTC | JST | 頻度 | 先行ジョブ（待ち上限） | 自動復旧の期限 | タイムアウト | 排他グループ |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for j in sched.jobs.values():
        freq = "毎日" if j.day_of_month is None else f"毎月 {j.day_of_month} 日"
        if not j.enabled:
            freq += "（無効）"
        deps = "、".join(f"{x.job}（{x.wait_minutes} 分）" for x in j.depends_on) or "—"
        dl = f"{j.deadline_sessions} 営業日" if j.deadline_sessions else f"{j.deadline_hours} 時間"
        lines.append(f"| `{j.id}` | {j.title} | `{j.workflow}` | {j.hour:02d}:{j.minute:02d} | {_jst(j)} | {freq} "
                     f"| {deps} | {dl} | {j.timeout_minutes} 分 | `{j.concurrency_group}` |")
    ex_jobs = "、".join(f"`{j.id}`" for j in sched.jobs.values() if j.ex_rights_retry) or "なし"
    lines += [
        "", "## 起動と再実行", "",
        f"- Worker は {d['tick_minutes']} 分ごとに動く。各枠の確認期間内は毎回、それ以外は "
        f"{d['idle_check_minutes']} 分ごとに GitHub 上の実行を調べる。",
        f"- 予定時刻から {d['normal_window_hours']} 時間未満は `normal`、以後は `recover` で起動する。",
        f"- 失敗した枠は最後の終了から {r['delay_minutes']} 分後に {r['max_retries']} 回再起動する。",
        f"- 権利落ち日の {ex_jobs} は {r['ex_rights']['delay_minutes']} 分後と翌朝 "
        f"{r['ex_rights']['morning_jst']}（JST）に再起動する。",
        f"- ジョブ開始前に取り消された枠は {r['max_cancel_restarts']} 回まで再起動する。",
        f"- 予備起動 `{fb['workflow']}` は cron `{fb['cron']}`（UTC）で動き、予定時刻から "
        f"{fb['min_delay_minutes']} 分以上過ぎた未完了の枠を古い順に 1 件起動する。",
        f"- 手動の `recover` は当月と過去 {sched.manual_recover_months} か月が対象。",
    ]
    for j in sched.jobs.values():
        if j.cleanup_mode:
            lines.append(f"- `{j.id}` の予定枠から動く削除処理は `{j.cleanup_mode}`。")
    lines += ["", "確認期間: " + "、".join(f"`{j.id}` {j.active_window_minutes} 分" for j in sched.jobs.values()),
              "", "## 監視（Healthchecks）", "",
              "| check | 周期 | 猶予 | 送信先の指定 |", "|---|---|---|---|"]
    for c in healthchecks_config(sched)["checks"]:
        if "schedule" in c:
            period = f"`{c['schedule']}` UTC"
        elif c["timeout"] >= 86400:
            period = f"{c['timeout'] // 86400} 日"
        else:
            period = f"{c['timeout'] // 60} 分"
        src = f"`{c['url_env']}`" if c["url_env"] else "`HEALTHCHECKS_PING_KEY`"
        lines.append(f"| `{c['slug']}` | {period} | {c['grace'] // 60} 分 | {src} |")
    m = sched.maintenance
    wd = "月火水木金土日"[int(m["weekly_check_weekday"])]
    lines += ["", "## 保守の確認", "",
              f"- 毎日: 滞留 run の回収（開始から {m['stale_run_minutes']} 分以上かつ GitHub 上で終了済み）、"
              f"未実行枠の記録、カレンダー残日数（{m['calendar_warn_days']} 日未満で警告）、"
              "期限切れの機能フラグ、監視設定の差分。",
              f"- 毎週{wd}曜: 新規登録の無効化確認。",
              f"- 毎月 {m['monthly_check_day']} 日: {m['stale_issue_days']} 日を超えて更新のない Issue、"
              "手動 workflow の読取確認（" + "、".join(f"`{w}`" for w in m["readonly_checks"]) + "）。",
              "", "## 変更手順", "",
              "1. `config/schedule.yaml` を編集する。",
              "2. `python -m stockradar.ops.schedule generate` を実行する。",
              "3. Worker を再配備する。",
              "4. `python -m stockradar.ops.healthchecks sync` で差分を確認し、`--apply` で反映する。", ""]
    return "\n".join(lines)


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def render_all(sched: Schedule, horizon: date) -> dict[str, str]:
    return {WORKER_JSON: _dump(worker_config(sched, horizon)),
            HEALTHCHECKS_JSON: _dump(healthchecks_config(sched)),
            DOC_MD: render_doc(sched)}


def _read(path: Path) -> str | None:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n") if path.exists() else None


def generate(sched: Schedule | None = None, root: Path | None = None, horizon: date | None = None) -> list[str]:
    """生成物を書き、変更したパスを返す。"""
    sched, root = sched or load_schedule(), root or repo_root()
    changed = []
    for rel, text in render_all(sched, horizon or calendar_end()).items():
        path = root / rel
        if _read(path) != text:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode("utf-8"))
            changed.append(rel)
    return changed


def generated_horizon(root: Path | None = None) -> date:
    text = _read((root or repo_root()) / WORKER_JSON)
    if text is None:
        raise _invalid(f"{WORKER_JSON} is missing")
    try:
        return as_date(json.loads(text)["calendar"]["end"])
    except (ValueError, KeyError, TypeError) as exc:
        raise _invalid(f"{WORKER_JSON} is malformed") from exc


def check(sched: Schedule | None = None, root: Path | None = None) -> list[str]:
    """生成物との差分があるパスを返す。カレンダーの終端は生成時の値を使う（実行日に依存させない）。"""
    sched, root = sched or load_schedule(), root or repo_root()
    try:
        horizon = generated_horizon(root)
    except PipelineError:
        horizon = calendar_end()
    if horizon > calendar_end() or horizon < sched.calendar_from:
        return [WORKER_JSON]
    return [rel for rel, text in render_all(sched, horizon).items() if _read(root / rel) != text]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m stockradar.ops.schedule")
    ap.add_argument("command", choices=["generate", "check"])
    ap.add_argument("--horizon", help="generate 時のカレンダー終端 YYYY-MM-DD")
    args = ap.parse_args(argv)
    try:
        if args.command == "generate":
            horizon = as_date(args.horizon) if args.horizon else None
            for rel in generate(horizon=horizon):
                print(f"wrote {rel}")
            return EXIT_OK
        diff = check()
    except (PipelineError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_INVALID
    for rel in diff:
        print(f"out of date: {rel} (run: python -m stockradar.ops.schedule generate)", file=sys.stderr)
    return EXIT_FAILED if diff else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
