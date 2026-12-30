"""実行経路が使う依存と共通処理。"""
from __future__ import annotations

import json
import logging
import re
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from stockradar.core import calendar, interrupt
from stockradar.core.codec import canonical_json, gunz, gz, jsonable
from stockradar.core.outcome import FAILED, Outcome, PipelineError, judge, severity
from stockradar.core.settings import flag, load_config
from stockradar.ops.common import as_date
from stockradar.ops.mirror import cutoff_month, load_distribution
from stockradar.store.api import Store, StoredObject

log = logging.getLogger("stockradar.pipeline")

SNAPSHOT = "snapshot_only"
BUNDLE = "web_asof"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Deps:
    """差し替え可能な依存。prices / engine / events / selection は各 api モジュールと同じ関数を持つ。"""

    store: Store
    prices: Any
    engine: Any
    events: Any
    selection: Any
    provider: Any
    distribute: Callable[..., Outcome]
    render: Callable[[bytes, date], bytes]
    now: Callable[[], datetime] = _utcnow
    sources: Any = None
    headroom: Callable[[], int] | None = None
    run_key: str = "local"
    price_attempt: str | None = None
    delisted_fetcher: Any = None  # 上場廃止一覧の取得元（None は本番）
    history_cache: Any = None  # 複数日の処理で使い回す事前計算。結果には影響しない
    cache: dict[str, Any] = field(default_factory=dict)
    events_executor: Any = None  # イベント段の実行器（None は同一プロセス。本番は子プロセス）

    @property
    def today(self) -> date:
        return calendar.today_jst(self.now())


def cfg() -> dict[str, Any]:
    return load_config("pipeline.yaml")


def flag_date(name: str) -> date:
    return date.fromisoformat(str(flag(name)))


def window_start(today: date) -> date:
    """公開物とミラーを保持する最初の日。"""
    return date.fromisoformat(cutoff_month(today, int(load_distribution()["retention"]["months"])) + "-01")


def in_publish_window(day: date, today: date) -> bool:
    return day >= window_start(today)


def in_bundle_window(day: date, today: date) -> bool:
    keep = int(load_config("storage_lifecycle.yaml")["derived"][BUNDLE]["retention"]["sessions"])
    return calendar.sessions_between(day, today) < keep


# ---- 実行種別

def parse_day(text: str | None) -> date | None:
    if text is None or not str(text).strip():
        return None
    try:
        return as_date(str(text))
    except ValueError:
        raise PipelineError("invalid_request", f"date must be YYYY-MM-DD: {str(text)[:20]!r}") from None


# ---- 結果

_SECRET = re.compile(r"(?i)(bearer\s+\S+|(?:key|token|secret|password|signature)\s*[=:]\s*[^&\s,]+|https?://\S+)")


def scrub(text: str, limit: int = 500) -> str:
    return _SECRET.sub("[redacted]", text)[:limit]


def error_outcome(exc: BaseException, default: str = "internal_error") -> Outcome:
    if isinstance(exc, PipelineError):
        codes = [exc.code] if severity(exc.code) == FAILED else [default, exc.code]
        if exc.code == "storage_error" and default != "internal_error":
            codes = [default, exc.code]  # どの成果物が欠けたかを理由コードで示す
        return Outcome.of(codes, error=scrub(exc.detail), **({"data": jsonable(exc.data)} if exc.data else {}))
    log.error("unexpected error: %s\n%s", type(exc).__name__, scrub("".join(traceback.format_tb(exc.__traceback__)), 4000))
    return Outcome.of([default], error=scrub(f"{type(exc).__name__}: {exc}"))


@contextmanager
def stage(results: dict[str, Outcome | None], name: str, default: str = "internal_error") -> Iterator[None]:
    """段の例外を結果に変換する。中断はそのまま外へ出す。"""
    interrupt.checkpoint()
    try:
        yield
    except Exception as exc:  # 段ごとに独立させ、結果として集約する
        results[name] = error_outcome(exc, default)
        log.error("stage %s failed: %s", name, results[name].to_dict())  # type: ignore[union-attr]
    interrupt.checkpoint()


def outcome_from(d: dict[str, Any]) -> Outcome:
    return Outcome.of([r for r in d["reasons"]], **(d.get("detail") or {}))


_IDLE = frozenset({"already_complete", "check_skipped"})


def aggregate(results: dict[str, Outcome | None], expected: tuple[str, ...] | None = None) -> Outcome:
    """全段を必須として集約する。

    一部の段だけが「済み」「対象外」だった場合、その理由は段の記録にだけ残す。
    全体の結果に載せると、縮退通知が解除されなくなるため。
    """
    out = judge({k: True for k in (expected or tuple(results))}, results)
    if _IDLE & set(out.reasons) and set(out.reasons) - _IDLE:
        return Outcome.of([r for r in out.reasons if r not in _IDLE], **out.detail)
    return out


def pack_json(obj: Any) -> bytes:
    return gz(canonical_json(jsonable(obj)))


def unpack_json(data: bytes) -> Any:
    return json.loads(gunz(data).decode("utf-8"))


# ---- 保存

def load_cached(deps: Deps, obj: StoredObject, loader: Callable[[bytes], Any]) -> Any:
    key = f"obj:{obj.sha256}"
    if key not in deps.cache:
        deps.cache[key] = loader(deps.store.read(obj))
    return deps.cache[key]


def require(store: Store, kind: str, slot: str, code: str) -> StoredObject:
    obj = store.get(kind, slot)
    if obj is None:
        raise PipelineError(code, f"{kind}/{slot} does not exist")
    return obj


def put_current(store: Store, kind: str, data: bytes, meta: dict[str, Any] | None = None,
                base: StoredObject | None = None) -> StoredObject:
    """"current" 枠を CAS で更新する。"""
    return store.put(kind, "current", data, meta=jsonable(meta or {}), expected=base.sha256 if base else None)


def save_run_artifact(deps: Deps, name: str, data: bytes, suffix: str = "") -> StoredObject:
    return deps.store.put("run_artifact", f"{deps.run_key}/{name}", data, suffix=suffix)
