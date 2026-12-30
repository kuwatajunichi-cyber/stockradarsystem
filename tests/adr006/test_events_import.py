from __future__ import annotations

import copy
import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from stockradar.core.codec import sha256
from stockradar.core.outcome import PipelineError
from stockradar.core.settings import load_config
from stockradar.events import api
from stockradar.events.cache import EventCache
from stockradar.events.config import load_events_config
from stockradar.events.factory import build_sources
from stockradar.events.fake import FakeSource
from stockradar.events.http import FakeTransport, HttpClient, Response
from stockradar.events.importer import ChainedSource, ImportFormatError, ImportSource, MemoryImportStore, parse_batch
from stockradar.events.model import FetchStatus
from stockradar.events.registry import load_registry

pytestmark = pytest.mark.unit
FIX = Path(__file__).parents[1] / "fixtures" / "adr006" / "events"
D = date(2026, 12, 14)
CFG = load_events_config()
DATA = (FIX / "import_kabutan.jsonl").read_bytes()


def batch(start="2026-11-20", end="2026-12-14", codes="*", events=(), **extra):
    head = {"type": "coverage", "source": "kabutan", "start": start, "end": end, "codes": codes,
            "count": len(events), "channel": "test", **extra}
    return "\n".join(json.dumps(x) for x in [head, *events]).encode()


def ev(**kw):
    return {"code": "9999", "published_at": "2026-12-10T10:00:00", "title": "t", **kw}


def fetch(files, codes=("9999", "999A")):
    return ImportSource("kabutan", MemoryImportStore(files)).fetch(CFG.request(codes, D, D), EventCache())


def test_import_complete():
    res = fetch({"a.jsonl": DATA})
    assert res.status == FetchStatus.COMPLETE and len(res.events) == 2
    assert res.events[1].published_at == "2026-12-11T15:30:00"
    assert res.events[1].event_type == "partnership"
    assert res.extra["channels"] == ["synthetic-feed"]


def test_import_coverage_rules():
    res = fetch({"a": DATA}, ("9999", "1111"))
    assert res.status == FetchStatus.PARTIAL and res.status_for("1111") == FetchStatus.FAILED
    assert fetch({"a": batch(end="2026-12-14T15:00:00")}).status == FetchStatus.PARTIAL
    assert fetch({"a": batch(end="2026-12-01"), "b": batch(start="2026-12-02")}).status == FetchStatus.COMPLETE
    assert fetch({"a": batch(end="2026-12-01"), "b": batch(start="2026-12-03")}).status == FetchStatus.PARTIAL
    assert fetch({}).status == FetchStatus.FAILED


def test_import_integrity():
    assert fetch({"a": batch(events=[ev()], count=2)}).status == FetchStatus.TRUNCATED
    body = json.dumps(ev()).encode()
    assert fetch({"a": batch(events=[ev()], sha256=sha256(body))}).status == FetchStatus.COMPLETE
    assert fetch({"a": batch(events=[ev()], sha256="0" * 64)}).status == FetchStatus.TRUNCATED
    assert fetch({"a": b"not json"}).status == FetchStatus.FAILED


@pytest.mark.parametrize("data", [
    batch(events=[ev(code=9999)]),
    batch(events=[ev(published_at="2026-10-01T00:00:00")]),
    batch(codes=["1111"], events=[ev()]),
    batch(events=[ev(source="tdnet")]),
    batch(events=[ev(title="")]),
    batch(channel=""),
    json.dumps(ev()).encode(),
])
def test_import_rejects_invalid(data):
    with pytest.raises(ImportFormatError):
        parse_batch("x", data)


def test_chain_fetches_only_missing():
    direct = FakeSource("kabutan")
    src = ChainedSource(ImportSource("kabutan", MemoryImportStore({"a": DATA})), direct)
    res = src.fetch(CFG.request(("9999",), D, D), EventCache())
    assert res.status == FetchStatus.COMPLETE and direct.calls == []
    res = src.fetch(CFG.request(("9999", "1111"), D, D), EventCache())
    assert res.status == FetchStatus.COMPLETE and direct.calls[0].codes == ("1111",)

    blocked = ChainedSource(ImportSource("kabutan", MemoryImportStore({"a": DATA})),
                            FakeSource("kabutan", status="blocked"))
    res = blocked.fetch(CFG.request(("9999", "1111"), D, D), EventCache())
    assert res.status == FetchStatus.BLOCKED and res.status_for("9999") == FetchStatus.COMPLETE

    broken = ChainedSource(ImportSource("kabutan", MemoryImportStore({"a": b"{"})), FakeSource("kabutan"))
    res = broken.fetch(CFG.request(("9999",), D, D), EventCache())
    assert res.status == FetchStatus.PARTIAL and res.status_for("9999") == FetchStatus.COMPLETE


