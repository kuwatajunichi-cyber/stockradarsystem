"""Dropbox ミラー（REST API）。"""
from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable, Mapping
from typing import Any

from stockradar.ops.common import env_get
from stockradar.ops.http import RETRYABLE, Http, HttpError, RequestsHttp, Response, with_retry
from stockradar.ops.mirror import MONTH_RE, MirrorError, MonthEntry, physical, require_env

TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"
UPLOAD_URL = "https://content.dropboxapi.com/2/files/upload"
LIST_URL = "https://api.dropboxapi.com/2/files/list_folder"
CONTINUE_URL = "https://api.dropboxapi.com/2/files/list_folder/continue"
DELETE_URL = "https://api.dropboxapi.com/2/files/delete_v2"
MAX_PAGES = 1000


def normalize_base(base: str) -> str:
    """アプリフォルダ権限ではアプリのルートが基準になる。従来と同じ正規化。"""
    base = base.strip()
    if base.startswith("http") or base.startswith("/Apps/stock-radar-system"):
        return ""
    base = base.strip("/")
    return f"/{base}" if base else ""


def _not_found(r: Response) -> bool:
    if r.status != 409:
        return False
    body = r.json_or_none()
    return isinstance(body, dict) and "not_found" in str(body.get("error_summary", "")).split("/")


def _summary(r: Response) -> str:
    body = r.json_or_none()
    return str(body.get("error_summary", ""))[:120] if isinstance(body, dict) else ""


def _retryable(r: Response) -> bool:
    return r.status in RETRYABLE or (r.status == 409 and "too_many_write_operations" in _summary(r))


class DropboxMirror:
    def __init__(self, app_key: str, app_secret: str, refresh_token: str, cfg: Mapping[str, Any], *,
                 base_folder: str = "", http: Http | None = None, sleep: Callable[[float], None] = time.sleep):
        self._basic = base64.b64encode(f"{app_key}:{app_secret}".encode()).decode()
        self._refresh = refresh_token
        self.cfg = cfg
        self.base = normalize_base(base_folder)
        self.http = http or RequestsHttp()
        self.sleep = sleep
        self._token: str | None = None
        opts = cfg.get("dropbox") or {}
        self._retry: dict[str, Any] = {"retries": int(opts.get("retries", 8)),
                                       "backoff": float(opts.get("backoff_seconds", 1)),
                                       "cap": float(opts.get("backoff_cap_seconds", 30)),
                                       "sleep": sleep, "retryable": _retryable}

    @classmethod
    def from_env(cls, env: Mapping[str, str], cfg: Mapping[str, Any], **kw: Any) -> "DropboxMirror":
        key, secret, refresh = require_env(env, "DROPBOX_APP_KEY", "DROPBOX_APP_SECRET", "DROPBOX_REFRESH_TOKEN")
        base = env_get(env, "DROPBOX_BASE_FOLDER") or str((cfg.get("dropbox") or {}).get("base_folder") or "")
        return cls(key, secret, refresh, cfg, base_folder=base, **kw)

    def _auth(self) -> dict[str, str]:
        if self._token is None:
            r = with_retry(self.http, "POST", TOKEN_URL, what="dropbox token", **self._retry,
                           headers={"Authorization": f"Basic {self._basic}"},
                           form={"grant_type": "refresh_token", "refresh_token": self._refresh})
            if not r.ok:
                raise HttpError("dropbox token", r.status)
            self._token = r.json()["access_token"]
        return {"Authorization": f"Bearer {self._token}"}

    def _path(self, logical: str) -> str:
        return f"{self.base}/{physical(logical, self.cfg).strip('/')}"

    def _call(self, url: str, what: str, body: dict[str, Any]) -> Response:
        return with_retry(self.http, "POST", url, what=what, headers=self._auth(), json=body, timeout=60,
                          **self._retry)

    def put(self, directory: str, name: str, data: bytes, content_type: str) -> None:
        arg = json.dumps({"path": f"{self._path(directory)}/{name}", "mode": "overwrite"})
        r = with_retry(self.http, "POST", UPLOAD_URL, what="dropbox upload", data=data, timeout=120, **self._retry,
                       headers={**self._auth(), "Dropbox-API-Arg": arg, "Content-Type": "application/octet-stream"})
        if r.status != 200:
            raise HttpError("dropbox upload", r.status, _summary(r))

    def list_months(self, root: str) -> list[MonthEntry]:
        base = self._path(root)
        r = self._call(LIST_URL, "dropbox list", {"path": base, "recursive": False})
        if _not_found(r):
            return []
        out: list[MonthEntry] = []
        for _ in range(MAX_PAGES):
            if r.status != 200:
                raise HttpError("dropbox list", r.status, _summary(r))
            body = r.json()
            for e in body.get("entries") or []:
                name = e.get("name", "")
                if e.get(".tag") == "folder" and MONTH_RE.match(name):
                    out.append(MonthEntry(root, name, f"{base}/{name}"))
            if not body.get("has_more"):
                return out
            r = self._call(CONTINUE_URL, "dropbox list", {"cursor": body["cursor"]})
        raise MirrorError("dropbox list: too many pages")

    def delete_month(self, entry: MonthEntry) -> None:
        r = self._call(DELETE_URL, "dropbox delete", {"path": entry.handle})
        if r.status != 200 and not _not_found(r):
            raise HttpError("dropbox delete", r.status, _summary(r))
