"""取消と内部期限の制御、保存層の包み。"""
from __future__ import annotations

import signal
import time

import pytest

from stockradar.core import interrupt
from stockradar.core.interrupt import Controller, Interrupted, ManualTimer, StageExpired
from stockradar.core.outcome import Outcome
from stockradar.ops import slots
from stockradar.pipeline import guard
from stockradar.pipeline.context import stage
from stockradar.store.backend import backend_for
from stockradar.store.fake import FakeStore
from tests.fixtures.adr006.pipeline import world as w

pytestmark = pytest.mark.unit


def ctl():
    return Controller(ManualTimer(), signals=False)


def test_raises_immediately_and_is_not_an_exception():
    assert issubclass(Interrupted, BaseException) and not issubclass(Interrupted, Exception)
    with ctl() as c, pytest.raises(Interrupted) as e, c.interruptible():
        try:
            c.request()
        except Exception:
            pytest.fail("swallowed")
    assert e.value.reason == "cancelled"
    assert interrupt.active() is None


def test_commit_defers_until_done():
    done = []
    with ctl() as c, pytest.raises(Interrupted), c.interruptible():
        with interrupt.commit():
            with interrupt.commit():
                c.request()
            done.append(1)
        done.append(2)
    assert done == [1]


def test_flag_is_sticky_after_swallowing():
    s = FakeStore(w.SET)
    g = guard.guard_store(s)
    with ctl() as c, c.interruptible():
        with pytest.raises(Interrupted):  # 握りつぶすライブラリの代わり
            c.request()
        c.request()  # 非同期の送出は繰り返さない
        for call in (interrupt.checkpoint, lambda: g.put("quality", "x", b"1"), lambda: g.get("quality", "x"),
                     lambda: guard.guard_distribute(lambda: None)()):
            with pytest.raises(Interrupted):
                call()
        with pytest.raises(Interrupted), stage({}, "a"):
            pass
    assert not s.writes
    assert c.decide(Outcome.of()).reasons == ("cancelled",)


def test_cancel_after_decision_is_ignored():
    with ctl() as c:
        assert c.decide(Outcome.of()).reasons == ("ok",)
        c.request()
        c.checkpoint()
        assert c.reason is None


@pytest.mark.parametrize("fire", [True, False])
def test_deadline(fire):
    with ctl() as c, pytest.raises(Interrupted) as e, c.interruptible():
        c.limit("prepare", 60)
        c.timer.advance(59)
        c.timer.advance(1, fire=fire)
        interrupt.checkpoint()
    assert e.value.reason == "timeout" and e.value.detail["deadline"] == "prepare"


def test_soft_limit_keeps_outer_deadline():
    with ctl() as c, c.interruptible():
        c.limit("all", 100)
        with pytest.raises(StageExpired), c.soft_limit("events", 10):
            c.timer.advance(10)
        interrupt.checkpoint()
        with pytest.raises(Interrupted), c.soft_limit("events", 500):
            c.timer.advance(90)
    assert c.reason == "timeout"


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_signals_share_one_controller(sig):
    before = signal.getsignal(sig)
    with Controller() as c:
        with pytest.raises(Interrupted), c.interruptible():
            signal.raise_signal(sig)
            time.sleep(1)
        signal.raise_signal(signal.SIGTERM)  # 後続のシグナルは後始末を妨げない
        assert c.detail["signal"] == sig.name
    assert signal.getsignal(sig) == before


def test_system_timer_fires():
    with Controller() as c, pytest.raises(Interrupted), c.interruptible():
        c.limit("x", 0.1)
        end = time.monotonic() + 10
        while time.monotonic() < end:
            time.sleep(0.01)
    assert c.reason == "timeout"


def test_guard_keeps_type_and_attributes():
    s = FakeStore(w.SET)
    g = guard.guard_store(s)
    assert isinstance(g, FakeStore) and guard.is_guarded(g) and guard.guard_store(g) is g
    assert g.writes is s.writes and g.blobs is s.blobs and "put" in dir(g)
    g.now = w.at(w.D1)
    assert s.now == w.at(w.D1)
    g.extra = 1
    del g.extra
    assert not hasattr(g, "extra") and not hasattr(g, "rpc")


def test_guard_covers_derived_backends():
    s = FakeStore(w.SET)
    g = guard.guard_store(s)
    be = backend_for(g)
    assert guard.is_guarded(be) and guard.is_guarded(be.blobs)
    assert slots.get_slot(g, f"daily:{w.D1}") is None and guard.is_guarded(g._ops_memory_slots)
    with ctl() as c:
        c.request()
        with pytest.raises(Interrupted):
            be.set_marker("m", {})
        with pytest.raises(Interrupted):
            slots.sync_slots(g, w.at(w.D1))
    assert not backend_for(s).markers


def test_guarded_restores_deps():
    W = w.World()
    dist = W.deps.distribute
    with guard.guarded(W.deps) as d:
        assert guard.is_guarded(d.store) and d.distribute is not dist
    assert W.deps.store is W.store and W.deps.distribute is dist
