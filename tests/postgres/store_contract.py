"""FakeStore と LedgerStore に共通の契約テスト。

継承側が fixture `env`（store, active, shadow, retired を持つ）を用意する。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest

from stockradar.core.codec import gz, sha256
from stockradar.core.outcome import Outcome
from stockradar.store import rules
from stockradar.store.api import ConflictError, DerivedPart, StorageError

DAY = date(2026, 12, 28)
FP = sha256(b"input")


@dataclass
class Env:
    store: Any
    active: str
    shadow: str
    retired: str


def parts(profile: str = "snapshot_only", seed: str = "a") -> list[DerivedPart]:
    return [DerivedPart(k, f"{seed}:{k}:{b}".encode(), sha256(f"L{seed}{k}{b}".encode()), "application/json", b)
            for k, b in sorted(rules.PROFILE_PARTS[profile], key=lambda x: (x[0], x[1] or ""))]


def write(env: Env, seed: str = "a", *, profile: str = "snapshot_only", mode: str = "normal",
          set_id: str | None = None, day: date = DAY, expected: str | None = None, idem: str | None = None,
          input_id: str | None = None, ps: list[DerivedPart] | None = None) -> Any:
    return env.store.write_generation(
        set_id=set_id or env.active, day=day, profile=profile, mode=mode,
        parts=ps if ps is not None else parts(profile if profile in rules.PROFILE_PARTS else "snapshot_only", seed),
        input_fingerprint=FP, input_id=input_id, idempotency_key=idem or str(uuid.uuid4()), expected_digest=expected)


class StoreContract:
    # ---- 台帳
    def test_put_get_read(self, env: Env) -> None:
        s = env.store
        assert s.get("daily_input", "2026-12-28") is None
        data = gz(b"a,b\n1,2\n")
        o = s.put("daily_input", "2026-12-28", data, meta={"rows": 1, "nested": {"x": [1, None]}})
        assert (o.kind, o.slot, o.status, o.sha256, o.size) == ("daily_input", "2026-12-28", "committed",
                                                                sha256(data), len(data))
        assert o.key.startswith("derived-inputs/daily/2026-12-28/") and o.key.endswith(".csv.gz")
        assert o.created_at.tzinfo is not None and o.committed_at is not None
        assert s.get("daily_input", "2026-12-28") == o == s.get_by_id(o.id)
        assert s.read(o) == data

    def test_unknown_object(self, env: Env) -> None:
        with pytest.raises(StorageError):
            env.store.get_by_id(str(uuid.uuid4()))

    def test_invalid_kind_and_slot(self, env: Env) -> None:
        with pytest.raises(ValueError):
            env.store.put("nope", "x", b"1")
        with pytest.raises(ValueError):
            env.store.put("quality", "../x", b"1")

    def test_create_only_and_noop(self, env: Env) -> None:
        o = env.store.put("quality", "2026-12-28", b"one")
        assert env.store.put("quality", "2026-12-28", b"one").id == o.id
        with pytest.raises(ConflictError):
            env.store.put("quality", "2026-12-28", b"two")
        assert env.store.get("quality", "2026-12-28").id == o.id

    def test_replace_with_expected(self, env: Env) -> None:
        s = env.store
        with pytest.raises(ConflictError):
            s.put("price_store", "current", b"v1", expected=sha256(b"zz"))
        a = s.put("price_store", "current", b"v1")
        with pytest.raises(ConflictError):
            s.put("price_store", "current", b"v2", expected=sha256(b"zz"))
        b = s.put("price_store", "current", b"v2", expected=a.sha256)
        assert s.get("price_store", "current").id == b.id
        assert s.get_by_id(a.id).status == "superseded"
        assert s.read(a) == b"v1"
        # 応答を失った置換の再送
        assert s.put("price_store", "current", b"v2", expected=a.sha256).id == b.id
        # 過去と同じ内容へ戻せる
        c = s.put("price_store", "current", b"v1", expected=b.sha256)
        assert c.id != a.id and [o.id for o in s.list("price_store")] == [c.id]

    def test_idempotency_key(self, env: Env) -> None:
        a = env.store.put("quality", "2026-12-28", b"one", idempotency_key="k1")
        assert env.store.put("quality", "2026-12-28", b"other", idempotency_key="k1").id == a.id

    def test_list_range_and_suffix(self, env: Env) -> None:
        s = env.store
        for d in ("2026-12-03", "2026-12-01", "2026-12-02"):
            s.put("quality", d, d.encode())
        assert [o.slot for o in s.list("quality")] == ["2026-12-01", "2026-12-02", "2026-12-03"]
        assert [o.slot for o in s.list("quality", "2026-12-02", "2026-12-03")] == ["2026-12-02", "2026-12-03"]
        assert s.put("run_artifact", "r/x", b"1", suffix=".zip").key.endswith(".zip")

    def test_pin(self, env: Env) -> None:
        o = env.store.put("price_store", "current", b"v1")
        env.store.pin(o.id, "h", datetime.now(timezone.utc) + timedelta(days=1))
        env.store.pin(o.id, "h", datetime.now(timezone.utc) + timedelta(days=2))
        env.store.unpin("h")
        env.store.unpin("h")

    # ---- 派生
    def test_sets(self, env: Env) -> None:
        assert env.store.active_set().id == env.active
        assert env.store.metric_set(env.shadow).lifecycle == "shadow"
        with pytest.raises(StorageError):
            env.store.metric_set(str(uuid.uuid4()))

    @pytest.mark.parametrize("profile,n", [("snapshot_only", 2), ("web_asof", 3)])
    def test_write_generation(self, env: Env, profile: str, n: int) -> None:
        inp = env.store.put("daily_input", DAY.isoformat(), gz(b"x"))
        g = write(env, profile=profile, input_id=inp.id)
        assert g.status == "committed" and g.digest == rules.generation_digest(parts(profile))
        assert g.input_id == inp.id and len(g.objects) == n and g.trade_date == DAY
        assert set(g.objects[0]) == {"object_kind", "benchmark", "key", "sha256", "size", "logical_digest"}
        assert env.store.generation(env.active, DAY, profile) == g
        assert env.store.generations(env.active, profile) == [g]
        p = parts(profile)[0]
        assert env.store.read_part(g, p.object_kind, p.benchmark) == p.data
        with pytest.raises(StorageError):
            env.store.read_part(g, "nothing")

    def test_generation_noop_conflict_idem(self, env: Env) -> None:
        g = write(env, idem="g1")
        assert write(env).id == g.id
        assert write(env, "b", idem="g1").id == g.id
        with pytest.raises(ConflictError):
            write(env, "b")

    def test_reconcile_and_restore(self, env: Env) -> None:
        g1 = write(env, profile="web_asof")
        with pytest.raises(ConflictError):
            write(env, "b", profile="web_asof", mode="reconcile")
        with pytest.raises(ConflictError):
            write(env, "b", profile="web_asof", expected=g1.digest)
        with pytest.raises(ConflictError):
            write(env, "b", profile="web_asof", mode="reconcile", expected=sha256(b"no"))
        g2 = write(env, "b", profile="web_asof", mode="reconcile", expected=g1.digest)
        assert env.store.generation(env.active, DAY, "web_asof").id == g2.id
        with pytest.raises(ConflictError):
            env.store.restore_generation(g1.id, g1.digest)
        r = env.store.restore_generation(g1.id, g2.digest)
        assert r.id == g1.id and r.status == "committed"
        assert [g.id for g in env.store.generations(env.active, "web_asof")] == [g1.id]
        with pytest.raises(ConflictError):
            env.store.restore_generation(g1.id, r.digest)

    @pytest.mark.parametrize("profile,mode,which", [
        ("snapshot_only", "normal", "retired"), ("snapshot_only", "normal", "shadow"),
        ("snapshot_only", "backfill", "active"), ("snapshot_only", "backfill", "retired"),
        ("snapshot_only", "replay", "active"), ("snapshot_only", "series_seed", "active"),
        ("web_asof", "backfill", "shadow"), ("web_asof", "replay", "active"),
        ("snapshot_series_latest", "normal", "active")])
    def test_policy_rejects(self, env: Env, profile: str, mode: str, which: str) -> None:
        with pytest.raises(ConflictError):
            write(env, profile=profile, mode=mode, set_id=getattr(env, which))

    def test_backfill_and_parts(self, env: Env) -> None:
        assert write(env, mode="backfill", set_id=env.shadow).status == "committed"
        with pytest.raises(ConflictError):
            write(env, ps=parts()[:1])
        with pytest.raises(ConflictError):
            write(env, ps=[*parts(), DerivedPart("series", b"s", FP, "x")])

    def test_generations_order(self, env: Env) -> None:
        days = [DAY - timedelta(days=i) for i in (1, 3, 2)]
        for d in days:
            write(env, day=d)
        assert [g.trade_date for g in env.store.generations(env.active, "snapshot_only")] == sorted(days)

    # ---- 実行
    def test_runs(self, env: Env) -> None:
        s = env.store
        r = s.start_run("daily.yml", 10, 1, DAY, "normal", "daily:2026-12-28")
        (row,) = s.running_runs()
        assert (row["id"], row["workflow"], row["github_run_id"], row["attempt"], row["run_date"], row["mode"],
                row["slot_id"], row["status"]) == (r, "daily.yml", 10, 1, DAY, "normal", "daily:2026-12-28", "running")
        assert row["started_at"].tzinfo is not None
        out = Outcome.of(["gc_backlog"], n=1)
        s.finish_run(r, out)
        s.finish_run(r, out)
        assert s.running_runs() == []
        with pytest.raises(ConflictError):
            s.finish_run(r, Outcome.of())
        assert s.start_run("daily.yml", 10, 2, None, "replay", None) != r

    # ---- ミラー
    def test_mirrors(self, env: Env) -> None:
        s = env.store
        o = s.put("published_csv", "2026-12-28", b"a")
        s.record_mirror(o.id, "r2", True)
        s.record_mirror(o.id, "drive", False, "boom")
        assert s.mirrors(o.id) == {"r2": True, "drive": False}
        assert s.failed_mirrors() == [{"object_id": o.id, "target": "drive"}]
        s.record_mirror(o.id, "drive", True)
        assert s.failed_mirrors() == []
        s.record_mirror(o.id, "drive", False)
        s.put("published_csv", "2026-12-28", b"b", expected=o.sha256)
        assert s.failed_mirrors() == []
