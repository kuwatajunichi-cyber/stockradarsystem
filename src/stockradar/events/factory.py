"""設定と環境変数から提供元を組み立てる。"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import date
from pathlib import Path

from stockradar.core.outcome import PipelineError
from stockradar.events.config import EventsConfig, SourceConfig
from stockradar.events.fake import DisabledSource
from stockradar.events.http import HttpClient, RequestsTransport, Transport
from stockradar.events.importer import ChainedSource, DirImportStore, FeedImportStore, ImportSource, ImportStore
from stockradar.events.model import EventSource
from stockradar.events.registry import Registry, https_host
from stockradar.events.sources import KabutanSource, TdnetSource

ADAPTERS: dict[str, type[TdnetSource] | type[KabutanSource]] = {"tdnet": TdnetSource, "kabutan": KabutanSource}

# 提供元発行の資格情報に使えないヘッダー（偽装・回避につながるもの）。
_FORBIDDEN_HEADERS = frozenset({"user-agent", "cookie", "host", "referer", "origin", "forwarded", "via",
                                "x-real-ip", "true-client-ip", "client-ip", "x-client-ip", "x-originating-ip",
                                "x-aws-waf-token", "x-amzn-waf-action", "cf-connecting-ip"})
_FORBIDDEN_PREFIX = ("x-forwarded", "sec-", "proxy-")


def _fail(detail: str) -> PipelineError:
    return PipelineError("preflight_failed", f"events: {detail}")


def env_name(source: str, suffix: str) -> str:
    return f"EVENTS_{source.upper()}_{suffix}"


def disabled_sources(cfg: EventsConfig, env: Mapping[str, str]) -> set[str]:
    off = {n for n, s in cfg.sources.items() if not s.enabled}
    for n in (x.strip().lower() for x in env.get("EVENTS_DISABLED_SOURCES", "").split(",")):
        if not n:
            continue
        if n == "all":
            off |= set(cfg.sources)
        elif n in cfg.sources:
            off.add(n)
        else:
            raise _fail(f"EVENTS_DISABLED_SOURCES names unknown source {n!r}")
    return off


def _auth(source: str, env: Mapping[str, str]) -> dict[str, str]:
    name = env.get(env_name(source, "AUTH_HEADER_NAME"), "").strip()
    value = env.get(env_name(source, "AUTH_HEADER_VALUE"), "").strip()
    if not name and not value:
        return {}
    if not name or not value:
        raise _fail(f"{source}: both AUTH_HEADER_NAME and AUTH_HEADER_VALUE are required")
    low = name.lower()
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", name) or low in _FORBIDDEN_HEADERS or low.startswith(
            _FORBIDDEN_PREFIX):
        raise _fail(f"{source}: header name not allowed")
    if any(ch in value for ch in "\r\n"):
        raise _fail(f"{source}: invalid header value")
    return {name: value}


def _endpoint(source: str, suffix: str, env: Mapping[str, str], allowed: frozenset[str]) -> str:
    url = env.get(env_name(source, suffix), "").strip()
    if url and https_host(url) not in allowed:
        raise _fail(f"{env_name(source, suffix)} must be https on a host registered for {source}")
    return url


def _plan(s: SourceConfig, registry: Registry, today: date | None, env: Mapping[str, str],
          has_dir: bool) -> tuple[dict[str, str], str, str]:
    reg = registry.require(s.name, today)
    if s.name not in ADAPTERS:
        raise _fail(f"no adapter for {s.name}")
    if https_host(s.base_url) not in reg.allowed_hosts:
        raise _fail(f"{s.name}: base_url host is not registered")
    endpoint = _endpoint(s.name, "ENDPOINT", env, reg.hosts)
    feed = _endpoint(s.name, "FEED_URL", env, reg.hosts)
    if s.mode == "import" and not (has_dir or feed):
        raise _fail(f"{s.name}: mode=import requires an import directory or feed URL")
    return _auth(s.name, env), endpoint, feed


def build_sources(cfg: EventsConfig, registry: Registry, *, today: date | None = None,
                  env: Mapping[str, str] | None = None, transport: Transport | None = None,
                  client: HttpClient | None = None) -> list[EventSource]:
    """事前検査を済ませてから提供元を作る。通信はまだ行わない。"""
    env = os.environ if env is None else env
    off = disabled_sources(cfg, env)
    imp_dir = env.get("EVENTS_IMPORT_DIR", "").strip() or cfg.import_dir
    plans = {n: _plan(s, registry, today, env, bool(imp_dir)) for n, s in cfg.sources.items() if n not in off}
    if plans and client is None:
        client = HttpClient(transport or RequestsTransport(cfg.http.max_response_bytes), cfg.http)
    shared_dir = DirImportStore(Path(imp_dir), cfg.import_max_bytes) if imp_dir else None
    out: list[EventSource] = []
    for n, s in cfg.sources.items():
        if n in off:
            out.append(DisabledSource(n))
            continue
        assert client is not None
        auth, endpoint, feed = plans[n]
        stores: list[ImportStore] = []
        if s.mode != "direct":
            if shared_dir:
                stores.append(shared_dir)
            if feed:
                client.register(https_host(feed) or "", interval=s.min_interval_seconds, headers=auth,
                                budget=s.budget_seconds)
                stores.append(FeedImportStore(client, feed))
        if s.mode == "import":
            out.append(ImportSource(n, stores))
            continue
        # フィード用の資格情報は公開サイトへ送らない。
        direct = ADAPTERS[n](client, s, base_url=endpoint or None, headers={} if feed and not endpoint else auth)
        out.append(ChainedSource(ImportSource(n, stores), direct) if stores else direct)
    return out


def clients_of(sources: list[EventSource]) -> list[HttpClient]:
    found: list[HttpClient] = []

    def visit(o: object) -> None:
        c = getattr(o, "client", None)
        if isinstance(c, HttpClient) and c not in found:
            found.append(c)
        for attr in ("primary", "secondary"):
            if hasattr(o, attr):
                visit(getattr(o, attr))
        for st in getattr(o, "stores", ()):
            visit(st)

    for s in sources:
        visit(s)
    return found
