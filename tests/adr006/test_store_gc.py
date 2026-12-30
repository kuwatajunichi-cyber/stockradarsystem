"""削除計画、照合、容量の単体試験。"""
from __future__ import annotations

import copy
import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest

from stockradar.core import calendar
from stockradar.core.codec import sha256
from stockradar.store import audit, cleanup, gc, lifecycle
from stockradar.store.api import MetricSet
from stockradar.store.backend import MIGRATED, SHRINK, FakeBackend, backend_for
from stockradar.store.blobs import BlobInfo
from stockradar.store.fake import FakeStore
from stockradar.store.gc import Context, Item, plan
from tests.postgres.store_contract import Env, write

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 30, 8, tzinfo=timezone.utc)
CFG = lifecycle.load()
GB = lifecycle.GB


def ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


def item(kind: str = "run_artifact", slot: str = "r/x", status: str = "committed", age: float = 20,
         **kw: Any) -> Item:
    i = kw.pop("id", str(uuid.uuid4()))
    section = kw.pop("section", "generations" if kind in ("web_asof", "snapshot_only") else "objects")
    ended = ago(kw.pop("ended")) if "ended" in kw else None
    return Item(section, i, kind, slot, kw.pop("keys", (f"k/{i}",)), kw.pop("size", 10), status, ago(age),
                ago(age), ended, **kw)


def ids(p: gc.Plan) -> set[str]:
    return {t.item.id for t in p.targets}


def sessions_ago(n: int) -> str:
    d, left = calendar.today_jst(NOW), n
    while left:
        d -= timedelta(days=1)
        left -= calendar.is_session(d)
    return d.isoformat()


def fake() -> tuple[FakeStore, FakeBackend]:
    s = FakeStore(MetricSet("s", "s", "f" * 64, "active"), NOW)
    be = backend_for(s)
    assert isinstance(be, FakeBackend)
    return s, be


# ---------------------------------------------------------------- 保持期間

def test_price_store_keeps_current_plus_three() -> None:  # F38
    cur = item("price_store", "current", age=900)
    old = [item("price_store", "current", "superseded", ended=10 + i) for i in range(5)]
    assert ids(plan([cur, *old], Context(), NOW, CFG)) == {o.id for o in old[3:]}
    young = [item("price_store", "current", "superseded", ended=i) for i in range(5)]
    assert ids(plan(young, Context(), NOW, CFG)) == set()


@pytest.mark.parametrize("kind,grace", [("snapshot_only", 7), ("web_asof", 14), ("published_csv", 14),
                                        ("daily_input", 7), ("run_artifact", 1)])
def test_grace(kind: str, grace: int) -> None:
    keep = item(kind, "2026-12-28", "superseded", ended=grace - 0.1)
    drop = item(kind, "2026-12-28", "superseded", ended=grace + 0.1)
    assert ids(plan([keep, drop], Context(), NOW, CFG)) == {drop.id}


def test_bundle_sessions_and_shrink() -> None:  # F40
    a, b, c, d = (item("web_asof", sessions_ago(n), group="s") for n in (244, 245, 299, 300))
    assert ids(plan([a, b, c, d], Context(), NOW, CFG)) == {d.id}
    p = plan([a, b, c, d], Context(shrink=True), NOW, CFG)
    assert ids(p) == {b.id, c.id, d.id}


def test_retired_set_bundles_only() -> None:
    b, s = item("web_asof", "2026-12-01", group="old"), item("snapshot_only", "2026-12-01", group="old")
    assert ids(plan([b, s], Context(retired={"old": ago(31)}), NOW, CFG)) == {b.id}
    assert ids(plan([b], Context(retired={"old": ago(29)}), NOW, CFG)) == set()


