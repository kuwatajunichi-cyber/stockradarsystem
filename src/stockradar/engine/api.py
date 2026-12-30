"""共通計算エンジンの公開 API。契約は docs/contracts/adr006_engine.md。"""
from __future__ import annotations

from stockradar.engine.bundle import build_bundle_parts, bundle_axis
from stockradar.engine.catalog import Catalog, MetricDef, all_catalogs, resolve_catalog
from stockradar.engine.compute import compute_history
from stockradar.engine.daily import DailyResult, compute_daily, daily_columns, market_surge
from stockradar.engine.history import PrecomputedHistory, precompute_history
from stockradar.engine.projection import build_projection, projection_quality
from stockradar.engine.snapshot import build_snapshot_parts, read_snapshot

__all__ = [
    "Catalog", "DailyResult", "MetricDef", "PrecomputedHistory", "all_catalogs", "build_bundle_parts",
    "build_projection", "build_snapshot_parts", "bundle_axis", "compute_daily", "compute_history",
    "daily_columns", "market_surge", "precompute_history", "projection_quality", "read_snapshot",
    "resolve_catalog",
]
