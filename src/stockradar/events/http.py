"""間隔制御・再試行・時間予算・遮断検知を備えた共通 HTTP クライアント。

アクセス拒否や確認画面を検知したホストは、その実行中は二度と呼ばない。回避は行わない。
"""
from __future__ import annotations

import logging
import random
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from stockradar.events.config import HttpConfig
from stockradar.events.registry import https_host

log = logging.getLogger(__name__)

BLOCKED = "blocked"
FAILED = "failed"
NOT_FOUND = "not_found"
BUDGET = "budget"
CIRCUIT = "circuit_open"

_BLOCK_STATUS = frozenset({401, 403, 405, 451})
_RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
# 確認画面に固有の印。通常ページにも入りうる SDK 読込だけでは判定しない。
_CHALLENGE_MARKERS = (
    b"gokuprops", b"awswafcookiedomainlist", b"captcha.awswaf.com", b"captcha-container",
    b"_cf_chl_opt", b"cf-chl-", b"<title>just a moment", b"<title>attention required",
    b"<title>access denied", b"<title>human verification", b"px-captcha", b"captcha-delivery.com",
    b"_incapsula_resource", b"verify that you're not a robot", b"verify you are human",
)
_CHALLENGE_MAX_BYTES = 60_000


class FetchError(Exception):
    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.detail = detail


class TransportError(Exception):
    """タイムアウトや接続断など、再試行できる通信エラー。"""


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)
    url: str = ""

    def header(self, name: str) -> str:
        return self.headers.get(name.lower(), "")

    def text(self) -> str:
        """UTF-8 として厳密に復号する。"""
        try:
            return self.body.decode("utf-8-sig")
        except UnicodeDecodeError as e:
            raise FetchError(FAILED, "response is not valid utf-8") from e


class Transport(Protocol):
    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> Response: ...


class RequestsTransport:
    """requests.Session を使い回す。転送は HttpClient が検査するため自動追跡しない。"""

    def __init__(self, max_bytes: int = 5_000_000):
        import requests

        self._requests = requests
        self._session = requests.Session()
        self._max = max_bytes

    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> Response:
        try:
            with self._session.get(url, headers=dict(headers), timeout=timeout, allow_redirects=False,
                                   stream=True) as r:
                chunks, size = [], 0
                for chunk in r.iter_content(65536):
                    size += len(chunk)
                    if size > self._max:
                        raise FetchError(FAILED, "response too large")
                    chunks.append(chunk)
                return Response(r.status_code, b"".join(chunks), {k.lower(): v for k, v in r.headers.items()}, url)
        except self._requests.RequestException as e:
            # 例外文には URL やヘッダーが入りうるので型名だけを残す。
            raise TransportError(type(e).__name__) from None


class FakeTransport:
    """テスト用。handler(url) は Response か例外を返す。"""

    def __init__(self, handler: Callable[[str], Response | Exception] | Mapping[str, Response | Exception]):
        self._handler = handler if callable(handler) else (lambda u: handler.get(u, Response(404)))
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get(self, url: str, headers: Mapping[str, str], timeout: float) -> Response:
        self.calls.append((url, dict(headers)))
        r = self._handler(url)
        if isinstance(r, Exception):
            raise r
        return Response(r.status, r.body, {k.lower(): v for k, v in r.headers.items()}, url)

    @property
    def urls(self) -> list[str]:
        return [u for u, _ in self.calls]


def detect_block(resp: Response) -> str | None:
    """アクセス拒否・確認画面なら理由を返す。"""
    waf = resp.header("x-amzn-waf-action")
    if waf:
        return f"http {resp.status} x-amzn-waf-action={re.sub(r'[^a-z_-]', '', waf.lower())[:20]}"
    if resp.header("cf-mitigated").lower() == "challenge":
        return f"http {resp.status} cf-mitigated=challenge"
    if resp.status in _BLOCK_STATUS:
        return f"http {resp.status}"
    if len(resp.body) <= _CHALLENGE_MAX_BYTES:
        low = resp.body.lower()
        for m in _CHALLENGE_MARKERS:
            if m in low:
                return f"http {resp.status} challenge page"
    if resp.status == 202:
        return "http 202 unexpected"
    return None


def parse_retry_after(value: str, now: datetime | None = None) -> float | None:
    value = value.strip()
    if not value:
        return None
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - (now or datetime.now(timezone.utc))).total_seconds())


@dataclass
class _Host:
    interval: float = 0.0
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    budget: float | None = None
    started: float | None = None
    last: float | None = None
    failures: int = 0
    stopped: FetchError | None = None
    requests: int = 0


