"""対象銘柄の選定（K6）と上場廃止の除外（K5）の公開 API。契約: docs/contracts/adr006_selection.md"""
from __future__ import annotations

from stockradar.selection.bundle import MonthlyBundle, load_bundle, pack_monthly, unpack_monthly
from stockradar.selection.config import Override, UniverseConfig, load_universe_config
from stockradar.selection.daily import UniverseResult, preview_patch, resolve_universe, run_patch
from stockradar.selection.delisted_source import (Delistings, fetch_delistings, save_delistings, seed_delisted,
                                                  stored_delistings)
from stockradar.selection.http import FakeFetcher
from stockradar.selection.listing import Listing
from stockradar.selection.monthly import MonthlyResult, run_monthly
from stockradar.store.api import Store, StoredObject

__all__ = [
    "Delistings", "fetch_delistings", "save_delistings", "stored_delistings",
    "FakeFetcher", "Listing", "MonthlyBundle", "MonthlyResult", "Override", "UniverseConfig", "UniverseResult",
    "load_universe_config", "monthly_bundle", "monthly_files", "pack_monthly", "preview_patch", "resolve_universe",
    "run_monthly", "run_patch", "seed_delisted", "unpack_monthly",
]


def monthly_files(store: Store, obj: StoredObject) -> dict[str, bytes]:
    """配布対象の equity_domestic_{core,ipo,illiquid}_with_name.csv。"""
    return load_bundle(store, obj).public


def monthly_bundle(store: Store, obj: StoredObject) -> MonthlyBundle:
    """判定根拠（.evidence）と manifest を含む全体。"""
    return load_bundle(store, obj)
