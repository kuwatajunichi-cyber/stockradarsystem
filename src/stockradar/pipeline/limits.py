"""config/pipeline.yaml の内部期限と子プロセスの上限。"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from stockradar.core import interrupt
from stockradar.pipeline.context import cfg

log = logging.getLogger("stockradar.pipeline")
DAILY_STAGES = ("prepare", "events", "finalize")
JOBS = ("daily", "patch", "monthly", "maintenance")


def _pos(v: Any, where: str) -> int:
    if not isinstance(v, int) or isinstance(v, bool) or v < 1:
        raise ValueError(f"pipeline.yaml: {where} must be a positive integer, got {v!r}")
    return v


def validate(c: Mapping[str, Any] | None = None, schedule: Any = None) -> None:
    c = cfg() if c is None else c
    d = c.get("deadlines")
    if not isinstance(d, Mapping) or set(d) != set(JOBS):
        raise ValueError(f"pipeline.yaml: deadlines must define {', '.join(JOBS)}")
    daily = d["daily"]
    if not isinstance(daily, Mapping) or set(daily) != set(DAILY_STAGES):
        raise ValueError(f"pipeline.yaml: deadlines.daily must define {', '.join(DAILY_STAGES)}")
    total = {"daily": sum(_pos(daily[s], f"deadlines.daily.{s}") for s in DAILY_STAGES)}
    total.update({j: _pos(d[j], f"deadlines.{j}") for j in JOBS if j != "daily"})
    if _pos((c.get("events_process") or {}).get("memory_mb"), "events_process.memory_mb") < 512:
        raise ValueError("pipeline.yaml: events_process.memory_mb must be at least 512")
    if schedule is not None:
        for j, minutes in total.items():
            if minutes >= schedule.job(j).timeout_minutes:
                raise ValueError(f"pipeline.yaml: deadlines.{j} must be shorter than the schedule timeout")


def seconds(job: str, stage: str | None = None) -> float:
    """内部期限（秒）。"""
    v = cfg()["deadlines"][job]
    return 60.0 * _pos(v[stage] if stage else v, f"deadlines.{job}")


def first(job: str) -> tuple[str, float | None]:
    """実行開始時に掛ける期限。設定が不正なときは期限を掛けず、事前検査で止める。"""
    stage = "prepare" if job == "daily" else None
    try:
        return stage or job, seconds(job, stage)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        log.error("no deadline for %s: %s", job, exc)
        return stage or job, None


def enter(stage: str) -> None:
    """日次の段に入る。同じ段の期限が既に掛かっていれば引き継ぐ。events の期限は実行器が持つ。"""
    log.info("stage %s", stage)
    ctl = interrupt.active()
    if ctl is None or ctl.stage == stage:
        interrupt.checkpoint()
        return
    ctl.limit(stage, None if stage == "events" else seconds("daily", stage))
