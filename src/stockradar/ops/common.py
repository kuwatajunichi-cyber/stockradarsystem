"""ops 共通の時刻・ログ・終了コード。"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
from collections.abc import Mapping
from datetime import date, datetime, timezone
from typing import Any

from stockradar.core.outcome import Outcome, PipelineError

log = logging.getLogger("stockradar.ops")

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_FAILED = 2

_URL = re.compile(r"https?://\S+")


def utc(value: datetime | str) -> datetime:
    """datetime か ISO 文字列を UTC の aware datetime にする。naive は拒否する。"""
    if isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        value = datetime.fromisoformat(text)
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"timezone-aware datetime required: {value!r}")
    return value.astimezone(timezone.utc)


def now_utc(now: datetime | str | None = None) -> datetime:
    return datetime.now(timezone.utc) if now is None else utc(now)


def iso(value: datetime) -> str:
    return utc(value).isoformat().replace("+00:00", "Z")


def as_date(value: date | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise ValueError(f"invalid date: {text!r}")
    return date.fromisoformat(text)


def env_of(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def env_get(env: Mapping[str, str], name: str) -> str:
    return (env.get(name) or "").strip()


def safe_error(exc: BaseException) -> str:
    """記録用の短いエラー文。URL は秘密を含みうるので伏せる。"""
    text = _URL.sub("<url>", str(exc))
    return f"{type(exc).__name__}: {text}"[:300]


def exit_code(outcome: Outcome) -> int:
    if not outcome.failed:
        return EXIT_OK
    return EXIT_INVALID if outcome.reasons[0] in ("invalid_request", "preflight_failed") else EXIT_FAILED


def emit(outcome: Outcome) -> int:
    """結果を JSON で出力し終了コードを返す。"""
    print(json.dumps(outcome.to_dict(), ensure_ascii=False, default=str))
    return exit_code(outcome)


def outcome_from_error(exc: BaseException, default: str = "internal_error") -> Outcome:
    if isinstance(exc, PipelineError):
        return Outcome.of([exc.code], error=safe_error(exc), **{k: v for k, v in exc.data.items() if k != "error"})
    return Outcome.of([default], error=safe_error(exc))


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s %(message)s")


def setup_cli() -> None:
    """手元の CLI の開始処理。ログを設定し、.env を環境変数へ補う。"""
    import importlib

    setup_logging()
    importlib.import_module("stockradar.store.blobs").load_env()


def open_default_store() -> Any:
    """本番の Store を遅延 import で開く。"""
    import importlib

    return importlib.import_module("stockradar.store.ledger").open_store()


def shift_month(d: date, months: int) -> date:
    """d の属する月から months か月ずらした月の 1 日。"""
    idx = d.year * 12 + d.month - 1 + months
    return date(idx // 12, idx % 12 + 1, 1)
