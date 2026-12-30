"""R2 ファクトリ、R2 実装、通信路、台帳クライアントの単体試験。"""
from __future__ import annotations

import io
import json
from typing import Any

import httpx
import pytest

from stockradar.core.codec import sha256
from stockradar.store import blobs as B
from stockradar.store.api import ConflictError, StorageError
from stockradar.store.ledger import LedgerStore, open_store
from stockradar.store.transport import PostgrestTransport, TransientError, map_error, to_json

pytestmark = pytest.mark.unit

ENV = {"R2_ACCOUNT_ID": "acc", "R2_ACCESS_KEY_ID": "id", "R2_SECRET_ACCESS_KEY": "sec", "R2_BUCKET": "bkt"}
K = "quality/daily/2026-12-28/a"


class S3Error(Exception):
    def __init__(self, code: str, status: int):
        super().__init__(code)
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


class FakeS3:
    def __init__(self, page: int = 2):
        self.objs: dict[str, dict[str, Any]] = {}
        self.page = page
        self.deny: set[str] = set()
        self.silent: set[str] = set()
        self.batches: list[int] = []
        self.down = False

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str, Metadata: dict, **kw: Any) -> dict:
        if kw.get("IfNoneMatch") == "*" and Key in self.objs:
            raise S3Error("PreconditionFailed", 412)
        self.objs[Key] = {"body": Body, "meta": Metadata, "type": ContentType}
        return {"ETag": '"e"'}

    def get_object(self, Bucket: str, Key: str) -> dict:
        if self.down:
            raise S3Error("InternalError", 500)
        if Key not in self.objs:
            raise S3Error("NoSuchKey", 404)
        return {"Body": io.BytesIO(self.objs[Key]["body"])}

    def head_object(self, Bucket: str, Key: str) -> dict:
        if Key not in self.objs:
            raise S3Error("404", 404)
        o = self.objs[Key]
        return {"ContentLength": len(o["body"]), "Metadata": o["meta"], "ETag": '"e"', "ContentType": o["type"]}

    def delete_objects(self, Bucket: str, Delete: dict) -> dict:
        if self.down:
            raise S3Error("InternalError", 500)
        self.batches.append(len(Delete["Objects"]))
        done, errs = [], []
        for o in Delete["Objects"]:
            k = o["Key"]
            if k in self.deny:
                errs.append({"Key": k, "Code": "AccessDenied", "Message": "no"})
            elif k not in self.silent:
                self.objs.pop(k, None)
                done.append({"Key": k})
        return {"Deleted": done, "Errors": errs}

    def list_objects_v2(self, Bucket: str, Prefix: str, ContinuationToken: str = "0") -> dict:
        ks = sorted(k for k in self.objs if k.startswith(Prefix))
        i = int(ContinuationToken)
        more = i + self.page < len(ks)
        return {"Contents": [{"Key": k, "Size": len(self.objs[k]["body"])} for k in ks[i:i + self.page]],
                "IsTruncated": more, **({"NextContinuationToken": str(i + self.page)} if more else {})}


@pytest.fixture
def r2() -> tuple[B.R2Blobs, FakeS3]:
    c = FakeS3()
    return B.open_blobs(ENV, client_factory=lambda *a: c), c


# ---------------------------------------------------------------- ファクトリ（F42）

def test_factory_prefix() -> None:
    seen: list[tuple] = []
    b = B.open_blobs({**ENV, "R2_BASE_PREFIX": "stock-radar-system/"}, client_factory=lambda *a: seen.append(a))
    assert b.prefix == "stock-radar-system/" and seen[0][0] == "https://acc.r2.cloudflarestorage.com"
    assert B.resolve_prefix({"STOCKRADAR_ENV": "staging"})[1] == "stock-radar-system-staging"
    for bad in ({"R2_BASE_PREFIX": "other"}, {"R2_BASE_PREFIX": "/"}, {"STOCKRADAR_ENV": "nope"}):
        with pytest.raises(StorageError):
            B.open_blobs({**ENV, **bad}, client_factory=lambda *a: None)
    with pytest.raises(StorageError):
        B.R2Blobs(None, "bkt", "")
    with pytest.raises(StorageError, match="R2_BUCKET"):
        B.open_blobs({**ENV, "R2_BUCKET": ""}, client_factory=lambda *a: None)


def test_endpoint() -> None:
    assert B.normalize_endpoint("https://h.example/bkt", "a", "bkt") == "https://h.example"
    assert B.normalize_endpoint("https://dash.cloudflare.com/x", "a") == "https://a.r2.cloudflarestorage.com"
    for bad in ("http://h.example", "https://h.example/other"):
        with pytest.raises(StorageError):
            B.normalize_endpoint(bad, "a", "bkt")


# ---------------------------------------------------------------- R2

def test_r2_put_get_head(r2: tuple[B.R2Blobs, FakeS3]) -> None:
    b, c = r2
    b.put(K, b"abc", "text/plain")
    assert c.objs["stock-radar-system/" + K]["meta"] == {"byte_sha256": sha256(b"abc")}
    assert b.put(K, b"abc").sha256 == sha256(b"abc")
    with pytest.raises(ConflictError):
        b.put(K, b"other")
    assert b.get(K) == b"abc" and b.head(K).size == 3  # type: ignore[union-attr]
    assert b.head(K + "x") is None
    with pytest.raises(B.BlobNotFound):
        b.get(K + "x")
    c.down = True
    with pytest.raises(StorageError) as e:
        b.get(K)
    assert not isinstance(e.value, B.BlobNotFound)
    with pytest.raises(StorageError):
        b.put("elsewhere/x", b"1")