class HttpClient:
    def __init__(self, transport: Transport, config: HttpConfig | None = None, *,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 jitter: Callable[[], float] = random.random):
        self.transport = transport
        self.config = config or HttpConfig()
        self._clock, self._sleep, self._jitter = clock, sleep, jitter
        self._hosts: dict[str, _Host] = {}
        self._deadline: float | None = None
        self.max_requests: int | None = None
        self.total_requests = 0

    def register(self, host: str, *, interval: float, headers: Mapping[str, str] | None = None,
                 budget: float | None = None) -> None:
        """通信を許すホストを登録する。headers はこのホストにだけ送る。"""
        h = self._hosts.setdefault(host.lower(), _Host())
        h.interval = max(h.interval, interval)
        h.headers.update(headers or {})
        h.budget = budget

    def start_run(self, max_requests: int | None = None) -> None:
        """時間予算を開始する。遮断と回路遮断の状態はクライアントの寿命の間保つ。"""
        self._deadline = self._clock() + self.config.budget_seconds
        self.max_requests = None if max_requests is None else self.total_requests + max_requests
        for h in self._hosts.values():
            h.started = None

    def requests_for(self, hosts: Iterable[str]) -> int:
        return sum(self._hosts[h].requests for h in hosts if h in self._hosts)

    def stopped(self, host: str) -> FetchError | None:
        h = self._hosts.get(host)
        return h.stopped if h else None

    def stop(self, host: str, kind: str, detail: str) -> None:
        h = self._hosts.get(host)
        if h and (h.stopped is None or kind == BLOCKED):
            h.stopped = FetchError(kind, detail)

    def stopped_hosts(self) -> dict[str, list[str]]:
        return {k: [h.stopped.kind, h.stopped.detail] for k, h in self._hosts.items() if h.stopped}

    def report(self, host: str, ok: bool, detail: str = "") -> None:
        """解析結果も含めた成否を回路遮断器に伝える。"""
        h = self._hosts[host]
        if ok:
            h.failures = 0
            return
        h.failures += 1
        if h.failures >= self.config.circuit_breaker_failures and h.stopped is None:
            h.stopped = FetchError(CIRCUIT, f"{h.failures} consecutive failures ({detail})")
            log.warning("events: circuit opened for %s: %s", host, detail)

    def _remaining(self, h: _Host) -> float:
        now = self._clock()
        if self._deadline is None:
            self._deadline = now + self.config.budget_seconds
        left = self._deadline - now
        if h.budget is not None:
            if h.started is None:
                h.started = now
            left = min(left, h.started + h.budget - now)
        return left

    def _wait(self, h: _Host, seconds: float) -> None:
        if seconds >= self._remaining(h):
            raise FetchError(BUDGET, "time budget exhausted")
        if seconds > 0:
            self._sleep(seconds)

    def _once(self, host: str, h: _Host, url: str) -> Response:
        if h.stopped:
            raise FetchError(h.stopped.kind, h.stopped.detail)
        if self.max_requests is not None and self.total_requests >= self.max_requests:
            raise FetchError(BUDGET, "request limit reached")
        wait = 0.0 if h.last is None else h.last + h.interval - self._clock()
        self._wait(h, max(0.0, wait))
        headers = {"User-Agent": self.config.user_agent, "Accept": "text/html,application/json;q=0.9,*/*;q=0.5",
                   "Accept-Language": "ja", **h.headers}
        h.last = self._clock()
        h.requests += 1
        self.total_requests += 1
        return self.transport.get(url, headers, max(1.0, min(self.config.timeout_seconds, self._remaining(h))))

    def get(self, url: str) -> Response:
        """200 応答を返す。それ以外は FetchError。"""
        host = https_host(url)
        if host is None or host not in self._hosts:
            raise FetchError(FAILED, "host not allowed")
        h = self._hosts[host]
        current, hops, attempt = url, 0, 0
        while True:
            retry_after: float | None = None
            try:
                resp = self._once(host, h, current)
            except TransportError as e:
                problem = f"transport error {e}"
            else:
                block = detect_block(resp)
                if block:
                    h.stopped = FetchError(BLOCKED, block)
                    log.warning("events: access blocked by %s (%s); stopping requests to this host", host, block)
                    raise FetchError(BLOCKED, block)
                if resp.status == 200:
                    return resp
                if resp.status in (301, 302, 303, 307, 308):
                    nxt = urljoin(current, resp.header("location"))
                    a, b = urlsplit(current), urlsplit(nxt)
                    # 同じホスト・同じパスへの転送（末尾スラッシュ等）だけ追う。
                    if hops >= 3 or https_host(nxt) != host or a.path.rstrip("/") != b.path.rstrip("/"):
                        raise FetchError(NOT_FOUND, f"redirected away (http {resp.status})")
                    current, hops = nxt, hops + 1
                    continue
                if resp.status in (404, 410):
                    raise FetchError(NOT_FOUND, f"http {resp.status}")
                problem = f"http {resp.status}"
                if resp.status not in _RETRY_STATUS:
                    self.report(host, False, problem)
                    raise FetchError(FAILED, problem)
                retry_after = parse_retry_after(resp.header("retry-after"))
                if retry_after is not None and retry_after > self.config.retry_after_max_seconds:
                    self.stop(host, CIRCUIT, f"{problem} retry-after {retry_after:.0f}s")
                    raise FetchError(FAILED, f"{problem} retry-after too long")
            if attempt >= self.config.max_retries:
                self.report(host, False, problem)
                if problem == "http 429":
                    self.stop(host, CIRCUIT, "rate limited")
                raise FetchError(FAILED, problem)
            delay = min(self.config.backoff_max_seconds, self.config.backoff_base_seconds * 2 ** attempt)
            delay += self._jitter() * self.config.backoff_base_seconds
            if retry_after is not None:
                delay = max(delay, retry_after)
            self._wait(h, delay)
            attempt += 1