def test_months_and_days() -> None:
    keep, drop = item("published_csv", "2026-09-01"), item("published_csv", "2026-08-31")
    assert ids(plan([keep, drop], Context(), NOW, CFG)) == {drop.id}
    today = date(2026, 12, 30)
    for kind in ("daily_input", "quality", "universe_daily", "legacy_input", "snapshot_only"):
        k = item(kind, (today - timedelta(days=1825)).isoformat())
        d = item(kind, (today - timedelta(days=1826)).isoformat())
        assert ids(plan([k, d], Context(), NOW, CFG)) == {d.id}, kind
    assert ids(plan([item(age=13.9)], Context(), NOW, CFG)) == set()


def test_monthly_keeps_latest_two() -> None:
    ms = [item("monthly", f"2020-0{i}") for i in (1, 2, 3)]
    assert ids(plan(ms, Context(), NOW, CFG)) == {ms[0].id}


def test_orphans_and_pending() -> None:
    o1, o2 = item(status="orphan", ended=6), item(status="orphan", ended=7)
    p = plan([o1, o2, item(status="pending", age=0.5), item(status="pending", age=1.5)], Context(), NOW, CFG)
    assert ids(p) == {o2.id} and p.expire_pending == 1


# ---------------------------------------------------------------- 保護と上限

def test_protections() -> None:
    pinned, running, shared = item(), item(slot="daily-5-1/x"), item(keys=("same",))
    twin = item(keys=("same",), age=1)
    parent = item("daily_input", "2020-01-01")
    child = item("snapshot_only", "2026-12-01", refs=(parent.id,))
    store = [item("price_store", "current", "superseded", ended=10 + i) for i in range(4)]
    user = item("daily_input", "2026-12-28", age=2, soft_refs=(store[3].id,), complete=False)
    ctx = Context(pins=frozenset({pinned.id}), running=frozenset({"daily-5-1"}))
    p = plan([pinned, running, shared, twin, parent, child, *store, user], ctx, NOW, CFG)
    assert ids(p) == set()
    assert p.protected == {"pinned": 1, "running": 1, "shared_key": 1, "referenced": 1, "in_use": 1}
    assert ids(plan([*store, replace(user, complete=True)], ctx, NOW, CFG)) == {store[3].id}


def test_children_before_parents() -> None:
    parent = item("daily_input", "2021-12-01", id="a")
    child = item("snapshot_only", "2021-12-01", id="z", refs=("a",))
    assert [t.item.id for t in plan([parent, child], Context(), NOW, CFG).targets] == ["z", "a"]


def test_running_context() -> None:
    c = Context.of({"running": [{"id": "u", "workflow": "daily.yml", "github_run_id": 5, "attempt": 2,
                                 "started_at": ago(1).isoformat()},
                                {"id": "stale", "started_at": ago(3).isoformat()}]}, NOW, CFG)
    assert "daily-5-2" in c.running and "stale" not in c.running


def test_limits() -> None:
    many = [item("quality", "2021-12-20") for _ in range(31)]
    p = plan(many, Context(), NOW, CFG)
    assert p.violations and not p.targets
    assert plan([item(size=4 * GB)], Context(), NOW, CFG).violations
    c = copy.deepcopy(CFG)
    c["gc"]["backlog_ceiling"] = 2
    assert plan([item(status="orphan", ended=9) for _ in range(3)], Context(), NOW, c).violations


def test_backlog_drains_in_batches() -> None:
    items = [item(status="orphan", ended=9 + i / 100) for i in range(200)]
    p = plan(items, Context(), NOW, CFG)
    assert len(p.targets) == 150 and p.backlog == 50 and items[-1].id in ids(p)
    # 長く放置された失効分も分割して消す
    p = plan([item("quality", "2020-01-01") for _ in range(40)], Context(), NOW, CFG)
    assert not p.violations and len(p.targets) == 40


