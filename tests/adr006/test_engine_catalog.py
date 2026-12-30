"""カタログ解決（F17, F35, F101）。"""
from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from stockradar.core.outcome import PipelineError
from stockradar.core.settings import repo_root
from stockradar.engine import api
from stockradar.engine.catalog import catalog_from_spec
from stockradar.engine.compute import compute, prepare
from stockradar.metrics.registry_spec import load_metric_set_spec
from tests.fixtures.adr006.engine import synth as s

pytestmark = pytest.mark.unit


def test_fingerprints_unchanged():
    files = sorted((repo_root() / "config" / "metrics").glob("*.yaml"))
    assert {f.name: load_metric_set_spec(f).set_fingerprint for f in files} == s.FINGERPRINTS
    assert {c.fingerprint for c in api.all_catalogs()} == set(s.FINGERPRINTS.values())


@pytest.mark.parametrize("name,fp", sorted(s.FINGERPRINTS.items()))
def test_all_catalogs_produce_their_columns(name, fp):
    spec = load_metric_set_spec(repo_root() / "config" / "metrics" / name)
    cat = api.resolve_catalog(fp)
    keys = [m.metric_key for m in spec.members]
    assert cat.spec == spec and cat.fingerprint == fp and cat.metric_keys == keys
    assert cat.benchmarks == ["topix", "nikkei"]
    series, benches, names = s.universe(2)
    assert list(api.compute_history(series["1300"], benches, cat).columns) == keys
    res = api.compute_daily(series, benches, cat, s.DAY, names)
    assert res.outcome.status == "success"
    assert [c for c in res.frame.columns if c in keys] == cat.daily_metric_order()
    assert set(cat.daily_metric_order()) == set(keys)
    parts = api.build_snapshot_parts(res.frame, cat, set_id=s.SET_ID, run_date=s.DAY,
                                     input_fingerprint="f" * 64, input_id="in-1")
    assert list(api.read_snapshot(parts[0].data).columns) == keys
    proj = api.build_projection(series, benches, cat, [s.DAY])
    assert list(proj.columns[2:-2]) == keys


@pytest.mark.parametrize("fp", ["", "abc", "0" * 64, None])
def test_unknown_fingerprint(fp):
    with pytest.raises(PipelineError) as e:
        api.resolve_catalog(fp)
    assert e.value.code == "catalog_mismatch"


def test_catalog_requires_argument():
    with pytest.raises(TypeError):
        api.resolve_catalog()  # type: ignore[call-arg]


def _with_param(spec, key, **params):
    members = tuple(
        replace(m, definition_canonical={**m.definition_canonical,
                                         "parameters": {**m.definition_canonical["parameters"], **params}})
        if m.metric_key == key else m for m in spec.members)
    return replace(spec, members=members)


def test_parameters_come_from_catalog(monkeypatch):
    series, benches, _ = s.universe(1)
    cat = s.catalog()
    base = api.compute_history(series["1300"], benches, cat)
    for k, v in {"Z_LOOKBACK_DAYS": "10", "RS_WINDOWS": "5", "RS_BENCHMARK": "TOPIX"}.items():
        monkeypatch.setenv(k, v)
    assert api.compute_history(series["1300"], benches, api.resolve_catalog(s.V11)).equals(base)
    other = catalog_from_spec(_with_param(cat.spec, "information_ratio_topix", window=40))
    got = api.compute_history(series["1300"], benches, other)
    assert got["information_ratio_topix"].iloc[-1] != base["information_ratio_topix"].iloc[-1]
    assert got["information_ratio_nikkei"].equals(base["information_ratio_nikkei"])


def test_inconsistent_catalog_rejected():
    spec = s.catalog().spec
    for bad in (_with_param(spec, "z_turnover_60", z_lookback=30),
                _with_param(spec, "rs_sma75_topix", sma_window=50),
                _with_param(spec, "rs31_topix", extra=1)):
        with pytest.raises(PipelineError) as e:
            catalog_from_spec(bad)
        assert e.value.code == "catalog_mismatch"


def test_engine_reads_no_environment():
    root = Path(api.__file__).parent
    for f in root.glob("*.py"):
        src = f.read_text(encoding="utf-8")
        assert not re.search(r"os\.environ|getenv|Z_LOOKBACK_DAYS|RS_WINDOWS|RS_BENCHMARK|ADR005_", src), f
        assert "load_metric_set_spec()" not in src


def _measured_bars(m, stock, bench) -> int:
    """最後の値を、全期間で計算した値と同じに再現できる最小の本数。"""
    def last(k):
        b = prepare(s.plain("x", stock.iloc[-k:]))
        bb = prepare(s.plain("b", bench.iloc[-k:]))
        return compute(b, {m.bench: bb} if m.bench else {}, (m,), k - 1).values[-1, 0]

    full = last(len(stock))
    k = m.required_bars
    assert np.isclose(last(k), full, rtol=1e-10, atol=1e-12)
    shorter = last(k - 1) if k > 1 else np.nan
    assert np.isnan(shorter) or not np.isclose(shorter, full, rtol=1e-10, atol=1e-12)
    return k


def test_lookback_equals_actual_required_bars():
    for cat in api.all_catalogs():
        for m in cat.metrics:
            assert m.lookback == m.required_bars, (cat.set_key, m.key)
    # perfect_order_days は遡る長さに上限がないため、連続が 0 になる下降局面で測る
    stock, bench = s.bars(3, 600, drift=-0.004), s.bars(4, 600)
    for m in s.catalog().metrics:
        if m.bench in (None, "topix"):
            assert _measured_bars(m, stock, bench) == m.lookback
    need = s.catalog().required_bars
    assert need["beta_adjusted_rs_topix"] == 379 and need["rs_acceleration_zscore_topix"] == 312
