"""共通契約を実 Postgres 上の LedgerStore に適用する。"""
from __future__ import annotations

import pytest

from tests.postgres.store_contract import StoreContract

pytestmark = pytest.mark.postgres_integration


class TestLedgerContract(StoreContract):
    pass