def test_legacy_gate() -> None:  # X19
    pub = item("publish_status", "2026-07-01", "legacy", section="legacy", keys=("published/0011_work/a",))
    run = item("artifact_index", "", "legacy", section="legacy", age=100, keys=("runs/daily/a",))
    cache = item("cache_index", "", "legacy", section="legacy", age=100, keys=("cache/ohlc-store-zip-v2/a",))
    snap = item("snapshot_only", "2026-08-01", "superseded", ended=30, legacy=True)
    p = plan([pub, run, cache, snap], Context(), NOW, CFG)
    assert not p.targets and p.protected == {"legacy_gate": 3}
    assert ids(plan([pub, run, cache, snap], Context(migrated=True), NOW, CFG)) == {pub.id, run.id, snap.id}


def test_unknown_slot_is_reported() -> None:
    assert plan([item("quality", "weird", id="w")], Context(), NOW, CFG).unknown == ["w"]


# ---------------------------------------------------------------- 実行

def test_run_gc_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    s, be = fake()
    o = s.put("run_artifact", "r/x", b"1")
    t = NOW + timedelta(days=15)
    assert gc.run_gc(s, t, dry_run=None).reasons == ("invalid_request",)  # type: ignore[arg-type]
    assert gc.run_gc(s, t.replace(tzinfo=None), dry_run=True).failed
    assert gc.run_gc(s, t, dry_run=True).detail["planned"] == 1 and o.key in s.blobs
    monkeypatch.setattr(gc, "flag", lambda _: "dry_run")
    assert gc.run_gc(s, t, dry_run=False).detail["dry_run"] is True and o.key in s.blobs
    monkeypatch.setattr(gc, "flag", lambda _: "apply")
    out = gc.run_gc(s, t, dry_run=False)
    assert out.detail["purged"] == 1 and o.key not in s.blobs and be.pruned[0]["download_grants"] == 400


def test_run_gc_limit_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gc, "flag", lambda _: "apply")
    s, be = fake()
    for i in range(4):
        s.put("monthly_candidate", f"2026-0{i + 1}", b"x")
    assert gc.run_gc(s, NOW + timedelta(days=91), dry_run=False).reasons == ("gc_limit_exceeded",)
    assert len(s.blobs) == 4 and not be.runs


def test_run_gc_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gc, "flag", lambda _: "apply")
    s, be = fake()
    a, b = s.put("run_artifact", "r/a", b"1"), s.put("run_artifact", "r/b", b"1")
    t = NOW + timedelta(days=15)
    be.blobs.fail_delete = {a.key, b.key}  # type: ignore[attr-defined]
    assert gc.run_gc(s, t, dry_run=False).reasons == ("maintenance_task_failed",)
    be.blobs.fail_delete = {a.key}  # type: ignore[attr-defined]
    assert gc.run_gc(s, t, dry_run=False).reasons == ("gc_partial_failure",)
    assert s.objects[a.id].status == "purging"
    be.blobs.fail_delete = set()  # type: ignore[attr-defined]
    assert gc.run_gc(s, t, dry_run=False).status == "success" and not s.blobs


def test_run_gc_on_fake_generations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gc, "flag", lambda _: "apply")
    s, be = fake()
    env = Env(s, "s", "", "")
    g1 = write(env)
    write(env, "b", mode="reconcile", expected=g1.digest)
    be.add_legacy("artifact_index", "1", ["runs/daily/a"], created_at=ago(30))
    be.set_marker(MIGRATED, {})
    out = gc.run_gc(s, NOW + timedelta(days=8), dry_run=False)
    assert out.detail["purged"] == 2 and s.gens[g1.id].status == "purged"


def test_shrink_from_measured_capacity() -> None:
    s, be = fake()
    write(Env(s, "s", "", ""), profile="web_asof", day=date.fromisoformat(sessions_ago(260)))
    be.extra_indexed = 9 * GB
    assert gc.run_gc(s, NOW, dry_run=True).detail["planned"] == 0
    audit.check_capacity(s, NOW, dry_run=True)
    be.record_audit(NOW, 9 * GB, 0, 1, {})
    assert gc.run_gc(s, NOW, dry_run=True).detail["by_kind"] == {"web_asof:shrink": 1}


