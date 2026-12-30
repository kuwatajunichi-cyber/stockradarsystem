from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from stockradar.events.config import HttpConfig
from stockradar.events.http import (BLOCKED, BUDGET, CIRCUIT, FAILED, NOT_FOUND, FakeTransport, FetchError,
                                    HttpClient, Response, TransportError, parse_retry_after)

pytestmark = pytest.mark.unit
FIX = Path(__file__).parents[1] / "fixtures" / "adr006" / "events"
URL = "https://a.test/list"


class Clock:
    def __init__(self):
        self.t = 0.0
        self.slept: list[float] = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def make(responses, interval=0.0, **kw):
    seq = list(responses)
    tr = FakeTransport(lambda u: seq.pop(0) if len(seq) > 1 else seq[0])
    clk = Clock()
    c = HttpClient(tr, HttpConfig(**kw), clock=clk.now, sleep=clk.sleep, jitter=lambda: 0.5)
    c.register("a.test", interval=interval)
    c.register("b.test", interval=0)
    c.start_run()
    return c, tr, clk


def kind(c, url=URL):
    with pytest.raises(FetchError) as e:
        c.get(url)
    return e.value.kind


def test_pacing_and_user_agent():
    c, tr, clk = make([Response(200, b"ok")], interval=3)
    c.get(URL)
    c.get("https://b.test/")
    assert clk.slept == []
    clk.t += 1
    c.get(URL)
    assert clk.slept == [2]
    assert tr.calls[0][1]["User-Agent"].startswith("StockRadar/")


def test_unregistered_host_refused():
    c, tr, _ = make([Response(200)])
    assert kind(c, "https://c.test/") == FAILED
    assert kind(c, "http://a.test/") == FAILED
    assert tr.calls == []


@pytest.mark.parametrize("first", [TransportError("ReadTimeout"), Response(500), Response(503), Response(429)])
def test_retry_then_success(first):
    c, tr, clk = make([first, first, Response(200, b"ok")])
    assert c.get(URL).text() == "ok"
    assert len(tr.calls) == 3
    assert clk.slept == [3.0, 5.0]  # 2*2^n + 0.5*2


def test_retries_bounded():
    c, tr, _ = make([Response(502)])
    assert kind(c) == FAILED
    assert len(tr.calls) == 3


def test_retry_after():
    c, _, clk = make([Response(429, headers={"Retry-After": "17"}), Response(200)])
    c.get(URL)
    assert clk.slept == [17]
    now = datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc)
    assert parse_retry_after("Wed, 30 Dec 2026 00:00:20 GMT", now) == 20
    assert parse_retry_after("soon") is None


def test_long_retry_after_stops_host():
    c, tr, clk = make([Response(429, headers={"Retry-After": "3600"})])
    assert kind(c) == FAILED
    assert kind(c) == CIRCUIT
    assert len(tr.calls) == 1 and clk.slept == []


def test_exhausted_429_stops_host():
    c, tr, _ = make([Response(429)])
    assert kind(c) == FAILED
    assert kind(c) == CIRCUIT
    assert len(tr.calls) == 3


@pytest.mark.parametrize("resp", [
    Response(405, headers={"x-amzn-waf-action": "captcha"}),
    Response(405),
    Response(403),
    Response(202, headers={"x-amzn-waf-action": "challenge"}),
    Response(503, headers={"cf-mitigated": "challenge"}),
    Response(200, (FIX / "challenge.html").read_bytes()),
])
def test_block_stops_host_without_retry(resp):
    c, tr, clk = make([resp, Response(200, b"ok")])
    assert kind(c) == BLOCKED
    assert kind(c) == BLOCKED
    c.start_run()
    assert kind(c) == BLOCKED
    assert len(tr.calls) == 1 and clk.slept == []
    assert c.get("https://b.test/").status == 200


def test_circuit_breaker():
    c, tr, _ = make([Response(500)], max_retries=0)
    for _ in range(3):
        assert kind(c) == FAILED
    assert kind(c) == CIRCUIT
    assert len(tr.calls) == 3


def test_success_resets_breaker():
    c, _, _ = make([Response(500)], max_retries=0)
    kind(c), kind(c)
    c.report("a.test", True)
    kind(c)
    assert c.stopped("a.test") is None


def test_time_budget():
    c, tr, _ = make([Response(200)], interval=3, budget_seconds=5)
    c.get(URL)
    c.get(URL)
    assert kind(c) == BUDGET
    assert len(tr.calls) == 2


def test_host_budget_and_request_limit():
    c, _, _ = make([Response(200)])
    c.register("a.test", interval=3, budget=2)
    c.get(URL)
    assert kind(c) == BUDGET
    c.get("https://b.test/")
    c.start_run(max_requests=1)
    c.get("https://b.test/")
    assert kind(c, "https://b.test/") == BUDGET


def test_redirects_and_404():
    c, tr, _ = make([Response(301, headers={"Location": "/list/"}), Response(200)])
    assert c.get(URL).status == 200 and tr.urls[-1] == URL + "/"
    c, tr, _ = make([Response(302, headers={"Location": "https://b.test/list"})])
    assert kind(c) == NOT_FOUND and len(tr.calls) == 1
    c, _, _ = make([Response(404)])
    assert kind(c) == NOT_FOUND


def test_headers_scoped_to_host():
    c, tr, _ = make([Response(200)])
    c.register("a.test", interval=0, headers={"X-Api-Key": "k"})
    c.get(URL)
    c.get("https://b.test/")
    assert "X-Api-Key" in tr.calls[0][1] and "X-Api-Key" not in tr.calls[1][1]


def test_invalid_utf8():
    with pytest.raises(FetchError):
        Response(200, b"\xff\xfe\xfa").text()