def _client(handler):
    tr = FakeTransport(handler)
    return HttpClient(tr, CFG.http, sleep=lambda s: None), tr


def test_import_dir_replaces_blocked_direct(tmp_path):
    (tmp_path / "k.jsonl").write_bytes(DATA)
    c, tr = _client(lambda u: Response(405))
    srcs = build_sources(CFG, load_registry(), env={"EVENTS_IMPORT_DIR": str(tmp_path),
                                                    "EVENTS_DISABLED_SOURCES": "tdnet"}, client=c)
    out = api.enrich(pd.DataFrame({"code": ["9999"], "name": ["テスト工業"], "z_turnover_60": [3.0]}), D,
                     sources=srcs, today=D)
    assert out.outcome.status == "success" and tr.calls == []
    assert out.frame.loc[0, "event_status"] == "found"


def test_authorized_header_and_endpoint():
    raw = copy.deepcopy(load_config("data_sources.yaml"))
    raw["sources"]["kabutan"]["authorized_hosts"] = ["feed.example.com"]
    reg = load_registry(raw)
    env = {"EVENTS_DISABLED_SOURCES": "tdnet", "EVENTS_KABUTAN_AUTH_HEADER_NAME": "X-Api-Key",
           "EVENTS_KABUTAN_AUTH_HEADER_VALUE": "s3cret", "EVENTS_KABUTAN_ENDPOINT": "https://feed.example.com"}
    c, tr = _client(lambda u: Response(200, (FIX / "kabutan_empty.html").read_bytes()))
    srcs = build_sources(CFG, reg, env=env, client=c)
    out = api.enrich(pd.DataFrame({"code": ["9999"], "z_turnover_60": [3.0]}), D, sources=srcs, today=D,
                     registry=reg)
    assert tr.urls == ["https://feed.example.com/stock/news?code=9999&nmode=0"]
    assert tr.calls[0][1]["X-Api-Key"] == "s3cret"
    assert b"s3cret" not in out.artifacts["event_manifest.json"]

    env = {**env, "EVENTS_KABUTAN_ENDPOINT": "", "EVENTS_KABUTAN_FEED_URL": "https://feed.example.com/e.jsonl"}
    c, tr = _client(lambda u: Response(200, DATA))
    srcs = build_sources(CFG, reg, env=env, client=c)
    out = api.enrich(pd.DataFrame({"code": ["9999"], "z_turnover_60": [3.0]}), D, sources=srcs, today=D,
                     registry=reg)
    assert tr.urls == ["https://feed.example.com/e.jsonl"] and out.outcome.status == "success"


@pytest.mark.parametrize("env", [
    {"EVENTS_KABUTAN_ENDPOINT": "https://unregistered.example.com"},
    {"EVENTS_KABUTAN_ENDPOINT": "http://kabutan.jp"},
    {"EVENTS_KABUTAN_AUTH_HEADER_NAME": "X-Api-Key"},
    {"EVENTS_KABUTAN_AUTH_HEADER_NAME": "User-Agent", "EVENTS_KABUTAN_AUTH_HEADER_VALUE": "x"},
    {"EVENTS_KABUTAN_AUTH_HEADER_NAME": "X-Forwarded-For", "EVENTS_KABUTAN_AUTH_HEADER_VALUE": "x"},
    {"EVENTS_DISABLED_SOURCES": "nope"},
])
def test_invalid_env_rejected(env):
    with pytest.raises(PipelineError):
        build_sources(CFG, load_registry(), env=env)


def test_import_mode_requires_location():
    raw = copy.deepcopy(load_config("events.yaml"))
    raw["sources"]["kabutan"]["mode"] = "import"
    cfg = load_events_config(raw)
    assert api.preflight(config=cfg, env={}).failed
    srcs = build_sources(cfg, load_registry(), env={"EVENTS_IMPORT_DIR": "missing-dir"},
                         transport=FakeTransport({}))
    res = srcs[1].fetch(CFG.request(("9999",), D, D), EventCache())
    assert res.status == FetchStatus.FAILED
