"""実体の置き場。R2 への接続は open_blobs() だけが作る。

キーは環境別 prefix を除いた論理キーで扱う。
"""
from __future__ import annotations

import os
import re
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol
from urllib.parse import urlparse

from stockradar.core.codec import sha256
from stockradar.core.settings import repo_root
from stockradar.store import lifecycle
from stockradar.store.api import ConflictError, StorageError

DELETE_BATCH = 1000
DEFAULT_TYPE = "application/octet-stream"
_TYPES = ((".gz", "application/gzip"), (".json", "application/json"), (".csv", "text/csv"),
          (".zip", "application/zip"), (".parquet", "application/vnd.apache.parquet"),
          (".xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))


class BlobNotFound(StorageError):
    pass


@dataclass(frozen=True)
class BlobInfo:
    key: str
    size: int
    sha256: str | None = None  # 一覧では None
    modified: datetime | None = None
    etag: str = ""
    content_type: str = ""


@dataclass
class DeleteResult:
    """削除の共通結果。既に無いキーは deleted に入る。"""

    targeted: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.failed

    def to_dict(self) -> dict[str, Any]:
        return {"targeted": len(self.targeted), "deleted": len(self.deleted), "failed": len(self.failed),
                "failures": self.failed}


class BlobStore(Protocol):
    def put(self, key: str, data: bytes, content_type: str | None = None) -> BlobInfo:
        """新規作成のみ。同じ内容が既にあれば成功、違えば ConflictError。"""

    def mirror_put(self, key: str, data: bytes, content_type: str) -> BlobInfo:
        """ミラー領域だけを上書きする。"""

    def get(self, key: str) -> bytes:
        """無ければ BlobNotFound。"""

    def head(self, key: str) -> BlobInfo | None: ...

    def delete(self, keys: Iterable[str]) -> DeleteResult: ...

    def list(self, prefix: str = "") -> Iterator[BlobInfo]:
        """全ページ分。"""


def content_type_for(key: str) -> str:
    return next((t for s, t in _TYPES if key.endswith(s)), DEFAULT_TYPE)


def _check_key(key: str) -> str:
    if not key or key.startswith("/") or ".." in key.split("/") or re.search(r"[\x00-\x1f\\]", key):
        raise StorageError(f"invalid blob key: {key[:120]!r}")
    return key


def _check_write(key: str) -> str:
    lifecycle.check_writable(_check_key(key))
    return key


def _mirror(key: str) -> str:
    return lifecycle.mirror_key(_check_key(key))


# ---------------------------------------------------------------- メモリ実装

class MemoryBlobs:
    """テスト用。data を共有すれば FakeStore.blobs をそのまま扱える。"""

    def __init__(self, data: dict[str, bytes] | None = None, *, now: datetime | None = None):
        self.data: dict[str, bytes] = {} if data is None else data
        self.meta: dict[str, BlobInfo] = {}
        self.now = now or datetime(2026, 12, 30, 8, tzinfo=timezone.utc)
        self.fail_put: set[str] = set()  # 前方一致
        self.fail_get: set[str] = set()
        self.fail_delete: set[str] = set()
        self.fail_list = False
        self.deleted: list[str] = []
        self._lock = threading.RLock()

    def seed(self, key: str, data: bytes, modified: datetime | None = None) -> None:
        """検査なしで置く（旧データの再現用）。"""
        self._store(key, data, content_type_for(key), modified)

    def _store(self, key: str, data: bytes, ctype: str, modified: datetime | None = None) -> BlobInfo:
        h = sha256(data)
        self.data[key] = bytes(data)
        self.meta[key] = BlobInfo(key, len(data), h, modified or self.now, h[:32], ctype)
        return self.meta[key]

    def _maybe_fail(self, prefixes: set[str], key: str, what: str) -> None:
        if any(key.startswith(p) for p in prefixes):
            raise StorageError(f"injected {what} failure: {key}")

    def put(self, key: str, data: bytes, content_type: str | None = None) -> BlobInfo:
        _check_write(key)
        self._maybe_fail(self.fail_put, key, "put")
        with self._lock:
            if key in self.data:
                if self.data[key] != data:
                    raise ConflictError(f"blob exists with different content: {key}")
                return self.head(key)  # type: ignore[return-value]
            return self._store(key, data, content_type or content_type_for(key))

    def mirror_put(self, key: str, data: bytes, content_type: str) -> BlobInfo:
        k = _mirror(key)
        self._maybe_fail(self.fail_put, k, "put")
        with self._lock:
            return self._store(k, data, content_type)

    def get(self, key: str) -> bytes:
        self._maybe_fail(self.fail_get, key, "get")
        try:
            return self.data[_check_key(key)]
        except KeyError:
            raise BlobNotFound(f"blob not found: {key}") from None

    def head(self, key: str) -> BlobInfo | None:
        data = self.data.get(_check_key(key))
        if data is None:
            return None
        m = self.meta.get(key)
        if m is None:
            h = sha256(data)
            m = BlobInfo(key, len(data), h, self.now, h[:32], content_type_for(key))
        return m

    def delete(self, keys: Iterable[str]) -> DeleteResult:
        res = DeleteResult(targeted=list(dict.fromkeys(_check_key(k) for k in keys)))
        for k in res.targeted:
            if k in self.fail_delete:
                res.failed[k] = "injected delete failure"
                continue
            self.data.pop(k, None)
            self.meta.pop(k, None)
            self.deleted.append(k)
            res.deleted.append(k)
        return res

    def list(self, prefix: str = "") -> Iterator[BlobInfo]:
        if self.fail_list:
            raise StorageError("injected list failure")
        for k in sorted(self.data):
            if k.startswith(prefix):
                m = self.head(k)
                assert m is not None
                yield BlobInfo(k, m.size, None, m.modified, m.etag)


# ---------------------------------------------------------------- R2

def normalize_endpoint(url: str, account_id: str = "", bucket: str = "") -> str:
    """バケット名を含まない S3 エンドポイントにする（キーの二重 prefix を防ぐ）。"""
    raw = (url or "").strip()
    default = f"https://{account_id}.r2.cloudflarestorage.com" if account_id else ""
    if not raw or "dash.cloudflare.com" in raw:
        return default
    u = urlparse(raw)
    if u.scheme != "https" or not u.netloc:
        raise StorageError("R2_ENDPOINT_URL must be an https URL")
    path = u.path.strip("/")
    if path and path != bucket:
        raise StorageError("R2_ENDPOINT_URL must not contain a path")
    return f"https://{u.netloc}"


def _code(exc: Exception) -> tuple[str, int | None]:
    resp = getattr(exc, "response", None)
    if not isinstance(resp, dict):
        return type(exc).__name__, None
    return (str((resp.get("Error") or {}).get("Code", "")),
            (resp.get("ResponseMetadata") or {}).get("HTTPStatusCode"))


def _missing(exc: Exception) -> bool:
    code, status = _code(exc)
    return code in ("404", "NoSuchKey", "NotFound") or (status == 404 and code != "NoSuchBucket")


class R2Blobs:
    def __init__(self, client: Any, bucket: str, prefix: str, environment: str = "prod"):
        prefix = prefix.strip("/")
        if not prefix or not bucket:
            raise StorageError("R2 bucket and prefix are required")
        self._c = client
        self.bucket = bucket
        self.prefix = prefix + "/"
        self.environment = environment

    def _phys(self, key: str) -> str:
        return self.prefix + _check_key(key)

    def _put(self, key: str, data: bytes, ctype: str, create_only: bool) -> BlobInfo:
        h = sha256(data)
        kw: dict[str, Any] = {"IfNoneMatch": "*"} if create_only else {}
        try:
            resp = self._c.put_object(Bucket=self.bucket, Key=self._phys(key), Body=data, ContentType=ctype,
                                      Metadata={"byte_sha256": h}, **kw)
        except Exception as exc:
            code, status = _code(exc)
            if create_only and (code in ("PreconditionFailed", "412") or status == 412):
                cur = self.head(key)
                if cur is not None and cur.sha256 == h and cur.size == len(data):
                    return cur
                raise ConflictError(f"blob exists with different content: {key}") from None
            raise StorageError(f"R2 put failed ({code}): {key}") from exc
        return BlobInfo(key, len(data), h, None, str(resp.get("ETag", "")).strip('"'), ctype)

    def put(self, key: str, data: bytes, content_type: str | None = None) -> BlobInfo:
        return self._put(_check_write(key), data, content_type or content_type_for(key), True)

    def mirror_put(self, key: str, data: bytes, content_type: str) -> BlobInfo:
        return self._put(_mirror(key), data, content_type, False)

    def get(self, key: str) -> bytes:
        phys = self._phys(key)
        try:
            return self._c.get_object(Bucket=self.bucket, Key=phys)["Body"].read()
        except Exception as exc:
            if _missing(exc):
                raise BlobNotFound(f"blob not found: {key}") from None
            raise StorageError(f"R2 get failed ({_code(exc)[0]}): {key}") from exc

    def head(self, key: str) -> BlobInfo | None:
        phys = self._phys(key)
        try:
            r = self._c.head_object(Bucket=self.bucket, Key=phys)
        except Exception as exc:
            if _missing(exc):
                return None
            raise StorageError(f"R2 head failed ({_code(exc)[0]}): {key}") from exc
        meta = r.get("Metadata") or {}
        h = (meta.get("byte_sha256") or "").strip().lower() or None
        return BlobInfo(key, int(r.get("ContentLength", 0)), h, r.get("LastModified"),
                        str(r.get("ETag", "")).strip('"'), str(r.get("ContentType") or ""))

    def delete(self, keys: Iterable[str]) -> DeleteResult:
        res = DeleteResult(targeted=list(dict.fromkeys(_check_key(k) for k in keys)))
        for i in range(0, len(res.targeted), DELETE_BATCH):
            batch = {self.prefix + k: k for k in res.targeted[i:i + DELETE_BATCH]}
            try:
                r = self._c.delete_objects(Bucket=self.bucket, Delete={
                    "Objects": [{"Key": p} for p in batch], "Quiet": False})
            except Exception as exc:
                res.failed.update({k: f"request failed ({_code(exc)[0]})" for k in batch.values()})
                continue
            done = {d.get("Key") for d in r.get("Deleted") or []}
            errors: dict[str, str] = {}
            for e in r.get("Errors") or []:
                if e.get("Code") == "NoSuchKey":
                    done.add(e.get("Key"))
                else:
                    errors[e.get("Key", "")] = f"{e.get('Code', 'error')}: {e.get('Message', '')}"[:200]
            for p, k in batch.items():
                if p in errors:
                    res.failed[k] = errors[p]
                elif p in done:
                    res.deleted.append(k)
                else:
                    res.failed[k] = "delete not confirmed"
        return res

    def _scan(self, phys_prefix: str) -> Iterator[dict[str, Any]]:
        token: str | None = None
        while True:
            kw = {"ContinuationToken": token} if token else {}
            try:
                r = self._c.list_objects_v2(Bucket=self.bucket, Prefix=phys_prefix, **kw)
            except Exception as exc:
                raise StorageError(f"R2 list failed ({_code(exc)[0]}): {phys_prefix}") from exc
            yield from r.get("Contents") or []
            if not r.get("IsTruncated"):
                return
            nxt = r.get("NextContinuationToken")
            if not nxt or nxt == token:
                raise StorageError("R2 listing truncated without a continuation token")
            token = nxt

    def scan_bucket(self) -> tuple[list[BlobInfo], list[BlobInfo]]:
        """1 回の走査で (自環境の実体, どの環境にも属さない実体) を返す。"""
        known = tuple(lifecycle.environment_prefix(e)[1] + "/" for e in lifecycle.load()["environments"])
        mine: list[BlobInfo] = []
        outside: list[BlobInfo] = []
        n = len(self.prefix)
        for o in self._scan(""):
            k = o["Key"]
            if k.startswith(self.prefix):
                mine.append(BlobInfo(k[n:], int(o["Size"]), None, o.get("LastModified")))
            elif not k.startswith(known):
                outside.append(BlobInfo(k, int(o["Size"]), None, o.get("LastModified")))
        return mine, outside

    def list(self, prefix: str = "") -> Iterator[BlobInfo]:
        n = len(self.prefix)
        for o in self._scan(self.prefix + prefix):
            yield BlobInfo(o["Key"][n:], int(o["Size"]), None, o.get("LastModified"),
                           str(o.get("ETag", "")).strip('"'))


def load_env(env: Mapping[str, str] | None = None) -> Mapping[str, str]:
    """明示された環境変数か、.env を補った os.environ。既存の値は上書きしない。"""
    if env is not None:
        return env
    from dotenv import load_dotenv

    for name in (".env", ".env.local"):
        p = repo_root() / name
        if p.is_file():
            load_dotenv(p, override=False)
    return os.environ


def resolve_prefix(env: Mapping[str, str], environment: str | None = None) -> tuple[str, str]:
    name, prefix = lifecycle.environment_prefix(environment or (env.get("STOCKRADAR_ENV") or "").strip() or None)
    given = (env.get("R2_BASE_PREFIX") or "").strip()
    # 未設定（GitHub Actions では空文字）は設定値を使う。値があれば一致を求める。
    if given and given.strip("/") != prefix:
        raise StorageError(f"R2_BASE_PREFIX does not match the configured prefix for {name}")
    return name, prefix


def _boto_client(endpoint: str, key_id: str, secret: str) -> Any:
    import boto3
    from botocore.config import Config

    return boto3.client("s3", endpoint_url=endpoint, aws_access_key_id=key_id, aws_secret_access_key=secret,
                        region_name="auto",
                        config=Config(signature_version="s3v4", max_pool_connections=32,
                                      retries={"max_attempts": 6, "mode": "standard"},
                                      connect_timeout=15, read_timeout=120))


def open_blobs(env: Mapping[str, str] | None = None, *, environment: str | None = None,
               client_factory: Callable[[str, str, str], Any] = _boto_client) -> R2Blobs:
    """R2 接続の唯一の生成口。"""
    e = load_env(env)

    def get(k: str) -> str:
        return (e.get(k) or "").strip()

    name, prefix = resolve_prefix(e, environment)
    bucket = get("R2_BUCKET")
    endpoint = normalize_endpoint(get("R2_ENDPOINT_URL"), get("R2_ACCOUNT_ID"), bucket)
    need = {"R2_ACCESS_KEY_ID": get("R2_ACCESS_KEY_ID"), "R2_SECRET_ACCESS_KEY": get("R2_SECRET_ACCESS_KEY"),
            "R2_BUCKET": bucket, "R2_ACCOUNT_ID or R2_ENDPOINT_URL": endpoint}
    missing = [k for k, v in need.items() if not v]
    if missing:
        raise StorageError(f"missing R2 configuration: {', '.join(missing)}")
    return R2Blobs(client_factory(endpoint, need["R2_ACCESS_KEY_ID"], need["R2_SECRET_ACCESS_KEY"]),
                   bucket, prefix, name)


_default: R2Blobs | None = None


def mirror_put(key: str, data: bytes, content_type: str, *, blobs: BlobStore | None = None) -> BlobInfo:
    """ミラー領域（0011_work/ または 011_work/、0012_paid/）へ上書きする。"""
    global _default
    if blobs is None:
        if _default is None:
            _default = open_blobs()
        blobs = _default
    return blobs.mirror_put(key, data, content_type)
