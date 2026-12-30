"""本番の依存を組み立てる唯一の場所。"""
from __future__ import annotations

from typing import Any

from stockradar.pipeline.context import Deps


def load_local_env() -> None:
    """手元の .env を先に読み、事前検査と後段が同じ環境変数を見るようにする。"""
    from stockradar.store.blobs import load_env

    load_env()


def open_store() -> Any:
    from stockradar.store.ledger import open_store as _open

    return _open()


def build(store: Any, *, run_key: str, price_attempt: str | None = None) -> Deps:
    from stockradar.engine import api as engine
    from stockradar.events import api as events
    from stockradar.ops.dist import distribute
    from stockradar.pipeline.events_exec import Subprocess
    from stockradar.pipeline.render import render_xlsx
    from stockradar.prices import api as prices
    from stockradar.selection import api as selection
    from stockradar.store.audit import capacity_headroom

    deps = Deps(store=store, prices=prices, engine=engine, events=events, selection=selection,
                provider=prices.YFinanceProvider(), distribute=distribute, render=render_xlsx,
                run_key=run_key, price_attempt=price_attempt, events_executor=Subprocess.from_config())
    deps.headroom = lambda: capacity_headroom(store, now=deps.now())
    return deps


def legacy(store: Any) -> Any:
    from stockradar.store.legacy import LedgerLegacySource

    return LedgerLegacySource(store)
