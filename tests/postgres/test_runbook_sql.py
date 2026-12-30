"""手順書の SQL と指標セット登録 SQL を実スキーマで実行する（F29）。"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from stockradar.core.codec import gz
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.engine.api import all_catalogs, resolve_catalog
from stockradar.metrics.seed_catalog import build_metric_set_seed_payload
from stockradar.ops import slots
from stockradar.pipeline import catalog_sql
from stockradar.store import audit, gc
from tests.fixtures.adr006.engine import synth
from tests.postgres.harness import REPO_ROOT
from tests.postgres.seed import one
from tests.postgres.store_contract import DAY, write

pytestmark = pytest.mark.postgres_integration

SQL = REPO_ROOT / "docs" / "operations" / "sql"
WRITERS = {"activate_metric_set", "restore_preferences", "web_rollback_grants", "web_restore_grants"}
READERS = {"recent_runs", "problem_slots", "success_rate", "day_status", "restorable_bundles", "failed_mirrors",
           "write_failures", "storage_usage", "storage_history", "metric_sets", "preferences_history"}


def sql(name: str, **params) -> str:
    text = (SQL / f"{name}.sql").read_text(encoding="utf-8")
    for k, v in params.items():
        text = text.replace(f"<{k}>", str(v))
    assert not re.search(r"'<\w+>'", text), name
    return text


def rows(pg, name: str, **params) -> list[dict]:
    cur = pg.execute(sql(name, **params))
    cols = [c.name for c in cur.description]
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def bag(code: str) -> str:
    return json.dumps({"favorites": {"lists": [{"id": "l1", "name": "A", "hue": 0, "codes": [code]}]}})


def commit_prefs(pg, user, rev, code):
    return one(pg, "SELECT commit_user_preferences(%s, %s, %s, %s::jsonb)", user, rev, uuid.uuid4(), bag(code))


def new_user(pg):
    user = one(pg, "INSERT INTO auth.users DEFAULT VALUES RETURNING id")
    commit_prefs(pg, user, 0, "1301")
    commit_prefs(pg, user, 1, "7203")
    return user


def test_every_file_is_covered():
    assert {p.stem for p in SQL.glob("*.sql")} == READERS | WRITERS


def test_readers(pg, env):
    s = env.store
    now = datetime.now(timezone.utc)
    inp = s.put("daily_input", str(DAY), gz(b"a\n1\n"))
    pub = s.put("published_csv", str(DAY), b"a\n1\n", meta={"input_id": inp.id})
    s.record_mirror(pub.id, "drive", False, "boom")
    write(env, input_id=inp.id)
    old = write(env, profile="web_asof", input_id=inp.id)
    cur = write(env, "b", profile="web_asof", mode="reconcile", expected=old.digest, input_id=inp.id)
    run = s.start_run("daily.yml", 1, 1, DAY, "normal", None)
    s.finish_run(run, Outcome.of(["mirror_drive_failed"]))
    slots.sync_slots(s, now)
    audit.run_audit(s, now)
    gc.run_gc(s, now, dry_run=False)

    def down(*a, **k):
        raise OSError("down")

    s.blobs.put = down
    with pytest.raises((OSError, PipelineError)):
        s.put("published_xlsx", str(DAY), b"x")
    user = new_user(pg)

    params = {"day": DAY, "user_id": user}
    got = {}
    for name in sorted(READERS):
        pg.execute("SET default_transaction_read_only = on")
        got[name] = rows(pg, name, **params)
        pg.execute("SET default_transaction_read_only = off")
    for name in READERS - {"problem_slots"}:  # 予定枠は切替日の設定に依存する
        assert got[name], name
    assert {r["item"]: r["digest"] for r in got["day_status"]}["web_asof"] == cur.digest
    assert [(str(r["id"]), r["current_digest"]) for r in got["restorable_bundles"]] == [(old.id, cur.digest)]
    assert got["failed_mirrors"][0]["target"] == "drive"


def test_catalog_sql_registers_every_catalog(pg):
    for cat in all_catalogs():
        text = catalog_sql.seed_sql(cat)
        pg.execute(text)
        pg.execute(text)  # 再実行は何も変えない
        sid, life = pg.execute("SELECT id, lifecycle_status FROM metric_set_versions WHERE set_fingerprint = %s",
                               (cat.fingerprint,)).fetchone()
        assert life == "shadow"
        keys = [r[0] for r in pg.execute(
            "SELECT v.metric_key FROM metric_set_members m JOIN metric_versions v ON v.id = m.metric_version_id "
            "WHERE m.metric_set_version_id = %s ORDER BY m.ordinal", (sid,))]
        assert keys == list(cat.metric_keys)
    assert one(pg, "SELECT metric_set_version_id FROM active_metric_set") is None

    payload = build_metric_set_seed_payload(resolve_catalog(synth.V11).spec)
    payload["set_fingerprint"] = "ab" * 32
    with pytest.raises(psycopg.Error, match="another fingerprint"):
        pg.execute(catalog_sql.render(payload))
    pg.execute("ROLLBACK")


def test_activate_metric_set(pg, env):
    write(env)
    text = sql("activate_metric_set", current_set_id=env.active, new_set_id=env.shadow)
    with pytest.raises(psycopg.Error, match="no snapshot"):
        pg.execute(text)
    write(env, set_id=env.shadow, mode="backfill")
    run = env.store.start_run("daily.yml", 1, 1, DAY, "normal", None)
    with pytest.raises(psycopg.Error, match="in progress"):
        pg.execute(text)
    env.store.finish_run(run, Outcome.of())
    with pytest.raises(psycopg.Error, match="active set is"):
        pg.execute(sql("activate_metric_set", current_set_id=env.retired, new_set_id=env.shadow))
    pg.execute(text)
    pg.execute(text)
    assert env.store.active_set().id == env.shadow
    assert env.store.metric_set(env.active).lifecycle == "retired"

    write(env, set_id=env.shadow, day=DAY + timedelta(days=1))
    back = sql("activate_metric_set", current_set_id=env.shadow, new_set_id=env.active)
    pg.execute(back.replace("boolean := true", "boolean := false"))
    assert env.store.active_set().id == env.active


def test_restore_preferences_and_grants(pg):
    user = new_user(pg)
    hist = rows(pg, "preferences_history", user_id=user)[0]["id"]
    with pytest.raises(psycopg.Error, match="conflict"):
        pg.execute(sql("restore_preferences", user_id=user, history_id=hist, expected_revision=1))
    pg.execute(sql("restore_preferences", user_id=user, history_id=hist, expected_revision=2))
    assert one(pg, "SELECT bag->'favorites'->'codes' FROM user_preferences") == ["1301"]

    q = "SELECT has_table_privilege('service_role', 'public.user_preferences', 'UPDATE')"
    assert one(pg, q) is False
    pg.execute(sql("web_rollback_grants"))
    assert one(pg, q) is True
    pg.execute(sql("web_restore_grants"))
    assert one(pg, q) is False
