"""予定枠 RPC のメモリ実装。040_adr006_scheduled_slots.sql と同じ意味を持つ。"""
from __future__ import annotations

import copy
import re
import threading
from datetime import datetime, timedelta
from typing import Any

from stockradar.ops.common import iso, now_utc, utc
from stockradar.store.api import ConflictError, StorageError

_TIMES = ("scheduled_at", "deadline_at", "claimed_at", "lease_expires_at", "finished_at", "missed_at")


def _out(row: dict[str, Any]) -> dict[str, Any]:
    res = {k: copy.deepcopy(v) for k, v in row.items() if k not in ("lease_seconds", "missed_reported_at")}
    for k in _TIMES:
        res[k] = iso(row[k]) if row[k] is not None else None
    return res


class MemorySlotStore:
    """store.rpc(name, **params) を提供する。"""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        self._lock = threading.RLock()

    def rpc(self, name: str, **params: Any) -> Any:
        table: dict[str, Any] = {"ops_claim_slot": self._claim, "ops_finish_slot": self._finish,
              "ops_mark_missed": self._mark_missed, "ops_list_slots": self._list}
        fn = table.get(name)
        if fn is None:
            raise StorageError(f"unknown rpc {name}")
        with self._lock:
            self.calls.append(name)
            snapshot = copy.deepcopy(self.rows)
            try:
                return fn(**params)
            except Exception:
                self.rows = snapshot
                raise

    def _register(self, slots: Any, now: datetime) -> None:
        if not isinstance(slots, list) or len(slots) > 2000:
            raise StorageError("invalid slots")
        for e in slots:
            if e["slot_id"] in self.rows:
                continue
            start, end = utc(e["scheduled_at"]), utc(e["deadline_at"])
            if e["slot_id"] != f"{e['job']}:{e['target_date']}" or end <= start or int(e["lease_seconds"]) <= 0:
                raise StorageError("invalid slot")
            self.rows[e["slot_id"]] = {
                "slot_id": e["slot_id"], "job": e["job"], "workflow": e["workflow"],
                "target_date": e["target_date"], "scheduled_at": start, "deadline_at": end,
                "lease_seconds": int(e["lease_seconds"]), "status": "due", "attempt_no": 0,
                "github_run_id": None, "mode": None, "claimed_at": None, "lease_expires_at": None,
                "finished_at": None, "reason_codes": [], "missed_at": None, "missed_reported_at": None,
                "history": [],
            }

    def _expire(self, now: datetime) -> None:
        for r in self.rows.values():
            if r["deadline_at"] > now:
                continue
            if r["status"] == "claimed" and r["lease_expires_at"] <= now:
                r["reason_codes"] = ["slot_missed", "stale_run"]
                r["finished_at"] = now
            elif r["status"] in ("due", "failed"):
                r["reason_codes"] = ["slot_missed"] + [c for c in r["reason_codes"] if c != "slot_missed"]
            else:
                continue
            r.update(status="missed", lease_expires_at=None, missed_at=r["missed_at"] or now)

    @staticmethod
    def _result(row: dict[str, Any] | None, claimed: bool, reason: str, wait: int | None = None) -> dict[str, Any]:
        return {"claimed": claimed, "reason": reason, "wait_for_run": wait, "slot": _out(row) if row else None}

    def _claim(self, p_slot: Any, p_workflow: str, p_github_run_id: int, p_attempt: int, p_ref: str,
               p_mode: str = "normal", p_expected: Any = None, p_now: str | None = None) -> dict[str, Any]:
        now = now_utc(p_now)
        if (not isinstance(p_slot, dict) or not p_github_run_id or p_github_run_id <= 0 or not p_attempt
                or p_attempt < 1 or p_mode not in ("normal", "recover")):
            raise StorageError("invalid claim parameters")
        if p_workflow != p_slot.get("workflow"):
            raise StorageError("workflow does not match slot")
        if p_ref not in ("refs/heads/main", "main"):
            return self._result(None, False, "ref_not_allowed")
        if p_attempt > 1:
            return self._result(None, False, "rerun_rejected")
        self._register(p_expected or [], now)
        self._register([p_slot], now)
        self._expire(now)
        r = self.rows[p_slot["slot_id"]]
        if r["status"] in ("success", "degraded"):
            return self._result(r, False, "already_complete")
        if r["status"] == "claimed":
            if r["github_run_id"] == p_github_run_id:
                return self._result(r, True, "claimed")
            if r["lease_expires_at"] > now:
                return self._result(r, False, "held", r["github_run_id"])
        if r["github_run_id"] == p_github_run_id or any(h["github_run_id"] == p_github_run_id for h in r["history"]):
            return self._result(r, False, "rerun_rejected")
        if r["attempt_no"]:
            stale = r["status"] == "claimed"
            r["history"].append({
                "attempt_no": r["attempt_no"], "github_run_id": r["github_run_id"],
                "status": "failed" if stale else r["status"],
                "reason_codes": ["stale_run"] if stale else list(r["reason_codes"]),
                "claimed_at": iso(r["claimed_at"]), "finished_at": iso(r["finished_at"] or now)})
        lease = int(p_slot["lease_seconds"])
        r.update(status="claimed", attempt_no=r["attempt_no"] + 1, github_run_id=p_github_run_id, mode=p_mode,
                 claimed_at=now, lease_seconds=lease, lease_expires_at=now + timedelta(seconds=lease),
                 finished_at=None, reason_codes=[])
        return self._result(r, True, "claimed")

    def _finish(self, p_slot_id: str, p_github_run_id: int, p_status: str, p_reason_codes: Any,
                p_now: str | None = None) -> dict[str, Any]:
        now = now_utc(p_now)
        if p_status not in ("success", "degraded", "failed"):
            raise StorageError("invalid slot status")
        if not isinstance(p_reason_codes, list) or not p_reason_codes or not all(
                isinstance(c, str) and re.fullmatch(r"[a-z0-9_]+", c) for c in p_reason_codes):
            raise StorageError("invalid reason codes")
        r = self.rows.get(p_slot_id)
        if r is None:
            raise StorageError(f"unknown slot {p_slot_id}")
        if r["github_run_id"] != p_github_run_id or p_github_run_id is None:
            raise ConflictError("slot is held by another run")
        codes = r["reason_codes"]
        if r["status"] != "claimed" and not (r["status"] == "missed" and "stale_run" in codes):
            if (r["status"], codes) == (p_status, p_reason_codes):
                return _out(r)
            if r["status"] == "missed" and p_status == "failed" and codes[1:] == p_reason_codes:
                return _out(r)
            raise ConflictError("slot already finished")
        r.update(status=p_status, reason_codes=list(p_reason_codes), finished_at=now, lease_expires_at=None)
        return _out(r)

    def _sorted(self) -> list[dict[str, Any]]:
        return sorted(self.rows.values(), key=lambda r: (r["scheduled_at"], r["slot_id"]))

    def _mark_missed(self, p_expected: Any, p_now: str | None = None, p_ack: bool = True) -> list[dict[str, Any]]:
        now = now_utc(p_now)
        self._register(p_expected, now)
        self._expire(now)
        if not p_ack:
            return []
        out = []
        for r in self._sorted():
            if r["missed_at"] is not None and r["missed_reported_at"] is None:
                r["missed_reported_at"] = now
                out.append(_out(r))
        return out

    def _list(self, p_statuses: list[str] | None = None, p_job: str | None = None, p_since: str | None = None,
              p_slot_id: str | None = None, p_limit: int = 500, p_after: dict | None = None) -> dict[str, Any]:
        since = utc(p_since) if p_since else None
        rows = [r for r in self._sorted()
                if (p_statuses is None or r["status"] in p_statuses) and (p_job is None or r["job"] == p_job)
                and (since is None or r["scheduled_at"] >= since) and (p_slot_id is None or r["slot_id"] == p_slot_id)]
        page = rows
        if p_after:
            key = (utc(p_after["scheduled_at"]), p_after["slot_id"])
            page = [r for r in rows if (r["scheduled_at"], r["slot_id"]) > key]
        return {"total": len(rows), "slots": [_out(r) for r in page[:max(1, min(p_limit or 500, 1000))]]}


def attach_memory_slots(store: Any) -> MemorySlotStore:
    """FakeStore などにメモリ上の予定枠を結び付ける。"""
    mem = getattr(store, "_ops_memory_slots", None)
    if mem is None:
        mem = MemorySlotStore()
        store._ops_memory_slots = mem
    return mem
