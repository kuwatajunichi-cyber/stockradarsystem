"""fingerprint によるカタログ解決と、計算パラメータの取り出し。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from stockradar.core.outcome import PipelineError
from stockradar.core.settings import config_path
from stockradar.metrics.catalog_bind import CANONICAL_YAML_NAMES
from stockradar.metrics.registry_spec import MetricMemberSpec, MetricSetSpec, load_metric_set_spec

BENCHMARK_ORDER = ("topix", "nikkei")
_BENCH_IDS = {"TOPIX": "topix", "N225": "nikkei", "NIKKEI": "nikkei"}
_BENCH_SETS = {"BOTH": ("topix", "nikkei"), "TOPIX": ("topix",), "NIKKEI": ("nikkei",)}

# 種別 -> 必要なパラメータ名
_PARAMS: dict[str, tuple[str, ...]] = {
    "turnover": (),
    "price_change": (),
    "z_turnover": ("z_lookback",),
    "turnover_ma_ratio": ("z_lookback",),
    "perfect_order": ("sma_windows",),
    "rs": (),
    "rs_accel": ("short_window", "long_window"),
    "rs_accel_z": ("short_window", "long_window", "z_lookback"),
    "beta_rs": ("beta_window", "return_window"),
    "info_ratio": ("window",),
    "rs_sma": ("sma_window", "rs_window"),
}
_LOCAL_KINDS = ("turnover", "z_turnover", "turnover_ma_ratio", "price_change", "perfect_order")
_BENCH_KINDS = ("rs", "rs_accel", "rs_accel_z", "beta_rs", "info_ratio", "rs_sma")
_FIXED = {
    "turnover_yen": "turnover",
    "price_change_pct": "price_change",
    "perfect_order_days": "perfect_order",
}
_PREFIXED = (
    (re.compile(r"^z_turnover_(\d+)$"), "z_turnover"),
    (re.compile(r"^turnover_ma_ratio_(\d+)$"), "turnover_ma_ratio"),
)
_RELATIVE = (
    (re.compile(r"^rs(\d+)_(topix|nikkei)$"), "rs"),
    (re.compile(r"^rs_acceleration_(topix|nikkei)$"), "rs_accel"),
    (re.compile(r"^rs_acceleration_zscore_(topix|nikkei)$"), "rs_accel_z"),
    (re.compile(r"^beta_adjusted_rs_(topix|nikkei)$"), "beta_rs"),
    (re.compile(r"^information_ratio_(topix|nikkei)$"), "info_ratio"),
    (re.compile(r"^rs_sma\d+_(topix|nikkei)$"), "rs_sma"),
)


def min_periods(window: int) -> int:
    """窓内に必要な有効標本数（カタログの計算式の一部）。"""
    return max(20, int(window * 0.7))


@dataclass(frozen=True)
class MetricDef:
    key: str
    kind: str
    value_type: str
    bench: str | None
    params: dict[str, Any]
    min_history: int
    lookback: int | None

    @property
    def required_bars(self) -> int:
        """入力窓がすべて埋まるのに必要な本数（評価日を含む）。"""
        p = self.params
        if self.kind == "turnover":
            return 1
        if self.kind == "price_change":
            return 2
        if self.kind in ("z_turnover", "turnover_ma_ratio"):
            return p["z_lookback"] + 1
        if self.kind == "perfect_order":
            return max(self.min_history, max(p["sma_windows"]))
        if self.kind in ("rs", "info_ratio"):
            return p["window"] + 1
        if self.kind == "rs_accel":
            return max(p["short_window"], p["long_window"]) + 1
        if self.kind == "rs_accel_z":
            return max(p["short_window"], p["long_window"]) + p["z_lookback"]
        if self.kind == "beta_rs":
            return p["return_window"] + p["beta_window"] + 1
        if self.kind == "rs_sma":
            return p["sma_window"] + p["rs_window"]
        raise ValueError(self.kind)


@dataclass(frozen=True)
class Catalog:
    spec: MetricSetSpec
    fingerprint: str
    metric_keys: list[str]
    benchmarks: list[str]
    metrics: tuple[MetricDef, ...]

    @property
    def set_key(self) -> str:
        return self.spec.set_key

    @property
    def value_types(self) -> dict[str, str]:
        return {m.key: m.value_type for m in self.metrics}

    @property
    def int_keys(self) -> list[str]:
        return [m.key for m in self.metrics if m.value_type == "int"]

    @property
    def required_bars(self) -> dict[str, int]:
        return {m.key: m.required_bars for m in self.metrics}

    def find(self, kind: str, bench: str | None = None) -> MetricDef | None:
        return next((m for m in self.metrics if m.kind == kind and m.bench == bench), None)

    def daily_metric_order(self) -> list[str]:
        """日次 CSV の並び（銘柄単独の指標、続いてベンチマークごとの指標）。"""
        local = [m.key for k in _LOCAL_KINDS for m in self.metrics if m.kind == k]
        rel = [m.key for b in self.benchmarks for k in _BENCH_KINDS
               for m in self.metrics if m.kind == k and m.bench == b]
        return local + rel

    def n_local(self) -> int:
        return sum(1 for m in self.metrics if m.bench is None)


def _mismatch(detail: str) -> PipelineError:
    return PipelineError("catalog_mismatch", detail)


def _classify(key: str) -> tuple[str, str | None, int | None]:
    if key in _FIXED:
        return _FIXED[key], None, None
    for pat, kind in _PREFIXED:
        m = pat.match(key)
        if m:
            return kind, None, int(m.group(1))
    for pat, kind in _RELATIVE:
        m = pat.match(key)
        if m:
            return (kind, m.group(2), int(m.group(1))) if kind == "rs" else (kind, m.group(1), None)
    raise _mismatch(f"unsupported metric: {key}")


def _positive_int(key: str, name: str, v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
        raise _mismatch(f"{key}: invalid parameter {name}={v!r}")
    return v


def _metric(m: MetricMemberSpec) -> MetricDef:
    # 計算に使う値は fingerprint の対象である definition_canonical からだけ取る
    d = m.definition_canonical
    key = str(d.get("metric_key"))
    if key != m.metric_key or d.get("value_type") != m.value_type:
        raise _mismatch(f"{m.metric_key}: definition_canonical disagrees with member")
    kind, bench, window = _classify(key)
    value_type = str(d["value_type"])
    if value_type != ("int" if kind == "perfect_order" else "float"):
        raise _mismatch(f"{key}: unsupported value_type {value_type}")
    raw = dict(d.get("parameters") or {})
    if set(raw) != set(_PARAMS[kind]):
        raise _mismatch(f"{key}: parameters {sorted(raw)} != {sorted(_PARAMS[kind])}")
    params: dict[str, Any] = {}
    for name, v in raw.items():
        if name == "sma_windows":
            if not isinstance(v, (list, tuple)) or len(v) != 3:
                raise _mismatch(f"{key}: sma_windows needs 3 values")
            params[name] = tuple(_positive_int(key, name, x) for x in v)
        else:
            params[name] = _positive_int(key, name, v)
    if kind == "rs":
        params["window"] = window
    elif window is not None and params["z_lookback"] != window:
        raise _mismatch(f"{key}: z_lookback disagrees with key")
    declared = {_BENCH_IDS.get(b.upper(), b) for b in m.required_benchmarks}
    if declared and declared != {bench}:
        raise _mismatch(f"{key}: required_benchmarks disagrees with key")
    return MetricDef(key, kind, value_type, bench, params,
                     _positive_int(key, "min_history_days", d.get("min_history_days")),
                     m.lookback_trading_days)


def catalog_from_spec(spec: MetricSetSpec) -> Catalog:
    metrics = tuple(_metric(m) for m in spec.members)
    keys = [m.key for m in metrics]
    if len(set(keys)) != len(keys):
        raise _mismatch("duplicate metric keys")
    benches = [b for b in BENCHMARK_ORDER if any(m.bench == b for m in metrics)]
    vp = spec.version_parameters
    if "rs_benchmark" in vp and tuple(benches) != _BENCH_SETS.get(str(vp["rs_benchmark"]).upper()):
        raise _mismatch("rs_benchmark disagrees with members")
    if "rs_windows" in vp:
        for b in benches:
            got = [m.params["window"] for m in metrics if m.kind == "rs" and m.bench == b]
            if got and got != list(vp["rs_windows"]):
                raise _mismatch("rs_windows disagrees with members")
    checks = (("z_lookback_days", "z_turnover", "z_lookback"), ("sma75_window", "rs_sma", "sma_window"),
              ("sma75_rs_window", "rs_sma", "rs_window"))
    for name, kind, param in checks:
        if name in vp and any(m.params[param] != vp[name] for m in metrics if m.kind == kind):
            raise _mismatch(f"{name} disagrees with members")
    return Catalog(spec, spec.set_fingerprint, keys, benches, metrics)


@lru_cache(maxsize=4)
def _all(directory: str) -> dict[str, Catalog]:
    out: dict[str, Catalog] = {}
    for name in sorted(CANONICAL_YAML_NAMES):
        path = Path(directory) / name
        try:
            spec = load_metric_set_spec(path)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise _mismatch(f"cannot load {name}: {exc}") from exc
        cat = catalog_from_spec(spec)
        if cat.fingerprint in out:
            raise _mismatch(f"duplicate fingerprint: {name}")
        out[cat.fingerprint] = cat
    return out


def all_catalogs() -> list[Catalog]:
    return list(_all(str(config_path("metrics"))).values())


def resolve_catalog(fingerprint: str) -> Catalog:
    """DB の active セットが持つ fingerprint からカタログを引く。"""
    target = fingerprint.strip().lower() if isinstance(fingerprint, str) else ""
    if not re.fullmatch(r"[0-9a-f]{64}", target):
        raise _mismatch("fingerprint must be 64 hex chars")
    cat = _all(str(config_path("metrics"))).get(target)
    if cat is None:
        raise _mismatch(f"no catalog for fingerprint {target[:12]}")
    return cat
