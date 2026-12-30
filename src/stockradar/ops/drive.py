"""Google Drive ミラー（REST API v3、OAuth refresh token）。"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from stockradar.ops.common import log
from stockradar.ops.http import RETRYABLE, Http, HttpError, RequestsHttp, Response, TransportError, with_retry
from stockradar.ops.mirror import MONTH_RE, MirrorError, MonthEntry, require_env

TOKEN_URL = "https://oauth2.googleapis.com/token"
FILES_URL = "https://www.googleapis.com/drive/v3/files"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"
MAX_PAGES = 1000


def _retryable(r: Response) -> bool:
    return r.status in RETRYABLE or (r.status == 403 and "ratelimitexceeded" in r.text.lower())


def _q(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


class _Transient(Exception):
    pass


class DriveMirror:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str, folders: Mapping[str, str],
                 cfg: Mapping[str, Any], *, http: Http | None = None, sleep: Callable[[float], None] = time.sleep):
        self._form = {"grant_type": "refresh_token", "client_id": client_id, "client_secret": client_secret,
                      "refresh_token": refresh_token}
        self.folders = dict(folders)
        self.http = http or RequestsHttp()
        self.sleep = sleep
        self._token: str | None = None
        self._cache: dict[tuple[str, str], str] = {}
        opts = cfg.get("drive") or {}
        self.retries = int(opts.get("retries", 3))
        self.backoff = float(opts.get("backoff_seconds", 5))
        self.cap = float(opts.get("backoff_cap_seconds", 30))

    @classmethod
    def from_env(cls, env: Mapping[str, str], cfg: Mapping[str, Any], **kw: Any) -> "DriveMirror":
        cid, secret, refresh, work, paid = require_env(
            env, "GDRIVE_OAUTH_CLIENT_ID", "GDRIVE_OAUTH_CLIENT_SECRET", "GDRIVE_OAUTH_REFRESH_TOKEN",
            "GDRIVE_FOLDER_ID_WORK", "GDRIVE_FOLDER_ID_PAID")
        return cls(cid, secret, refresh, {cfg["paths"]["work"]: work, cfg["paths"]["paid"]: paid}, cfg, **kw)

    def _auth(self) -> dict[str, str]:
        if self._token is None:
            r = with_retry(self.http, "POST", TOKEN_URL, what="drive token", retries=self.retries,
                           backoff=self.backoff, cap=self.cap, sleep=self.sleep, form=self._form)
            if not r.ok:
                raise HttpError("drive token", r.status)
            self._token = r.json()["access_token"]
        return {"Authorization": f"Bearer {self._token}"}

    def _once(self, method: str, url: str, what: str, headers: Mapping[str, str] | None = None,
              **kw: Any) -> dict[str, Any]:
        r = self.http.request(method, url, headers={**self._auth(), **(headers or {})}, **kw)
        if _retryable(r):
            raise _Transient(f"{what}: HTTP {r.status}")
        if not r.ok:
            raise HttpError(what, r.status)
        return r.json() or {}

    def _retry(self, what: str, op: Callable[[], Any]) -> Any:
        """操作全体を再試行する。作成系は再試行のたびに同名を探し直すので重複しない。"""
        self._auth()
        for i in range(self.retries + 1):
            try:
                return op()
            except (_Transient, TransportError) as exc:
                if i == self.retries:
                    raise MirrorError(f"{what}: {exc}") from None
                log.warning("%s: %s, retry %d/%d", what, exc, i + 1, self.retries)
                self.sleep(min(self.cap, self.backoff * (3 ** i)))
        raise AssertionError("unreachable")

    def _children(self, parent: str, *, folder: bool, name: str | None = None) -> list[dict[str, Any]]:
        q = f"'{_q(parent)}' in parents and trashed = false and mimeType {'=' if folder else '!='} '{FOLDER}'"
        if name is not None:
            q += f" and name = '{_q(name)}'"
        out: list[dict[str, Any]] = []
        token = None
        for _ in range(MAX_PAGES):
            params = {"q": q, "spaces": "drive", "pageSize": 100, "orderBy": "modifiedTime desc",
                      "fields": "nextPageToken, files(id, name, modifiedTime, capabilities(canTrash))"}
            if token:
                params["pageToken"] = token
            body = self._once("GET", FILES_URL, "drive list", params=params)
            out += body.get("files") or []
            token = body.get("nextPageToken")
            if not token:
                out.sort(key=lambda f: str(f.get("modifiedTime") or ""), reverse=True)
                return out
        raise MirrorError("drive list: too many pages")

    def _folder(self, parent: str, name: str) -> str:
        if (parent, name) in self._cache:
            return self._cache[(parent, name)]

        def op() -> str:
            found = self._children(parent, folder=True, name=name)
            if len(found) > 1:
                log.warning("drive: %d folders named %s; using the newest", len(found), name)
            if found:
                return str(found[0]["id"])
            return str(self._once("POST", FILES_URL, "drive create folder", params={"fields": "id"},
                                  json={"name": name, "mimeType": FOLDER, "parents": [parent]})["id"])

        self._cache[(parent, name)] = fid = self._retry(f"drive folder {name}", op)
        return fid

    def _trash(self, file_id: str) -> None:
        self._retry("drive trash", lambda: self._once("PATCH", f"{FILES_URL}/{file_id}", "drive trash",
                                                      params={"fields": "id"}, json={"trashed": True}))

    def put(self, directory: str, name: str, data: bytes, content_type: str) -> None:
        parts = [p for p in directory.split("/") if p]
        if not parts or parts[0] not in self.folders:
            raise MirrorError(f"unknown drive root in {directory}")
        parent = self.folders[parts[0]]
        for p in parts[1:]:
            parent = self._folder(parent, p)
        fields = {"fields": "id,md5Checksum"}

        def op() -> tuple[dict[str, Any], list[str]]:
            found = self._children(parent, folder=False, name=name)
            if found:
                res = self._once("PATCH", f"{UPLOAD_URL}/{found[0]['id']}", "drive update",
                                 headers={"Content-Type": content_type},
                                 params={**fields, "uploadType": "media"}, data=data, timeout=120)
                return res, [str(f["id"]) for f in found[1:]]
            boundary = uuid.uuid4().hex
            meta = json.dumps({"name": name, "parents": [parent], "mimeType": content_type})
            body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{meta}\r\n"
                    f"--{boundary}\r\nContent-Type: {content_type}\r\n\r\n").encode() + data + \
                f"\r\n--{boundary}--\r\n".encode()
            res = self._once("POST", UPLOAD_URL, "drive create",
                             headers={"Content-Type": f"multipart/related; boundary={boundary}"},
                             params={**fields, "uploadType": "multipart"}, data=body, timeout=120)
            return res, []

        res, stale = self._retry(f"drive upload {name}", op)
        md5 = res.get("md5Checksum")
        if md5 and md5 != hashlib.md5(data, usedforsecurity=False).hexdigest():
            raise MirrorError(f"drive upload {name}: checksum mismatch")
        # 古い同名が残ると置換にならないので、消せなければ失敗にする（再送で片付く）。
        for fid in stale:
            log.warning("drive: trashing older duplicate of %s", name)
            self._trash(fid)

    def list_months(self, root: str) -> list[MonthEntry]:
        if root not in self.folders:
            raise MirrorError(f"unknown drive root: {root}")
        items = self._retry("drive list", lambda: self._children(self.folders[root], folder=True))
        return [MonthEntry(root, f["name"], str(f["id"]), (f.get("capabilities") or {}).get("canTrash") is True)
                for f in items if MONTH_RE.match(f.get("name", ""))]

    def delete_month(self, entry: MonthEntry) -> None:
        if not entry.deletable:
            raise MirrorError("drive: canTrash is false")
        try:
            self._trash(entry.handle)
        except HttpError as exc:
            if exc.status != 404:
                raise
