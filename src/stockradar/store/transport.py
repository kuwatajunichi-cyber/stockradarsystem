"""RPC 呼出しの通信路。本番は PostgREST、テストは psycopg。どちらも JSON の値をやり取りする。"""
from __future__ import annotations

import json
import math
import re
import threading
from collections.abc import Mapping
from typing import Any, Protocol

from stockradar.store.api import ConflictError, StorageError

_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")


class TransientError(StorageError):
    """結果が不明な失敗（通信断、5xx、直列化失敗など）。冪等な呼出しは再試行してよい。"""


class Transport(Protocol):
    def call(self, name: str, params: Mapping[str, Any]) -> Any: ...


def to_json(obj: Any) -> Any:
    """jsonb に入る値へ直す。NaN/Inf は null、NUL 文字は除く。"""
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, str):
        return obj.replace("\x00", "") if "\x00" in obj else obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Mapping):
        return {str(k): to_json(v) for k, v in obj.items()}
    if isinstance(obj, (set, frozenset)):
        return [to_json(v) for v in sorted(obj, key=str)]
    if isinstance(obj, (list, tuple)):
        return [to_json(v) for v in obj]
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    if hasattr(obj, "tolist"):  # numpy
        return to_json(obj.tolist())
    if hasattr(obj, "to_dict"):
        return to_json(obj.to_dict())
    return str(obj)


def map_error(name: str, code: str, message: str) -> StorageError | ConflictError:
    code = code or ""
    msg = (message or "")[:500]
    if code == "SR409" or msg.startswith("storage_conflict:"):
        return ConflictError(msg.removeprefix("storage_conflict:").strip(), {"rpc": name})
    data = {"rpc": name, "sqlstate": code}
    text = f"{name}: {msg.removeprefix('storage_error:').strip()}"
    if code.startswith(("08", "40", "53", "57P")) or code in ("55P03", "57014"):
        return TransientError(text, data)
    return StorageError(text, data)


def _check_name(name: str) -> str:
    if not _NAME.match(name or ""):
        raise StorageError(f"invalid rpc name: {name!r}")
    return name


class PostgrestTransport:
    def __init__(self, url: str, key: str, *, client: Any = None, timeout: float = 150.0):
        import httpx

        if not url.startswith("https://") and client is None:
            raise StorageError("SUPABASE_URL must be an https URL")
        self._base = url.rstrip("/") + "/rest/v1/rpc/"
        self._httpx = httpx
        self._client = client or httpx.Client(timeout=httpx.Timeout(timeout, connect=15.0))
        self._headers = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def call(self, name: str, params: Mapping[str, Any]) -> Any:
        body = json.dumps(to_json(dict(params)), ensure_ascii=False, allow_nan=False).encode("utf-8")
        try:
            r = self._client.post(self._base + _check_name(name), content=body, headers=self._headers)
        except self._httpx.HTTPError as exc:
            raise TransientError(f"{name}: {type(exc).__name__}", {"rpc": name}) from None
        if r.status_code < 300:
            if not r.content:
                return None
            try:
                return r.json()
            except ValueError:
                raise TransientError(f"{name}: invalid response body", {"rpc": name}) from None
        try:
            err = r.json()
        except ValueError:
            err = {}
        if not isinstance(err, dict):
            err = {}
        code, msg = str(err.get("code") or ""), str(err.get("message") or f"HTTP {r.status_code}")
        gateway = r.status_code in (408, 425, 429, 502, 503, 504) or code.startswith("PGRST00")
        if code and not gateway:
            raise map_error(name, code, msg)
        if gateway or r.status_code >= 500:
            raise TransientError(f"{name}: HTTP {r.status_code}", {"rpc": name, "status": r.status_code})
        raise StorageError(f"{name}: HTTP {r.status_code} {msg[:300]}", {"rpc": name, "status": r.status_code})

    def close(self) -> None:
        self._client.close()


class PsycopgTransport:
    """PostgREST と同じ規則で関数を呼ぶ（テスト用）。既定では service_role の権限で動く。"""

    def __init__(self, dsn: str, role: str | None = "service_role"):
        import psycopg

        self._pg = psycopg
        self._conn = psycopg.connect(dsn, autocommit=True)
        self._conn.execute("SET TIME ZONE 'UTC'")
        if role:
            self._conn.execute(f'SET ROLE "{_check_name(role)}"')
        self._sigs: dict[str, list[tuple[dict[str, str], int, str, bool]]] = {}
        self._lock = threading.Lock()

    def _signatures(self, name: str) -> list[tuple[dict[str, str], int, str, bool]]:
        if name not in self._sigs:
            rows = self._conn.execute(
                """SELECT coalesce(p.proargnames, '{}'), p.proargmodes::text[],
                          ARRAY(SELECT format_type(t, NULL) FROM unnest(coalesce(p.proallargtypes, p.proargtypes::oid[]))
                                WITH ORDINALITY u(t, i) ORDER BY i),
                          p.pronargs, p.pronargdefaults, format_type(p.prorettype, NULL), p.proretset
                   FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname = %s""",
                (name,)).fetchall()
            sigs = []
            for names, modes, types, _, ndef, ret, retset in rows:
                modes = modes or ["i"] * len(types)
                args = {n: t for n, m, t in zip(names, modes, types, strict=False) if m in ("i", "b", "v")}
                sigs.append((args, ndef, ret, retset))
            self._sigs[name] = sigs
        return self._sigs[name]

    def call(self, name: str, params: Mapping[str, Any]) -> Any:
        _check_name(name)
        values = to_json(dict(params))
        with self._lock:
            try:
                return self._call(name, values)
            except self._pg.Error as exc:
                if not exc.sqlstate:
                    raise TransientError(f"{name}: {type(exc).__name__}", {"rpc": name}) from exc
                raise map_error(name, exc.sqlstate, exc.diag.message_primary or str(exc)) from exc

    def _call(self, name: str, values: dict[str, Any]) -> Any:
        cands = []
        for args, ndef, ret, retset in self._signatures(name):
            required = list(args)[:len(args) - ndef]
            if set(values) <= set(args) and set(required) <= set(values):
                cands.append((args, ret, retset))
        if len(cands) != 1:
            raise StorageError(f"{name}: no unique function for parameters {sorted(values)}", {"rpc": name})
        args, ret, retset = cands[0]
        parts, bind = [], []
        for k, v in values.items():
            t = args[k]
            if v is None:
                parts.append(f'"{k}" => NULL::{t}')
                continue
            if t in ("json", "jsonb"):
                parts.append(f'"{k}" => %s::{t}')
                bind.append(json.dumps(v, ensure_ascii=False))
            elif t.endswith("[]"):
                parts.append(f'"{k}" => ARRAY(SELECT jsonb_array_elements_text(%s::jsonb))::{t}')
                bind.append(json.dumps(v))
            else:
                parts.append(f'"{k}" => %s::{t}')
                bind.append(v if isinstance(v, str) else json.dumps(v))
        call = f'public."{name}"({", ".join(parts)})'
        if retset:
            row = self._conn.execute(f"SELECT coalesce(jsonb_agg(to_jsonb(r)), '[]') FROM {call} r", bind).fetchone()
        elif ret == "void":
            self._conn.execute(f"SELECT {call}", bind)
            return None
        else:
            row = self._conn.execute(f"SELECT to_jsonb({call})", bind).fetchone()
        return row[0] if row else None

    def close(self) -> None:
        self._conn.close()
