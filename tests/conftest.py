"""テスト共通設定。

- すべてのテストに分類マーカーを必須にする（無いテストが CI から黙って外れないようにする）。
- 本番の資格情報を環境から外し、.env を読ませない。
- ループバック以外への接続を禁止する。
- 運用で変える設定（切替日、機能フラグ、運用手順の切替項目）は固定する。
"""
from __future__ import annotations

import copy
import ipaddress
import os
import socket
from pathlib import Path
from typing import Any

import pytest
import yaml

MARKERS = ("unit", "job_integration", "smoke", "postgres_integration")
_KEEP_ENV = {"STOCKRADAR_TEST_PG_DSN"}
_ROOT = Path(__file__).resolve().parents[1]


def _strip_credentials() -> None:
    reg = yaml.safe_load((_ROOT / "config" / "secrets_registry.yaml").read_text(encoding="utf-8"))
    names = set(reg["entries"]) | set(reg.get("retired") or []) | {"GITHUB_ACTIONS", "GITHUB_RUN_ID",
                                                                   "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"}
    for name in names - _KEEP_ENV:
        os.environ.pop(name, None)
    import dotenv

    dotenv.load_dotenv = lambda *a, **k: False  # type: ignore[assignment]


_strip_credentials()

# 運用で変える値。テストの日付と期待値はこの値を前提にする。
PINNED_ENABLED_FROM = "2027-01-01"
PINNED_FLAGS: dict[str, Any] = {"bundle_columnar_encoding": True, "quality_gate_enforce_from": "2027-01-19",
                                "recover_enabled_from": "2027-01-04", "gc_mode": "apply"}


PINNED_PERMISSION = {"kabutan": "confirmed_by_owner", "tdnet": "confirmed_by_owner",
                     "yfinance": "existing_use", "jpx": "existing_use"}
_PINNED_FILES = ("schedule.yaml", "feature_flags.yaml", "universe.yaml", "events.yaml", "data_sources.yaml",
                 "distribution.yaml")


def _pin_operations() -> dict[str, dict[str, Any]]:
    """運用手順で書き換える値を固定する。リポジトリ上の値は CI の preflight が検査する。"""
    from stockradar.core.settings import load_config

    live = {name: copy.deepcopy(load_config(name)) for name in _PINNED_FILES}
    sched = load_config("schedule.yaml")
    sched["enabled_from"] = PINNED_ENABLED_FROM
    for job in sched["jobs"].values():
        job.pop("enabled_from", None)
        job["enabled"] = True
    sched["jobs"]["maintenance"]["cleanup_mode"] = "apply"
    flags = load_config("feature_flags.yaml")["flags"]
    for name, value in PINNED_FLAGS.items():
        flags[name].update(value=value, remove_after="2027-12-31")
    universe = load_config("universe.yaml")
    universe["freshness"]["override"] = None
    universe["delisted"]["acknowledged_removals"] = []
    events = load_config("events.yaml")
    events["import"]["dir"] = ""
    for src in events["sources"].values():
        src.update(enabled=True, mode="auto")
    for name, src in load_config("data_sources.yaml")["sources"].items():
        src.update(review_by=None, authorized_hosts=[])
        src["permission"]["status"] = PINNED_PERMISSION.get(name, "permitted")
    for target in load_config("distribution.yaml")["targets"].values():
        target["enabled"] = True
    return live


_LIVE = _pin_operations()


@pytest.fixture
def live_schedule() -> dict[str, Any]:
    """リポジトリに書かれたままの config/schedule.yaml。"""
    return copy.deepcopy(_LIVE["schedule.yaml"])


@pytest.fixture
def live_configs() -> dict[str, dict[str, Any]]:
    """テスト用に固定する前の設定。"""
    return copy.deepcopy(_LIVE)


def unmarked(items: list[Any]) -> list[str]:
    return [it.nodeid for it in items if not any(it.get_closest_marker(m) for m in MARKERS)]


@pytest.hookimpl(tryfirst=True)  # -m による除外より前に検査する
def pytest_collection_modifyitems(config: Any, items: list[Any]) -> None:
    missing = unmarked(items)
    if missing:
        raise pytest.UsageError(f"tests without a marker ({', '.join(MARKERS)}):\n  " + "\n  ".join(missing))


def _is_local(address: Any) -> bool:
    if not isinstance(address, tuple):
        return True  # AF_UNIX
    host = str(address[0])
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def _no_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def connect(self: socket.socket, address: Any) -> Any:
        if not _is_local(address):
            raise RuntimeError(f"external network access in tests: {address[0]}")
        return real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> Any:
        if not _is_local(address):
            raise RuntimeError(f"external network access in tests: {address[0]}")
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
