"""台帳（Postgres の RPC）と実体（R2）で Store を実装する。"""
from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import date, datetime, timezone
from typing import Any

from stockradar.core.codec import sha256
from stockradar.core.outcome import Outcome
from stockradar.store import lifecycle, rules
from stockradar.store.api import ConflictError, DerivedPart, Generation, MetricSet, StorageError, StoredObject
from stockradar.store.blobs import BlobStore, load_env, open_blobs
from stockradar.store.transport import PostgrestTransport, TransientError, Transport, to_json

log = logging.getLogger("stockradar.store")


def parse_ts(v: str | datetime | None) -> datetime | None:
    if v is None or v == "":
        return None
    d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    if d.tzinfo is None:
        raise StorageError(f"naive timestamp: {v!r}")
    return d.astimezone(timezone.utc)


def _uuid(v: str | None, what: str) -> str:
    try:
        return str(uuid.UUID(str(v)))
    except ValueError:
        raise StorageError(f"unknown {what} {str(v)[:60]}") from None


def _obj(d: Mapping[str, Any]) -> StoredObject:
    return StoredObject(d["id"], d["kind"], d["slot"], d["key"], d["sha256"], int(d["size"]), d["status"],
                        dict(d.get("meta") or {}), parse_ts(d.get("created_at")), parse_ts(d.get("committed_at")))


def _gen(d: Mapping[str, Any]) -> Generation:
    return Generation(d["id"], d["set_id"], date.fromisoformat(d["trade_date"]), d["profile"], d["digest"],
                      d["status"], d.get("input_id"), tuple(dict(o) for o in d.get("objects") or ()))


def _set(d: Mapping[str, Any]) -> MetricSet:
    return MetricSet(d["id"], d["set_key"], d["fingerprint"], d["lifecycle"])


