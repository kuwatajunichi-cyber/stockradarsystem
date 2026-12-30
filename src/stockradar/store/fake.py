"""メモリ上の Store。テストとローカル試行用。"""
from __future__ import annotations

import builtins
import uuid
from dataclasses import replace
from datetime import date, datetime, timezone
from typing import Any

from stockradar.core.codec import sha256
from stockradar.core.outcome import Outcome
from stockradar.store import rules
from stockradar.store.api import ConflictError, DerivedPart, Generation, MetricSet, StorageError, StoredObject


class FakeStore:
    def __init__(self, metric_set: MetricSet | None = None, now: datetime | None = None):
        self.now = now or datetime(2026, 12, 30, 8, tzinfo=timezone.utc)
        self.objects: dict[str, StoredObject] = {}
        self.blobs: dict[str, bytes] = {}
        self.idem: dict[str, str] = {}
        self.pins: dict[tuple[str, str], datetime] = {}
        self.sets: dict[str, MetricSet] = {}
        if metric_set:
            self.sets[metric_set.id] = metric_set
        self.gens: dict[str, Generation] = {}
        self.gen_idem: dict[str, str] = {}
        self.runs: dict[str, dict[str, Any]] = {}
        self.mirror_state: dict[tuple[str, str], tuple[bool, str]] = {}
        self.writes: list[str] = []
        self.fail_on: set[str] = set()

    def _maybe_fail(self, what: str) -> None:
        if what in self.fail_on:
            raise StorageError(f"injected failure: {what}")

    def get(self, kind: str, slot: str) -> StoredObject | None:
        self._maybe_fail(f"get:{kind}")
        return next((o for o in self.objects.values()
                     if o.kind == kind and o.slot == slot and o.status == "committed"), None)

    def get_by_id(self, object_id: str) -> StoredObject:
        try:
            return self.objects[object_id]
        except KeyError:
            raise StorageError(f"unknown object {object_id}") from None

    def list(self, kind: str, start: str | None = None, end: str | None = None) -> list[StoredObject]:
        return sorted((o for o in self.objects.values() if o.kind == kind and o.status == "committed"
                       and (start is None or o.slot >= start) and (end is None or o.slot <= end)),
                      key=lambda o: o.slot)

    def read(self, obj: StoredObject) -> bytes:
        data = self.blobs.get(obj.key)
        if data is None or sha256(data) != obj.sha256:
            raise StorageError(f"missing or corrupt object {obj.key}")
        return data

    def put(self, kind: str, slot: str, data: bytes, *, meta: dict[str, Any] | None = None,
            expected: str | None = None, idempotency_key: str | None = None, suffix: str = "") -> StoredObject:
        self._maybe_fail(f"put:{kind}")
        if idempotency_key and idempotency_key in self.idem:
            return self.objects[self.idem[idempotency_key]]
        h = sha256(data)
        cur = self.get(kind, slot)
        action = rules.check_put(cur.sha256 if cur else None, h, expected)
        if action == "noop":
            assert cur is not None
            return cur
        oid = str(uuid.uuid4())
        key = rules.object_key(kind, slot, oid, h, suffix)
        if cur:
            self.objects[cur.id] = replace(cur, status="superseded")
        obj = StoredObject(oid, kind, slot, key, h, len(data), "committed", dict(meta or {}), self.now, self.now)
        self.objects[oid] = obj
        self.blobs[key] = data
        if idempotency_key:
            self.idem[idempotency_key] = oid
        self.writes.append(f"{kind}:{slot}")
        return obj

    def pin(self, object_id: str, holder: str, until: datetime) -> None:
        self.pins[(object_id, holder)] = until

    def unpin(self, holder: str) -> None:
        self.pins = {k: v for k, v in self.pins.items() if k[1] != holder}

    def active_set(self) -> MetricSet:
        for s in self.sets.values():
            if s.lifecycle == "active":
                return s
        raise StorageError("no active metric set")

    def metric_set(self, set_id: str) -> MetricSet:
        if set_id not in self.sets:
            raise StorageError(f"unknown metric set {set_id}")
        return self.sets[set_id]

    def generation(self, set_id: str, day: date, profile: str) -> Generation | None:
        return next((g for g in self.gens.values() if g.set_id == set_id and g.trade_date == day
                     and g.profile == profile and g.status == "committed"), None)

    def generations(self, set_id: str, profile: str) -> builtins.list[Generation]:
        return sorted((g for g in self.gens.values() if g.set_id == set_id and g.profile == profile
                       and g.status == "committed"), key=lambda g: g.trade_date)

    def read_part(self, gen: Generation, object_kind: str, benchmark: str | None = None) -> bytes:
        for o in gen.objects:
            if o["object_kind"] == object_kind and o["benchmark"] == benchmark:
                return self.blobs[o["key"]]
        raise StorageError(f"no part {object_kind}")

    def write_generation(self, *, set_id: str, day: date, profile: str, mode: str, parts: builtins.list[DerivedPart],
                         input_fingerprint: str, input_id: str | None, idempotency_key: str,
                         expected_digest: str | None = None) -> Generation:
        self._maybe_fail(f"gen:{profile}")
        if idempotency_key in self.gen_idem:
            return self.gens[self.gen_idem[idempotency_key]]
        cur = self.generation(set_id, day, profile)
        action = rules.check_generation(profile, mode, self.metric_set(set_id).lifecycle, parts,
                                        cur.digest if cur else None, expected_digest)
        if action == "noop":
            assert cur is not None
            return cur
        gid = str(uuid.uuid4())
        objs = []
        for p in parts:
            key = rules.part_key(set_id, day, gid, p)
            self.blobs[key] = p.data
            objs.append({"object_kind": p.object_kind, "benchmark": p.benchmark, "key": key,
                         "sha256": sha256(p.data), "size": len(p.data), "logical_digest": p.logical_digest})
        if cur:
            self.gens[cur.id] = replace(cur, status="superseded")
        gen = Generation(gid, set_id, day, profile, rules.generation_digest(parts), "committed", input_id, tuple(objs))
        self.gens[gid] = gen
        self.gen_idem[idempotency_key] = gid
        self.writes.append(f"{profile}:{day}")
        return gen

    def restore_generation(self, generation_id: str, expected_digest: str) -> Generation:
        old = self.gens[generation_id]
        cur = self.generation(old.set_id, old.trade_date, old.profile)
        if old.status != "superseded" or cur is None or cur.digest != expected_digest:
            raise ConflictError("cannot restore generation")
        self.gens[cur.id] = replace(cur, status="superseded")
        self.gens[old.id] = replace(old, status="committed")
        return self.gens[old.id]

    def start_run(self, workflow: str, github_run_id: int, attempt: int, day: date | None,
                  mode: str, slot_id: str | None) -> str:
        for r in self.runs.values():
            if (r["workflow"], r["github_run_id"], r["attempt"]) == (workflow, github_run_id, attempt):
                return r["id"]
        rid = str(uuid.uuid4())
        self.runs[rid] = {"id": rid, "workflow": workflow, "github_run_id": github_run_id, "attempt": attempt,
                          "run_date": day, "mode": mode, "slot_id": slot_id, "status": "running",
                          "started_at": self.now}
        return rid

    def finish_run(self, run_id: str, outcome: Outcome) -> None:
        self._maybe_fail("finish_run")
        run = self.runs[run_id]
        if run["status"] != "running" and (run["status"], run["reasons"]) != (outcome.status, list(outcome.reasons)):
            raise ConflictError("run already finished")
        run.update(status=outcome.status, reasons=list(outcome.reasons))

    def running_runs(self) -> builtins.list[dict[str, Any]]:
        return [dict(r) for r in self.runs.values() if r["status"] == "running"]

    def record_mirror(self, object_id: str, target: str, ok: bool, detail: str = "") -> None:
        self.mirror_state[(object_id, target)] = (ok, detail)

    def mirrors(self, object_id: str) -> dict[str, bool]:
        return {t: ok for (o, t), (ok, _) in self.mirror_state.items() if o == object_id}

    def failed_mirrors(self) -> builtins.list[dict[str, Any]]:
        return [{"object_id": o, "target": t} for (o, t), (ok, _) in self.mirror_state.items()
                if not ok and self.objects[o].status == "committed"]
