"""共通契約を FakeStore に適用する。"""
from __future__ import annotations

import pytest

from stockradar.store.api import MetricSet
from stockradar.store.fake import FakeStore
from tests.postgres.store_contract import Env, StoreContract

pytestmark = pytest.mark.unit


@pytest.fixture
def env() -> Env:
    s = FakeStore()
    for life in ("active", "shadow", "retired"):
        s.sets[life] = MetricSet(life, f"set-{life}", "f" * 64, life)
    return Env(s, "active", "shadow", "retired")


class TestFakeContract(StoreContract):
    pass
