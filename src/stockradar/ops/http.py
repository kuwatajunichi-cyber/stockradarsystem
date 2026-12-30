"""ops 用の HTTP 境界と再試行。例外文に URL や資格情報を含めない。"""
from __future__ import annotations

import json as jsonlib
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlencode

from stockradar.ops.common import log

RETRYABLE = frozenset({429, 500, 502, 503, 504})


class TransportError(Exception):
    """接続断・タイムアウト。"""


class HttpError(Exception):
    def __init__(self, what: str, status: int, detail: str = ""):
        super().__init__(f"{what}: HTTP {status}" + (f" {detail}" if detail else ""))
        self.status = status


@dataclass
class Response:
    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.headers = {k.lower(): v for k, v in self.headers.items()}

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self) -> Any:
        return jsonlib.loads(self.body) if self.body else None

    def json_or_none(self) -> Any:
        try:
            return self.json()
        except ValueError:
            return None


class Http(Protocol):
    def request(self, method: str, url: str, *, headers: Mapping[str, str] | None = None,
                params: Mapping[str, Any] | None = None, json: Any = None, data: bytes | None = None,
                form: Mapping[str, str] | None = None, timeout: float = 30.0) -> Response: ...


class RequestsHttp:
    def __init__(self) -> None:
        import requests

        self._session = requests.Session()
        self._errors = requests.RequestException

    def request(self, method: str, url: str, *, headers: Mapping[str, str] | None = None,
                params: Mapping[str, Any] | None = None, json: Any = None, data: bytes | None = None,
                form: Mapping[str, str] | None = None, timeout: float = 30.0) -> Response:
        try:
            r = self._session.request(method, url, headers=dict(headers or {}), params=dict(params or {}) or None,
                                      json=json, data=dict(form) if form is not None else data, timeout=timeout,
                                      allow_redirects=False)
        except self._errors as exc:
            raise TransportError(type(exc).__name__) from None
        return Response(r.status_code, r.content, dict(r.headers))


def _default_retryable(r: Response) -> bool:
    return r.status in RETRYABLE


def with_retry(http: Http, method: str, url: str, *, what: str, retries: int = 3, backoff: float = 1.0,
               cap: float = 30.0, sleep: Callable[[float], None] = time.sleep,
               retryable: Callable[[Response], bool] = _default_retryable, **kw: Any) -> Response:
    """一時障害を指数バックオフで再試行し、最後の応答を返す。"""
    for i in range(retries + 1):
        delay = min(cap, backoff * (2 ** i))
        try:
            r = http.request(method, url, **kw)
        except TransportError as exc:
            if i == retries:
                raise
            log.warning("%s: %s, retry %d/%d", what, exc, i + 1, retries)
        else:
            if i == retries or not retryable(r):
                return r
            try:
                delay = min(cap, max(delay, float(r.headers.get("retry-after", 0))))
            except ValueError:
                log.info("%s: ignoring non-numeric Retry-After", what)
            log.warning("%s: HTTP %d, retry %d/%d", what, r.status, i + 1, retries)
        sleep(delay)
    raise AssertionError("unreachable")


def json_response(status: int, obj: Any = None, headers: dict[str, str] | None = None) -> Response:
    return Response(status, b"" if obj is None else jsonlib.dumps(obj).encode(), headers or {})


@dataclass
class Call:
    method: str
    url: str
    headers: dict[str, str]
    params: dict[str, Any]
    json: Any
    data: bytes | None
    form: dict[str, str] | None

    @property
    def full_url(self) -> str:
        return f"{self.url}?{urlencode(self.params)}" if self.params else self.url


class FakeHttp:
    """テスト用。handler(Call) -> Response。handler が TransportError を送出してもよい。"""

    def __init__(self, handler: Callable[[Call], Response]):
        self.handler = handler
        self.calls: list[Call] = []

    def request(self, method: str, url: str, *, headers: Mapping[str, str] | None = None,
                params: Mapping[str, Any] | None = None, json: Any = None, data: bytes | None = None,
                form: Mapping[str, str] | None = None, timeout: float = 30.0) -> Response:
        call = Call(method, url, dict(headers or {}), dict(params or {}), json, data,
                    dict(form) if form is not None else None)
        self.calls.append(call)
        return self.handler(call)
