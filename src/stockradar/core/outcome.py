"""実行結果の 3 状態と理由コード。全ジョブがこの型で結果を返す。"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

SUCCESS = "success"
DEGRADED = "degraded"
FAILED = "failed"
_RANK = {SUCCESS: 0, DEGRADED: 1, FAILED: 2}

# 理由コード -> 重大度。ここにないコードは使えない。
REASONS: dict[str, str] = {
    "ok": SUCCESS,
    "market_closed": SUCCESS,
    "already_complete": SUCCESS,
    "replay_only": SUCCESS,
    "slot_not_claimed": SUCCESS,
    "events_disabled": SUCCESS,
    # 価格
    "price_exclusions": DEGRADED,
    "price_fetch_error": DEGRADED,
    "price_unverified": DEGRADED,
    "price_exclusions_exceeded": FAILED,
    "price_split_delay_suspected": FAILED,
    "price_split_delay_exempted": DEGRADED,
    "price_exempted": DEGRADED,
    "price_long_hold": DEGRADED,
    "price_long_hold_weekly": DEGRADED,
    "price_quarantine_released": SUCCESS,
    "price_repeated_exclusion": DEGRADED,
    "price_review_pending": SUCCESS,
    "price_store_corrupt": FAILED,
    "price_store_unreviewed": FAILED,
    "price_build_incomplete": FAILED,
    "benchmark_divergence": DEGRADED,
    "benchmark_invalid": FAILED,
    "benchmark_missing": FAILED,
    # 指標
    "metrics_missing": DEGRADED,
    "metrics_missing_exceeded": FAILED,
    "candle_errors": DEGRADED,
    "candle_errors_exceeded": FAILED,
    "projection_missing": DEGRADED,
    "projection_over_budget": DEGRADED,
    "projection_invalid": FAILED,
    "catalog_mismatch": FAILED,
    # イベント
    "events_unavailable": DEGRADED,
    "events_partial": DEGRADED,
    "events_truncated": DEGRADED,
    "events_blocked": DEGRADED,
    "events_job_failed": DEGRADED,
    "events_contract_violation": FAILED,
    # ユニバース
    "delisted_source_stale": DEGRADED,
    "delisted_unavailable": DEGRADED,
    "delisted_excess_removal": FAILED,
    "patch_stale": DEGRADED,
    "monthly_stale": DEGRADED,
    "monthly_expired": FAILED,
    "monthly_override": DEGRADED,
    "monthly_missing": FAILED,
    "universe_prev_missing": DEGRADED,
    "universe_fetch_carried": DEGRADED,
    "universe_gate_failed": FAILED,
    # 配布・保存
    "mirror_dropbox_failed": DEGRADED,
    "mirror_drive_failed": DEGRADED,
    "mirror_r2_failed": DEGRADED,
    "mirrors_all_failed": FAILED,
    "publish_failed": FAILED,
    "snapshot_failed": FAILED,
    "bundle_failed": FAILED,
    "bundle_encoding_fallback": SUCCESS,
    "input_invalid": FAILED,
    "storage_conflict": FAILED,
    "storage_error": FAILED,
    "storage_capacity_warning": DEGRADED,
    "storage_capacity_exceeded": FAILED,
    "gc_limit_exceeded": FAILED,
    "gc_partial_failure": DEGRADED,
    "gc_backlog": DEGRADED,
    "audit_mismatch": DEGRADED,
    "audit_unowned": DEGRADED,
    # 運用
    "missing_days": DEGRADED,
    "slot_missed": DEGRADED,
    "stale_runs_closed": SUCCESS,
    "calendar_expiring": DEGRADED,
    "config_drift": DEGRADED,
    "signup_enabled": DEGRADED,
    "issues_stale": DEGRADED,
    "maintenance_task_failed": FAILED,
    "check_skipped": SUCCESS,
    "preflight_failed": FAILED,
    "invalid_request": FAILED,
    "unexpected_skip": FAILED,
    "cancelled": FAILED,
    "timeout": FAILED,
    "stale_run": FAILED,
    "internal_error": FAILED,
}


def severity(code: str) -> str:
    try:
        return REASONS[code]
    except KeyError:
        raise ValueError(f"unknown reason code: {code}") from None


class PipelineError(Exception):
    """理由コード付きの失敗。"""

    def __init__(self, code: str, detail: str = "", data: Mapping[str, Any] | None = None):
        severity(code)
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
        self.data = dict(data or {})


@dataclass(frozen=True)
class Outcome:
    status: str
    reasons: tuple[str, ...]
    detail: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in _RANK:
            raise ValueError(f"unknown status: {self.status}")
        if not self.reasons:
            raise ValueError("outcome requires at least one reason")
        worst = max((severity(r) for r in self.reasons), key=_RANK.__getitem__)
        if worst != self.status:
            raise ValueError(f"status {self.status} inconsistent with reasons {self.reasons}")

    @classmethod
    def of(cls, reasons: Iterable[str] = (), **detail: Any) -> "Outcome":
        codes = tuple(dict.fromkeys(reasons))
        status = max((severity(r) for r in codes), key=_RANK.__getitem__, default=SUCCESS)
        if status != SUCCESS:
            codes = tuple(sorted((r for r in codes if r != "ok"), key=lambda r: -_RANK[severity(r)]))
        return cls(status, codes or ("ok",), detail)

    def merge(self, *others: "Outcome") -> "Outcome":
        detail = dict(self.detail)
        codes = list(self.reasons)
        for o in others:
            codes += o.reasons
            detail.update(o.detail)
        return Outcome.of(codes, **detail)

    @property
    def failed(self) -> bool:
        return self.status == FAILED

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "reasons": list(self.reasons), "detail": self.detail}


def judge(expected: Mapping[str, bool], results: Mapping[str, Outcome | None]) -> Outcome:
    """期待ジョブ表と照合する。expected[name]=True は必須。必須の欠落は failed。"""
    codes: list[str] = []
    stages: dict[str, Any] = {}
    for name, required in expected.items():
        res = results.get(name)
        if res is None:
            if required:
                codes.append("unexpected_skip")
                stages[name] = {"status": FAILED, "reasons": ["unexpected_skip"]}
            continue
        codes += res.reasons
        stages[name] = res.to_dict()
    for name in results:
        if name not in expected:
            codes.append("unexpected_skip")
    return Outcome.of(codes, stages=stages)
