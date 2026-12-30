"""保持台帳の検査と容量ゲート（CI で落ちる）。"""
from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest

from stockradar.core.settings import repo_root
from stockradar.store import lifecycle, rules

pytestmark = pytest.mark.unit


def cfg() -> dict:
    return copy.deepcopy(lifecycle.load())


def test_registry_and_capacity_gate() -> None:
    assert lifecycle.check_all() == []


def test_forecast_assumptions() -> None:
    f = lifecycle.load()["capacity"]["forecast"]
    assert (f["codes"], f["years"], f["sessions_per_year"]) == (3000, 5, 250) and f["limit_gb"] <= 7
    assert lifecycle.forecast()["total"] <= 7
    # 保持期間があるので定常状態で頭打ちになる
    plateau = lifecycle.forecast(years=7)["total"]
    assert plateau <= 7 and lifecycle.forecast(years=12)["total"] == pytest.approx(plateau)


def test_gate_rejects_growth() -> None:
    c = cfg()
    c["derived"]["web_asof"]["cost"]["mb"] = 12
    assert any("capacity forecast" in e for e in lifecycle.check_all(c))


def test_retention_table() -> None:
    c = lifecycle.load()
    o, d, t = c["objects"], c["derived"], c["tables"]
    assert o["price_store"]["retention"]["keep_superseded"] == 3 and o["price_store"]["grace_days"] == 7
    for k in ("daily_input", "quality", "universe_daily", "monthly", "legacy_input"):
        assert o[k]["retention"]["days"] >= 1825
    assert o["monthly"]["retention"]["keep_latest"] == 2
    assert d["web_asof"]["retention"]["sessions"] == 300 and d["web_asof"]["retention"]["shrink_sessions"] == 245
    assert d["web_asof"]["grace_days"] == 14
    assert o["published_csv"]["retention"] == {"type": "months", "months": 3}
    assert o["run_artifact"]["retention"]["days"] == 14
    assert (t["download_grants"]["days"], t["user_preferences_history"]["keep"]) == (400, 200)
    assert c["gc"]["purged_row_days"] == 90
    # 保全用の写しは有期限
    assert o["archive"]["retention"]["type"] == "days" and o["archive"]["cost"]["one_off"]


def test_discovery_and_unregistered_table(tmp_path: Path) -> None:
    (tmp_path / "001.sql").write_text(
        "-- CREATE TABLE ignored (x int);\nCREATE TABLE IF NOT EXISTS public.a (x int);\n"
        "create table b(x int);\nCREATE TEMP TABLE tmp (x int);", encoding="utf-8")
    (tmp_path / "002.sql").write_text(
        "DROP TABLE IF EXISTS b;\nINSERT INTO public.storage_retention_extra VALUES ('a', ARRAY['x'], NULL, 5, NULL);",
        encoding="utf-8")
    assert lifecycle.discover_tables(tmp_path) == {"a"}
    assert lifecycle.extra_retention_tables(tmp_path) == {"a"}
    found = lifecycle.discover_tables() | {"brand_new"}
    assert any("brand_new" in e for e in lifecycle.validate(cfg(), found))
    c = cfg()
    c["tables"]["brand_new"] = {"owner": "x", "retention": "days", "days": 5}
    assert any("storage_retention_extra" in e for e in lifecycle.validate(c, found, lifecycle.extra_retention_tables()))
    assert lifecycle.validate(c, found, lifecycle.extra_retention_tables() | {"brand_new"}) == []


def test_invalid_entries() -> None:
    c = cfg()
    del c["objects"]["quality"]
    c["objects"]["run_artifact"]["readers"]["x"] = 30
    c["environments"]["dev"]["prefix"] = ""
    c["objects"]["event_cache"]["cost"] = {"per": "session", "mb": 1}
    errs = "\n".join(lifecycle.validate(c))
    for want in ("objects.quality: missing", "reader x needs 30", "prefixes must be non-empty", "unbounded growth"):
        assert want in errs


def test_classify_and_write_guard() -> None:
    for kind, (prefix, _) in rules.KINDS.items():
        assert lifecycle.check_writable(prefix + "2026-12-28/x").name == kind
    assert lifecycle.classify("runs/daily/x").section == "legacy"  # type: ignore[union-attr]
    for bad in ("unknown/x", "derived-series/x", "runs/daily/x", "011_work/x"):
        with pytest.raises(Exception, match="unregistered"):
            lifecycle.check_writable(bad)
    assert lifecycle.mirror_key("0011_work/a") == "011_work/a" == lifecycle.mirror_key("011_work/a")
    with pytest.raises(Exception, match="mirror"):
        lifecycle.mirror_key("published/csv/a")


def test_single_r2_factory() -> None:
    root = repo_root() / "src" / "stockradar"
    new = ("core", "store", "pipeline", "ops", "prices", "engine", "events", "selection")
    users = [p.relative_to(root).as_posix() for d in new for p in (root / d).rglob("*.py")
             if re.search(r"boto3\.client|import boto3", p.read_text(encoding="utf-8"))]
    assert users == ["store/blobs.py"]


def test_retirement_sql_outside_chain() -> None:
    root = repo_root() / "supabase"
    assert (root / "retirement" / "retire_legacy.sql").is_file()
    for f in (root / "migrations").glob("03[1-9]_*.sql"):
        assert not re.search(r"\bDROP\s+TABLE\b", f.read_text(encoding="utf-8"), re.I), f.name