def _run(d: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(d)
    out["run_date"] = date.fromisoformat(d["run_date"]) if d.get("run_date") else None
    out["started_at"] = parse_ts(d.get("started_at"))
    out["finished_at"] = parse_ts(d.get("finished_at"))
    return out


class LedgerStore:
    def __init__(self, transport: Transport, blobs: BlobStore, *, retries: int = 3, backoff: float = 1.0,
                 sleep: Callable[[float], None] = time.sleep, page_size: int = 500,
                 source: Mapping[str, Any] | None = None):
        self.transport = transport
        self.blobs = blobs
        self.retries = max(1, retries)
        self.backoff = backoff
        self._sleep = sleep
        self.page_size = page_size
        self.source: dict[str, Any] = dict(source or {})

    # ---------------------------------------------------------------- 共通

    def rpc(self, name: str, **params: Any) -> Any:
        """RPC を 1 回呼ぶ。競合は ConflictError、その他の失敗は StorageError。"""
        return self.transport.call(name, params)

    def call(self, name: str, **params: Any) -> Any:
        """冪等な RPC 専用。結果不明の失敗は同じ引数で再試行する。"""
        for i in range(self.retries):
            try:
                return self.transport.call(name, params)
            except TransientError as exc:
                if i == self.retries - 1:
                    raise
                log.warning("retrying %s: %s", name, exc.detail)
                self._sleep(self.backoff * 2 ** i)
        raise AssertionError("unreachable")

    def pages(self, name: str, cursor: Callable[[Any], Any], *, limit: int | None = None,
              **params: Any) -> list[Any]:
        """{total, rows} を返す RPC を全ページ読み、件数を照合する。"""
        size = limit or self.page_size
        for _ in range(2):
            out: list[Any] = []
            after: Any = None
            totals: set[int] = set()
            while True:
                res = self.call(name, p_after=after, p_limit=size, **params)
                if not isinstance(res, dict) or "rows" not in res or "total" not in res:
                    raise StorageError(f"{name}: unexpected page response")
                rows = res["rows"]
                totals.add(int(res["total"]))
                out += rows
                if len(rows) < size:
                    break
                nxt = cursor(rows[-1])
                if nxt == after:
                    raise StorageError(f"{name}: pagination did not advance")
                after = nxt
            if totals == {len(out)}:
                return out
        raise StorageError(f"{name}: listing incomplete ({len(out)} rows, expected {sorted(totals)})")

    def select(self, table: str, **filters: Any) -> list[dict[str, Any]]:
        """表を全件読む。filters: 値=等値、None=IS NULL、list=IN、dict={gte: .., lt: ..} など。"""
        f = to_json(filters)
        for _ in range(2):
            out: list[dict[str, Any]] = []
            after: Any = None
            totals: set[int] = set()
            while True:
                res = self.call("store_select", p_table=table, p_filters=f, p_after=after, p_limit=self.page_size)
                totals.add(int(res["total"]))
                out += res["rows"]
                after = res.get("next")
                if after is None:
                    break
            if totals == {len(out)}:
                return out
        raise StorageError(f"select {table}: listing incomplete ({len(out)} rows, expected {sorted(totals)})")

    def _read(self, key: str, want: str | None) -> bytes:
        data = self.blobs.get(key)
        if want and sha256(data) != want:
            raise StorageError(f"missing or corrupt object {key}")
        return data

    def _abort(self, rpc: str, ident: str, code: str, exc: BaseException) -> dict[str, Any] | None:
        """中止を試みる。中止も失敗したら None（pending のまま残り、削除処理が回収する）。"""
        detail = getattr(exc, "detail", None) or f"{type(exc).__name__}: {exc}"
        try:
            return self.call(rpc, p_id=ident, p_code=code, p_detail=str(detail)[:900])
        except (StorageError, ConflictError) as err:
            log.error("%s failed for %s; left pending: %s", rpc, ident, err.detail)
            return None

    def _two_phase(self, kind: str, field: str, begin: dict[str, Any],
                   upload: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
        """begin → 実体書込 → commit。結果不明の commit は中止 RPC で決着させる。"""
        b, c, a = f"store_begin_{kind}", f"store_commit_{kind}", f"store_abort_{kind}"
        try:
            res = self.call(b, **begin)
        except TransientError as exc:
            self._abort(a, begin["p_id"], "begin_unknown", exc)
            raise
        if res["action"] == "existing":
            return res[field]
        row = res[field]
        try:
            extra = upload(row)
        except BaseException as exc:
            self._abort(a, row["id"], "upload_failed", exc)
            raise
        try:
            return self.call(c, p_id=row["id"], **extra)[field]
        except ConflictError as exc:
            self._abort(a, row["id"], "conflict", exc)
            raise
        except BaseException as exc:
            done = self._abort(a, row["id"], "commit_unknown" if isinstance(exc, TransientError)
                               else "commit_failed", exc)
            if done and done["action"] == "committed" and isinstance(exc, Exception):
                return done[field]
            raise

    # ---------------------------------------------------------------- 台帳

    def get(self, kind: str, slot: str) -> StoredObject | None:
        d = self.call("store_get_object", p_kind=kind, p_slot=slot)
        return _obj(d) if d else None

    def get_by_id(self, object_id: str) -> StoredObject:
        d = self.call("store_get_object_by_id", p_id=_uuid(object_id, "object"))
        if not d:
            raise StorageError(f"unknown object {object_id}")
        return _obj(d)

    def read(self, obj: StoredObject) -> bytes:
        return self._read(obj.key, obj.sha256)

    def put(self, kind: str, slot: str, data: bytes, *, meta: dict[str, Any] | None = None,
            expected: str | None = None, idempotency_key: str | None = None, suffix: str = "") -> StoredObject:
        h = sha256(data)
        oid = str(uuid.uuid4())
        key = rules.object_key(kind, slot, oid, h, suffix)
        lifecycle.check_writable(key)
        lifecycle.check_content(kind, data)

        def upload(row: dict[str, Any]) -> dict[str, Any]:
            self.blobs.put(row["key"], data)
            return {}

        return _obj(self._two_phase("object", "object", {
            "p_id": oid, "p_kind": kind, "p_slot": slot, "p_key": key, "p_sha256": h, "p_size": len(data),
            "p_meta": to_json(dict(meta or {})), "p_expected": expected,
            "p_idempotency_key": idempotency_key or None}, upload))

    def adopt(self, kind: str, slot: str, key: str, *, meta: dict[str, Any] | None = None,
              expected_sha256: str | None = None) -> StoredObject:
        """既存の実体を複製せずに台帳へ登録する（移行用）。"""
        if kind not in rules.KINDS or not key.startswith(rules.KINDS[kind][0]):
            raise StorageError(f"key is outside the prefix of {kind}: {key}")
        data = self.blobs.get(key)
        h = sha256(data)
        if expected_sha256 and h != expected_sha256:
            raise StorageError(f"adopted object hash mismatch: {key}")
        return _obj(self._two_phase("object", "object", {
            "p_id": str(uuid.uuid4()), "p_kind": kind, "p_slot": slot, "p_key": key, "p_sha256": h,
            "p_size": len(data), "p_meta": to_json(dict(meta or {})), "p_expected": None,
            "p_idempotency_key": None, "p_adopt": True}, lambda row: {}))

    def pin(self, object_id: str, holder: str, until: datetime) -> None:
        if until.tzinfo is None:
            raise StorageError("pin expiry must be timezone-aware")
        self.call("store_pin", p_id=_uuid(object_id, "object"), p_holder=holder, p_until=until.isoformat())

    def unpin(self, holder: str) -> None:
        self.call("store_unpin", p_holder=holder)

    # ---------------------------------------------------------------- 派生

    def active_set(self) -> MetricSet:
        d = self.call("store_active_set")
        if not d:
            raise StorageError("no active metric set")
        return _set(d)

    def metric_set(self, set_id: str) -> MetricSet:
        d = self.call("store_metric_set", p_set_id=_uuid(set_id, "metric set"))
        if not d:
            raise StorageError(f"unknown metric set {set_id}")
        return _set(d)

    def generation(self, set_id: str, day: date, profile: str) -> Generation | None:
        d = self.call("store_generation", p_set_id=_uuid(set_id, "metric set"), p_day=day.isoformat(),
                      p_profile=profile)
        return _gen(d) if d else None

    def generation_by_id(self, generation_id: str) -> Generation:
        d = self.call("store_generation_by_id", p_id=_uuid(generation_id, "generation"))
        if not d:
            raise StorageError(f"unknown generation {generation_id}")
        return _gen(d)

    def generations(self, set_id: str, profile: str) -> list[Generation]:
        return [_gen(d) for d in self.pages("store_generations", lambda r: r["trade_date"],
                                            p_set_id=_uuid(set_id, "metric set"), p_profile=profile)]

    def read_part(self, gen: Generation, object_kind: str, benchmark: str | None = None) -> bytes:
        for o in gen.objects:
            if o["object_kind"] == object_kind and o["benchmark"] == benchmark:
                return self._read(o["key"], o.get("sha256"))
        raise StorageError(f"no part {object_kind}")

    def write_generation(self, *, set_id: str, day: date, profile: str, mode: str, parts: list[DerivedPart],
                         input_fingerprint: str, input_id: str | None, idempotency_key: str,
                         expected_digest: str | None = None) -> Generation:
        sid = _uuid(set_id, "metric set")
        gid = str(uuid.uuid4())
        spec: list[dict[str, Any]] = []
        by_part: dict[tuple[str, str | None], DerivedPart] = {}
        for p in parts:
            try:
                key = rules.part_key(sid, day, gid, p)
            except ValueError:
                key = ""  # 許可表の検査で拒否させる
            by_part[(p.object_kind, p.benchmark or None)] = p
            spec.append({"object_kind": p.object_kind, "benchmark": p.benchmark or None, "key": key,
                         "sha256": sha256(p.data), "size": len(p.data), "logical_digest": p.logical_digest})

        def upload(row: dict[str, Any]) -> dict[str, Any]:
            done = {}
            for o in row["objects"]:
                p = by_part[(o["object_kind"], o["benchmark"])]
                info = self.blobs.put(o["key"], p.data, p.content_type)
                done[o["key"]] = info.sha256
            return {"p_uploaded": done}

        return _gen(self._two_phase("generation", "generation", {
            "p_id": gid, "p_set_id": sid, "p_day": day.isoformat(), "p_profile": profile, "p_mode": mode,
            "p_parts": spec, "p_digest": rules.generation_digest(parts), "p_input_fingerprint": input_fingerprint,
            "p_input_id": _uuid(input_id, "input") if input_id else None, "p_idempotency_key": idempotency_key,
            "p_expected": expected_digest, "p_source": self._source()}, upload))

    def _source(self) -> dict[str, Any]:
        src = dict(self.source)
        if src.get("github_run_id") and not src.get("run_id"):
            for r in self.running_runs():
                if r["github_run_id"] == src["github_run_id"] and r["attempt"] == src.get("run_attempt", 1):
                    src["run_id"] = r["id"]
                    break
        return src

    def restore_generation(self, generation_id: str, expected_digest: str) -> Generation:
        gid = _uuid(generation_id, "generation")
        old = self.generation_by_id(gid)
        if old.status == "superseded":
            for o in old.objects:
                info = self.blobs.head(o["key"])
                if info is None or (o.get("size") is not None and info.size != o["size"]):
                    raise StorageError(f"cannot restore: missing or corrupt object {o['key']}")
        return _gen(self.call("store_restore_generation", p_id=gid, p_expected=expected_digest))

    # ---------------------------------------------------------------- 実行

    def start_run(self, workflow: str, github_run_id: int, attempt: int, day: date | None,
                  mode: str, slot_id: str | None) -> str:
        d = self.call("store_start_run", p_workflow=workflow, p_github_run_id=github_run_id, p_attempt=attempt,
                      p_run_date=day.isoformat() if day else None, p_mode=mode, p_slot_id=slot_id)
        self.source.update(workflow=workflow, github_run_id=github_run_id, run_attempt=attempt, run_id=d["id"])
        return d["id"]

    def finish_run(self, run_id: str, outcome: Outcome) -> None:
        self.call("finalize_run", p_run_id=_uuid(run_id, "run"), p_status=outcome.status,
                  p_reason_codes=list(outcome.reasons), p_detail=to_json(dict(outcome.detail)))

    def running_runs(self) -> list[dict[str, Any]]:
        return [_run(d) for d in self.call("store_running_runs")]

    # ---------------------------------------------------------------- ミラー

    def record_mirror(self, object_id: str, target: str, ok: bool, detail: str = "") -> None:
        self.call("store_record_mirror", p_id=_uuid(object_id, "object"), p_target=target, p_ok=bool(ok),
                  p_detail=detail or "")

    def mirrors(self, object_id: str) -> dict[str, bool]:
        return dict(self.call("store_mirrors", p_id=_uuid(object_id, "object")))

    def failed_mirrors(self) -> list[dict[str, Any]]:
        return list(self.call("store_failed_mirrors"))

    # ---------------------------------------------------------------- 制御

    def markers(self) -> dict[str, Any]:
        return dict(self.call("store_get_markers"))

    def set_marker(self, name: str, value: dict[str, Any] | None) -> dict[str, Any]:
        return dict(self.call("store_set_marker", p_name=name, p_value=to_json(value) if value is not None else None))

    def close(self) -> None:
        close = getattr(self.transport, "close", None)
        if close:
            close()

    def list(self, kind: str, start: str | None = None, end: str | None = None) -> list[StoredObject]:
        return [_obj(d) for d in self.pages("store_list_objects", lambda r: r["slot"],
                                            p_kind=kind, p_start=start, p_end=end)]


def open_store(env: Mapping[str, str] | None = None, *, blobs: BlobStore | None = None) -> LedgerStore:
    """環境変数から本番の Store を作る。"""
    e = load_env(env)

    def get(k: str) -> str:
        return (e.get(k) or "").strip()

    missing = [k for k in ("SUPABASE_URL", "SUPABASE_SECRET_KEY") if not get(k)]
    if missing:
        raise StorageError(f"missing configuration: {', '.join(missing)}")
    source: dict[str, Any] = {}
    if get("GITHUB_RUN_ID").isdigit():
        source = {"repository": get("GITHUB_REPOSITORY"), "workflow": get("GITHUB_WORKFLOW"),
                  "github_run_id": int(get("GITHUB_RUN_ID")),
                  "run_attempt": int(get("GITHUB_RUN_ATTEMPT") or 1)}
    return LedgerStore(PostgrestTransport(get("SUPABASE_URL"), get("SUPABASE_SECRET_KEY")),
                       blobs if blobs is not None else open_blobs(e), source=source)