# ---------------------------------------------------------------- 照合と容量

def test_compare() -> None:
    idx = [["1", "quality/daily/a", 3, "committed", "managed"], ["2", "quality/daily/b", 3, "committed", "managed"],
           ["3", "quality/daily/c", 3, "orphan", "managed"], ["4", "quality/daily/d", 3, "committed", "managed"],
           ["artifact_index:5", ["runs/daily/e", "runs/daily/f"], 9, "legacy", "legacy"]]
    blobs = [BlobInfo("quality/daily/a", 3), BlobInfo("quality/daily/d", 4), BlobInfo("011_work/m", 5),
             BlobInfo("derived-series/x", 6), BlobInfo("what/x", 7)]
    r = audit.compare(idx, blobs, [BlobInfo("root", 1)])
    assert (r.missing, r.size_mismatch, r.unowned, r.unregistered, r.outside) == (
        ["quality/daily/b"], ["quality/daily/d"], ["derived-series/x"], ["what/x"], ["root"])
    assert r.total_bytes == 26 and r.unindexed_bytes == 19 and r.legacy_missing == 1
    assert r.legacy_actual == {"artifact_index:5": 0}


def test_run_audit_never_deletes() -> None:
    s, be = fake()
    o = s.put("quality", "2026-12-28", b"1")
    assert audit.run_audit(s, NOW, dry_run=True).status == "success" and not be.audits
    s.blobs["derived-series/x"] = b"2"
    del s.blobs[o.key]
    assert set(audit.run_audit(s, NOW).reasons) == {"audit_mismatch", "audit_unowned"}
    assert "derived-series/x" in s.blobs and len(be.audits) == 1
    be.blobs.fail_list = True  # type: ignore[attr-defined]
    assert audit.run_audit(s, NOW).reasons == ("storage_error",)


def test_capacity_thresholds() -> None:  # F37
    s, be = fake()
    be.extra_indexed = 7 * GB
    assert audit.check_capacity(s, NOW).status == "success"
    assert audit.capacity_headroom(s, now=NOW) == GB
    be.old_caches_pending = True
    assert audit.capacity_headroom(s, now=NOW) == 2 * GB
    be.old_caches_pending = False
    be.extra_indexed = 8 * GB
    out = audit.check_capacity(s, NOW)
    assert out.reasons == ("storage_capacity_warning",) and out.detail["level"] == "warning"
    assert audit.capacity_headroom(s, now=NOW) == 0
    be.extra_indexed = 9 * GB
    assert audit.check_capacity(s, NOW, dry_run=True).detail["bundle_shrink"] and SHRINK not in be.markers
    assert audit.check_capacity(s, NOW).detail["level"] == "critical" and SHRINK in be.markers
    be.extra_indexed = int(8.5 * GB)
    assert audit.check_capacity(s, NOW).detail["bundle_shrink"] is True
    be.extra_indexed = 7 * GB
    assert audit.check_capacity(s, NOW).detail["bundle_shrink"] is False and SHRINK not in be.markers


def test_stale_audit_is_refreshed() -> None:
    s, be = fake()
    be.record_audit(ago(11), 100, 100, 1, {})
    assert audit.check_capacity(s, NOW).detail["used_bytes"] == 0 and len(be.audits) == 2


# ---------------------------------------------------------------- 一回限りの削除

def test_manifest_tamper(tmp_path: Any) -> None:
    m = {"version": 1, "scope": "old_caches", "rows": []}
    p = tmp_path / "m.json"
    p.write_bytes(cleanup.manifest_bytes(m))
    assert cleanup.load_manifest(p) == (m, sha256(p.read_bytes()))
    p.write_bytes(p.read_bytes() + b" ")
    with pytest.raises(Exception, match="modified"):
        cleanup.load_manifest(p)
    assert cleanup.main(["apply", str(p)]) == 1