def test_r2_mirror(r2: tuple[B.R2Blobs, FakeS3]) -> None:
    b, c = r2
    B.mirror_put("0011_work/2026-12/a.csv", b"1", "text/csv", blobs=b)
    B.mirror_put("0011_work/2026-12/a.csv", b"2", "text/csv", blobs=b)
    assert c.objs["stock-radar-system/011_work/2026-12/a.csv"]["body"] == b"2"
    with pytest.raises(StorageError):
        b.mirror_put(K, b"1", "text/csv")


def test_r2_delete_partial(r2: tuple[B.R2Blobs, FakeS3]) -> None:  # F64
    b, c = r2
    ks = [f"{K}{i}" for i in range(1003)]
    c.deny.add(b.prefix + ks[0])
    c.silent.add(b.prefix + ks[1])
    r = b.delete(ks)
    assert c.batches == [1000, 3] and not r.ok
    assert set(r.failed) == {ks[0], ks[1]} and len(r.deleted) == 1001 and len(r.targeted) == 1003
    assert r.to_dict()["failed"] == 2
    c.down = True
    assert set(b.delete(ks[:2]).failed) == set(ks[:2])


def test_r2_list_pages(r2: tuple[B.R2Blobs, FakeS3]) -> None:
    b, c = r2
    for i in range(5):
        b.put(f"{K}{i}", b"x")
    c.objs["stray"] = {"body": b"1"}
    c.objs["stock-radar-system-dev/x"] = {"body": b"1"}
    assert [i.key for i in b.list("quality/")] == [f"{K}{i}" for i in range(5)]
    mine, outside = b.scan_bucket()
    assert len(mine) == 5 and [o.key for o in outside] == ["stray"]
    c.list_objects_v2 = lambda **kw: {"IsTruncated": True}  # type: ignore[method-assign]
    with pytest.raises(StorageError):
        list(b.list(""))


def test_memory_blobs() -> None:
    m = B.MemoryBlobs()
    m.put(K, b"1")
    m.put(K, b"1")
    with pytest.raises(ConflictError):
        m.put(K, b"2")
    with pytest.raises(B.BlobNotFound):
        m.get(K + "x")
    assert m.delete([K, K + "x"]).deleted == [K, K + "x"]


# ---------------------------------------------------------------- 通信路

def _t(handler: Any) -> PostgrestTransport:
    return PostgrestTransport("https://x.test/", "key", client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_postgrest() -> None:
    def h(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "https://x.test/rest/v1/rpc/f" and json.loads(req.content) == {"p": None}
        assert req.headers["apikey"] == "key"
        return httpx.Response(200, json={"a": 1})

    assert _t(h).call("f", {"p": float("nan")}) == {"a": 1}
    with pytest.raises(StorageError):
        _t(h).call("f;drop", {})
    with pytest.raises(StorageError):
        PostgrestTransport("http://x.test", "k")


@pytest.mark.parametrize("status,body,exc", [
    (500, {"code": "SR409", "message": "storage_conflict: x"}, ConflictError),
    (500, {"code": "SR400", "message": "storage_error: x"}, StorageError),
    (503, {}, TransientError), (502, "html", TransientError), (429, {}, TransientError),
    (500, {"code": "40001", "message": "x"}, TransientError),
    (401, {"message": "no"}, StorageError)])
def test_postgrest_errors(status: int, body: Any, exc: type) -> None:
    resp = httpx.Response(status, text=body) if isinstance(body, str) else httpx.Response(status, json=body)
    with pytest.raises(exc) as e:
        _t(lambda r: resp).call("f", {})
    assert type(e.value) is exc


def test_postgrest_network_error() -> None:
    def h(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    with pytest.raises(TransientError):
        _t(h).call("f", {})
    assert isinstance(map_error("f", "", "storage_conflict: y"), ConflictError)
    assert to_json({"a": (1, float("inf")), "b": "x\x00"}) == {"a": [1, None], "b": "x"}


# ---------------------------------------------------------------- 台帳クライアント

class Script:
    def __init__(self, fn: Any):
        self.fn = fn
        self.calls: list[str] = []

    def call(self, name: str, params: Any) -> Any:
        self.calls.append(name)
        return self.fn(name, params)


ROW = {"id": "i", "kind": "quality", "slot": "s", "key": K, "sha256": "h", "size": 1, "status": "committed"}


def _store(fn: Any, **kw: Any) -> LedgerStore:
    return LedgerStore(Script(fn), B.MemoryBlobs(), sleep=lambda _: None, **kw)


def test_ambiguous_commit_resolved_by_abort() -> None:
    def fn(name: str, p: Any) -> Any:
        if name == "store_begin_object":
            return {"action": "write", "object": ROW}
        if name == "store_commit_object":
            raise TransientError("lost")
        return {"action": "committed", "object": ROW}

    s = _store(fn)
    assert s.put("quality", "s", b"1").id == "i"
    assert s.transport.calls.count("store_commit_object") == 3  # type: ignore[attr-defined]


def test_truncated_listing_fails() -> None:
    s = _store(lambda n, p: {"total": 5, "rows": []})
    with pytest.raises(StorageError, match="incomplete"):
        s.list("quality")
    with pytest.raises(StorageError, match="incomplete"):
        s.select("runs")


def test_open_store() -> None:
    with pytest.raises(StorageError, match="SUPABASE_URL"):
        open_store({})
    s = open_store({"SUPABASE_URL": "https://x.test", "SUPABASE_SECRET_KEY": "k", "GITHUB_RUN_ID": "12"},
                   blobs=B.MemoryBlobs())
    assert s.source["github_run_id"] == 12
    s.close()
