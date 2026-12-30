from __future__ import annotations

import copy
from datetime import date

import pytest

from stockradar.core.outcome import PipelineError
from stockradar.core.settings import config_path, load_config
from stockradar.events import api
from stockradar.events.config import load_events_config
from stockradar.events.registry import (check_sources, hosts_in_python, load_registry, new_package_files,
                                        require_source, unregistered_hosts)

pytestmark = pytest.mark.unit


def _raw():
    return copy.deepcopy(load_config("data_sources.yaml"))


def test_registry_covers_required_sources():
    reg = load_registry()
    assert {"kabutan", "tdnet", "yfinance", "jpx"} <= set(reg.sources)
    for name in ("kabutan", "tdnet"):
        s = reg.require(name)
        assert s.permission == "confirmed_by_owner"
        assert s.checked_on >= date(2026, 12, 30)
        assert s.permission_note
    assert "edinet" not in reg.sources
    assert check_sources().status == "success"


def test_live_operational_settings_are_valid(live_configs):
    """conftest が固定する前の値も、各設定の検査を通ること。"""
    from stockradar.events.registry import USABLE
    from stockradar.ops.mirror import enabled_targets
    from stockradar.selection.config import parse_config

    reg = load_registry(live_configs["data_sources.yaml"])
    cfg = load_events_config(live_configs["events.yaml"])
    parse_config(live_configs["universe.yaml"])
    enabled_targets(live_configs["distribution.yaml"])
    for name, src in live_configs["events.yaml"]["sources"].items():
        if src.get("enabled", True):
            assert reg.sources[name].permission in USABLE
    assert cfg is not None


def test_unregistered_and_unpermitted_rejected():
    with pytest.raises(PipelineError) as e:
        require_source("unknown")
    assert e.value.code == "preflight_failed"
    for status in ("denied", "unreviewed"):
        raw = _raw()
        raw["sources"]["kabutan"]["permission"]["status"] = status
        reg = load_registry(raw)
        out = check_sources(["kabutan", "tdnet"], registry=reg)
        assert out.failed and out.reasons == ("preflight_failed",)
        assert api.preflight(registry=reg, env={}).failed
        # 無効化した提供元は検査しない
        assert not api.preflight(registry=reg, env={"EVENTS_DISABLED_SOURCES": "kabutan"}).failed


def test_expired_review_rejected():
    raw = _raw()
    raw["sources"]["tdnet"]["review_by"] = "2027-01-01"
    reg = load_registry(raw)
    reg.require("tdnet", date(2027, 1, 1))
    with pytest.raises(PipelineError):
        reg.require("tdnet", date(2027, 1, 2))


@pytest.mark.parametrize("key", ["provider", "terms_url", "checked_on", "permission", "redistribution",
                                 "retention", "allowed_hosts"])
def test_incomplete_entry_rejected(key):
    raw = _raw()
    del raw["sources"]["jpx"][key]
    with pytest.raises(PipelineError):
        load_registry(raw)


def test_new_packages_only_contact_registered_hosts():
    files = new_package_files()
    assert any(f.parent.name == "events" for f in files)
    # 人が開くためのリンク先（config/link_policy.json）は許す。
    links = load_config("link_policy.json")["hosts"]
    assert unregistered_hosts([*files, config_path("events.yaml")], extra_allowed=links) == {}


def test_scanner_detects_unregistered_hosts(tmp_path):
    f = tmp_path / "m.py"
    f.write_text('"""https://doc.invalid/"""\n# https://comment.invalid\n'
                 'A = "https://scrape.invalid/x"\nB = f"https://{ref}.supabase.co/rest"\n'
                 'C = f"https://{a}.other.invalid/"\nD = "https://hc-ping.com/k"\nE = f"https://{host}/p"\n',
                 encoding="utf-8")
    assert hosts_in_python(f.read_text()) == {"scrape.invalid", "supabase.co", "other.invalid", "hc-ping.com"}
    assert unregistered_hosts([f]) == {f.as_posix(): ["other.invalid", "scrape.invalid"]}
    assert not load_registry().known("evilgithub.com")


@pytest.mark.parametrize("path,value", [
    (("http", "user_agent"), "Mozilla/5.0 Chrome/124"),
    (("sources", "kabutan", "min_interval_seconds"), 1),
    (("sources", "tdnet", "mode"), "proxy"),
    (("window", "cutoff"), "25:00"),
    (("window", "lookback_days"), 0),
    (("http", "unknown"), 1),
])
def test_invalid_config_rejected(path, value):
    raw = copy.deepcopy(load_config("events.yaml"))
    node = raw
    for k in path[:-1]:
        node = node[k]
    node[path[-1]] = value
    with pytest.raises(PipelineError):
        load_events_config(raw)


def test_config_defaults():
    cfg = load_events_config()
    assert (cfg.lookback_days, cfg.cutoff) == (20, "15:30")
    assert cfg.scoring.aliases, "別称辞書が読み込まれていること"
    raw = copy.deepcopy(load_config("events.yaml"))
    raw["sources"]["tdnet"]["base_url"] = "https://elsewhere.invalid/inbs"
    assert api.preflight(config=load_events_config(raw), env={}).failed
