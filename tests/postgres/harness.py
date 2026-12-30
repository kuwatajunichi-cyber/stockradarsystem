"""実 Postgres 用のテスト基盤。

STOCKRADAR_TEST_PG_DSN が指すローカル（または CI のサービス）Postgres に使い捨ての
データベースを作り、Supabase のロールと auth スキーマの代替を用意して、
supabase/migrations/*.sql を番号順にすべて適用する。

使い方（他領域のテストからも利用できる）::

    from tests.postgres.harness import TempCluster
    with TempCluster(dsn) as cluster:
        db = cluster.create_database()
        with db.connect() as conn: ...
"""
from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

ENV_DSN = "STOCKRADAR_TEST_PG_DSN"
REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = REPO_ROOT / "supabase" / "migrations"

# 本番を誤って使わないよう、接続先はローカルと CI のサービス名に限る。
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1", "postgres"}

ROLES_SQL = """
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN CREATE ROLE anon NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
    CREATE ROLE service_role NOLOGIN BYPASSRLS;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticator') THEN
    CREATE ROLE authenticator NOLOGIN NOINHERIT;
  END IF;
END $$;
"""

BOOTSTRAP_SQL = """
GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
-- Supabase の既定権限を再現する（剥奪漏れを検出するため）。
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON FUNCTIONS TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO anon, authenticated, service_role;

CREATE SCHEMA IF NOT EXISTS extensions;
GRANT USAGE ON SCHEMA extensions TO anon, authenticated, service_role;

CREATE SCHEMA IF NOT EXISTS auth;
GRANT USAGE ON SCHEMA auth TO anon, authenticated, service_role;
CREATE TABLE IF NOT EXISTS auth.users (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  email text,
  raw_app_meta_data jsonb DEFAULT '{}'::jsonb,
  raw_user_meta_data jsonb DEFAULT '{}'::jsonb,
  created_at timestamptz DEFAULT now(),
  updated_at timestamptz DEFAULT now(),
  last_sign_in_at timestamptz,
  banned_until timestamptz,
  deleted_at timestamptz
);
GRANT SELECT ON auth.users TO service_role;
CREATE OR REPLACE FUNCTION auth.jwt() RETURNS jsonb LANGUAGE sql STABLE AS $$
  SELECT coalesce(nullif(current_setting('request.jwt.claims', true), ''), '{}')::jsonb
$$;
CREATE OR REPLACE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE AS $$
  SELECT nullif(auth.jwt() ->> 'sub', '')::uuid
$$;
CREATE OR REPLACE FUNCTION auth.role() RETURNS text LANGUAGE sql STABLE AS $$
  SELECT auth.jwt() ->> 'role'
$$;
"""


def dsn_from_env() -> str | None:
    return os.environ.get(ENV_DSN, "").strip() or None


def migration_files(directory: Path = MIGRATIONS) -> list[Path]:
    files = sorted(directory.glob("*.sql"), key=lambda p: p.name)
    if not files:
        raise RuntimeError(f"no migrations in {directory}")
    return files


# 空の DB にはそのまま適用できない旧 migration の補正。旧ファイルは書き換えない。
# 009 は pg_get_constraintdef が 'ANY (ARRAY[...])' を返すため既存制約を落とせず、同名の追加で失敗する。
LEGACY_FIXUPS = {
    "009_phase45_manifest_kinds_and_commit.sql":
        "ALTER TABLE public.derived_object_index DROP CONSTRAINT IF EXISTS derived_object_index_object_kind_check;",
}


def apply_migrations(conn: Any, files: list[Path], before: Callable[[Path, Any], None] | None = None) -> None:
    """autocommit 接続で順に適用する。各ファイルは自前の BEGIN/COMMIT を持ちうる。"""
    for f in files:
        if before:
            before(f, conn)
        if f.name in LEGACY_FIXUPS:
            conn.execute(LEGACY_FIXUPS[f.name])
        try:
            conn.execute(f.read_text(encoding="utf-8"))
        except Exception as exc:
            raise RuntimeError(f"migration {f.name} failed: {exc}") from exc


class TempDatabase:
    def __init__(self, cluster: "TempCluster", name: str):
        self.cluster = cluster
        self.name = name
        self.dsn = cluster.dsn_for(name)

    def connect(self) -> Any:
        import psycopg

        return psycopg.connect(self.dsn, autocommit=True)

    def drop(self) -> None:
        self.cluster.drop(self.name)


class TempCluster:
    """全 migration 適用済みの雛形 DB を 1 つ作り、テストごとに複製する。"""

    def __init__(self, dsn: str):
        import psycopg
        from psycopg.conninfo import conninfo_to_dict

        info = conninfo_to_dict(dsn)
        host = str(info.get("host") or "localhost")
        if host not in ALLOWED_HOSTS and not host.startswith("/"):
            raise RuntimeError(f"{ENV_DSN} must point to a local test server")
        self.dsn = dsn
        self._admin = psycopg.connect(dsn, autocommit=True)
        self._created: list[str] = []
        self._template: str | None = None
        self._admin.execute("SELECT pg_advisory_lock(6006006)")
        try:
            self._admin.execute(ROLES_SQL)
        finally:
            self._admin.execute("SELECT pg_advisory_unlock(6006006)")

    def dsn_for(self, name: str) -> str:
        from psycopg.conninfo import make_conninfo

        return make_conninfo(self.dsn, dbname=name)

    def _create(self, template: str | None = None) -> TempDatabase:
        name = f"sr_test_{uuid.uuid4().hex[:16]}"
        self._admin.execute(f'CREATE DATABASE "{name}"' + (f' TEMPLATE "{template}"' if template else ""))
        self._created.append(name)
        return TempDatabase(self, name)

    def create_fresh(self, files: list[Path] | None = None,
                     before: Callable[[Path, Any], None] | None = None) -> TempDatabase:
        """雛形を使わずに作る。before で特定 migration の直前にデータを入れられる。"""
        db = self._create()
        with db.connect() as conn:
            conn.execute(BOOTSTRAP_SQL)
            apply_migrations(conn, migration_files() if files is None else files, before)
        return db

    def create_database(self) -> TempDatabase:
        if self._template is None:
            self._template = self.create_fresh().name
        return self._create(self._template)

    def drop(self, name: str) -> None:
        self._admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        if name in self._created:
            self._created.remove(name)

    def close(self) -> None:
        for name in list(self._created):
            self.drop(name)
        self._admin.close()

    def __enter__(self) -> "TempCluster":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
