"""JPX ページ取得の入出力境界。"""
from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol
from urllib.parse import urlsplit

from stockradar.core.outcome import PipelineError
from stockradar.selection.config import HttpConfig


class FetchError(Exception):
    """通信の失敗。"""


class BytesFetcher(Protocol):
    def __call__(self, url: str) -> bytes: ...


def as_fetcher(fetcher: Any) -> BytesFetcher:
    """callable(url) か .get(url) を持つものを受け付ける。"""
    if callable(fetcher):
        return fetcher
    get = getattr(fetcher, "get", None)
    if callable(get):
        return get
    raise TypeError("fetcher must be callable or have .get(url)")


def fetch_bytes(fetcher: BytesFetcher, url: str) -> bytes:
    try:
        data: Any = fetcher(url)
    except FetchError:
        raise
    except Exception as e:  # 注入された取得関数の例外はすべて通信失敗として扱う
        raise FetchError(f"{url}: {type(e).__name__}: {e}") from e
    if isinstance(data, str):
        return data.encode("utf-8")
    if not isinstance(data, (bytes, bytearray)):
        raise FetchError(f"{url}: unexpected response type {type(data).__name__}")
    return bytes(data)


class HttpBytesFetcher:
    """許可ホストだけに接続し、一時的な失敗を再試行する。"""

    def __init__(self, cfg: HttpConfig, *, get: Callable[..., Any] | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.cfg = cfg
        self._get = get
        self._sleep = sleep

    def __call__(self, url: str) -> bytes:
        import requests

        p = urlsplit(url)
        if p.scheme != "https" or p.netloc not in self.cfg.allowed_hosts:
            raise FetchError(f"host not allowed: {url}")
        get = self._get or requests.get
        last = ""
        for attempt in range(self.cfg.retries + 1):
            if attempt:
                self._sleep(self.cfg.backoff_sec * attempt)
            try:
                resp = get(url, timeout=self.cfg.timeout_sec)
            except requests.RequestException as e:
                last = f"{type(e).__name__}: {e}"
                continue
            final = urlsplit(str(getattr(resp, "url", url) or url))
            if final.netloc not in self.cfg.allowed_hosts:
                raise FetchError(f"redirected to disallowed host: {final.netloc}")
            status = int(resp.status_code)
            if status == 200:
                return bytes(resp.content)
            last = f"HTTP {status}"
            if status < 500 and status != 429:
                break
        raise FetchError(f"{url}: {last}")


def live_fetcher(cfg: HttpConfig) -> HttpBytesFetcher:
    """データ源台帳で jpx の利用が許されていることを確かめてから本番用の取得器を作る。"""
    from stockradar.events.registry import require_source

    src = require_source("jpx")
    extra = sorted(set(cfg.allowed_hosts) - set(src.hosts))
    if extra:
        raise PipelineError("preflight_failed", f"hosts not registered for jpx: {extra}")
    return HttpBytesFetcher(cfg)


class FakeFetcher:
    """URL -> 本文（または例外）の対応表。"""

    def __init__(self, pages: Mapping[str, bytes | str | Exception]):
        self.pages = dict(pages)
        self.calls: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        v = self.pages.get(url)
        if v is None:
            raise FetchError(f"{url}: HTTP 404")
        if isinstance(v, Exception):
            raise v
        return v.encode("utf-8") if isinstance(v, str) else v
