"""実 Postgres テストの共通 fixture。STOCKRADAR_TEST_PG_DSN が無ければ飛ばす。"""
from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from tests.postgres.harness import ENV_DSN, TempCluster, TempDatabase, dsn_from_env


def pytest_collection_modifyitems(config: Any, items: list[Any]) -> None:
    if dsn_from_env():
        return
    skip = pytest.mark.skip(reason=f"{ENV_DSN} is not set")
    for it in items:
        if "postgres_integration" in it.keywords:
            it.add_marker(skip)


@pytest.fixture(scope="session")
def pg_cluster() -> Iterator[TempCluster]:
    dsn = dsn_from_env()
    if not dsn:
        pytest.skip(f"{ENV_DSN} is not set")
    with TempCluster(dsn) as c:
        yield c


@pytest.fixture
def pg_db(pg_cluster: TempCluster) -> Iterator[TempDatabase]:
    db = pg_cluster.create_database()
    yield db
    db.drop()


@pytest.fixture
def pg(pg_db: TempDatabase) -> Iterator[Any]:
    """所有者権限の autocommit 接続。"""
    with pg_db.connect() as conn:
        yield conn


@pytest.fixture
def ledger(pg_db: TempDatabase) -> Iterator[Any]:
    from tests.postgres.seed import open_ledger

    store = open_ledger(pg_db)
    yield store
    store.close()


@pytest.fixture
def env(pg: Any, ledger: Any) -> Any:
    from tests.postgres.seed import seed_env

    return seed_env(pg, ledger)
