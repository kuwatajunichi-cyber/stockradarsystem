"""イベント段の子プロセス。"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from stockradar.core import interrupt
from stockradar.pipeline import daily, events_child, events_exec
from stockradar.pipeline.context import unpack_json
from stockradar.pipeline.events_exec import EventsFailed, Subprocess
from tests.fixtures.adr006.pipeline import cancel_probe, events_probe
from tests.fixtures.adr006.pipeline import world as w

pytestmark = pytest.mark.job_integration
linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux のシグナルとプロセスグループを使う")


def executor(mode="ok", tmp=None, **kw):
    env = {**os.environ, "EVENTS_PROBE": mode, "EVENTS_PROBE_OUT": str(tmp / "out") if tmp else ""}
    return Subprocess(kw.pop("memory_mb", 2048), env=kw.pop("env", env),
                      command=[sys.executable, events_probe.__file__], **kw)


def child_world(ex):
    W = w.World(w.D0)
    W.deps.sources, W.deps.events_executor = None, ex
    return W


def prepared(W):
    return daily.prepare(W.deps, w.D0, "normal")


def pids(path: Path, wait=60.0) -> list[int]:
    end = time.monotonic() + wait
    while not path.exists():
        assert time.monotonic() < end, "child did not start"
        time.sleep(0.05)
    return json.loads(path.read_text())


def alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True,
                             errors="replace").stdout
        return str(pid) in out.split()
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def gone(ids):
    end = time.monotonic() + 15
    while any(alive(p) for p in ids):
        assert time.monotonic() < end, f"still alive: {[p for p in ids if alive(p)]}"
        time.sleep(0.1)


def test_child_matches_in_process():
    a, b = w.World(w.D0), child_world(executor())
    ra, rb = daily.run_daily(a.deps, w.D0, "normal"), daily.run_daily(b.deps, w.D0, "normal")
    assert ra.reasons == rb.reasons == ("ok",)
    assert ra.detail["stages"]["events"] == rb.detail["stages"]["events"]
    x, y = a.store.get("daily_input", str(w.D0)), b.store.get("daily_input", str(w.D0))
    assert x.sha256 == y.sha256 and x.meta["event_coverage"] == y.meta["event_coverage"]
    assert a.store.get("event_cache", "current").sha256 == b.store.get("event_cache", "current").sha256
    assert [o.slot for o in a.store.list("run_artifact")] == [o.slot for o in b.store.list("run_artifact")]


def test_real_entry_point():
    W = child_world(Subprocess(2048, env={**os.environ, "EVENTS_DISABLED_SOURCES": "all"}))
    out = daily.run_daily(W.deps, w.D0, "normal")
    assert not out.failed and "events_job_failed" not in out.reasons, out


@pytest.mark.parametrize("mode,cause", [("crash", "child exited with 3"), ("raise", "child exited with 70")])
def test_crash_falls_back(mode, cause):
    W = child_world(executor(mode))
    out = daily.run_daily(W.deps, w.D0, "normal")
    assert out.reasons == ("events_job_failed",)
    q = unpack_json(W.store.read(W.store.get("quality", str(w.D0))))
    assert q["events"]["events_failure"] == cause


def test_failed_outcome_keeps_its_meaning():
    W = child_world(executor("failed"))
    out = daily.run_daily(W.deps, w.D0, "normal")
    assert out.failed and out.reasons == ("events_contract_violation",)
    assert W.store.get("daily_input", str(w.D0)) is None


def test_timeout_kills_the_group(tmp_path):
    f = tmp_path / "out"
    W = child_world(executor("hang", tmp_path, clock=lambda: 1e9 if f.exists() else 0.0))
    out = daily.run_daily(W.deps, w.D0, "normal")
    assert out.reasons == ("events_job_failed",)
    gone(pids(f))


def test_cancel_kills_the_group(tmp_path):
    f = tmp_path / "out"
    with interrupt.Controller(signals=False) as c:
        def clock():
            if f.exists():
                c.request()
            return 0.0

        W = child_world(executor("hang", tmp_path, clock=clock))
        with pytest.raises(interrupt.Interrupted), c.interruptible():
            daily.run_daily(W.deps, w.D0, "normal")
    gone(pids(f))
    assert W.store.get("daily_input", str(w.D0)) is None


@pytest.mark.skipif(os.name != "nt" and not sys.platform.startswith("linux"), reason="メモリ上限を掛けられない")
def test_memory_limit():
    W = child_world(executor("memory", memory_mb=1024))
    with pytest.raises(EventsFailed):
        daily.run_events(W.deps, prepared(W))


def test_child_env_is_minimal(tmp_path):
    env = {**os.environ, "SUPABASE_SECRET_KEY": "s", "R2_SECRET_ACCESS_KEY": "s", "GITHUB_TOKEN": "s",
           "HEALTHCHECKS_PING_KEY": "s", "EVENTS_PROBE": "env", "EVENTS_PROBE_OUT": str(tmp_path / "out"),
           "EVENTS_DISABLED_SOURCES": "all"}
    passed = events_exec.child_env(env)
    assert "EVENTS_DISABLED_SOURCES" in passed and passed["PYTHON_DOTENV_DISABLED"] == "1"
    assert not any(k.startswith(("SUPABASE_", "R2_", "GITHUB_", "HEALTHCHECKS_")) for k in passed)
    W = child_world(executor(env=env))
    daily.run_events(W.deps, prepared(W))
    seen = json.loads((tmp_path / "out").read_text())
    assert "EVENTS_DISABLED_SOURCES" in seen
    assert not any(k.upper().startswith(("SUPABASE_", "R2_", "GITHUB_", "HEALTHCHECKS_")) for k in seen)


def test_child_does_not_load_dotenv(tmp_path, monkeypatch):
    import dotenv
    import dotenv.main

    monkeypatch.setattr(dotenv, "load_dotenv", dotenv.load_dotenv)
    monkeypatch.setattr(dotenv.main, "load_dotenv", dotenv.main.load_dotenv)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "0")
    (tmp_path / ".env").write_text("PROBE_FROM_DOTENV=1\n")
    events_child._forbid_dotenv()
    assert not dotenv.load_dotenv(tmp_path / ".env") and "PROBE_FROM_DOTENV" not in os.environ


def test_exchange_rejects_unsafe_content(tmp_path):
    W = w.World(w.D0)
    prep = prepared(W)
    res = W.deps.events.enrich(prep.frame, w.D0, sources=W.deps.sources, today=w.D0)
    events_child.write_result(tmp_path, res)
    assert events_child.read_result(tmp_path).artifacts == res.artifacts
    assert {p.suffix for p in tmp_path.iterdir()} <= {".json", ".csv", ".bin"}
    f = tmp_path / "result.json"
    good = json.loads(f.read_text(encoding="utf-8"))
    for bad in ({"artifacts": ["../x"]}, {"outcome": {"status": "failed", "reasons": ["ok"]}}, {"version": 9}):
        f.write_text(json.dumps({**good, **bad}), encoding="utf-8")
        with pytest.raises(ValueError):
            events_child.read_result(tmp_path)


def test_injected_sources_are_refused():
    W = w.World(w.D0)
    W.deps.events_executor = executor()
    with pytest.raises(EventsFailed):
        daily.run_events(W.deps, prepared(W))


def start_parent(tmp_path):
    return subprocess.Popen([sys.executable, cancel_probe.__file__, str(tmp_path)], stderr=subprocess.DEVNULL)


@linux
@pytest.mark.parametrize("sig", ["SIGINT", "SIGTERM"])
def test_real_signal_stops_child(tmp_path, sig):
    parent = start_parent(tmp_path)
    try:
        ids = pids(tmp_path / "pids")
        assert all(alive(p) for p in ids) and os.getpgid(ids[0]) != os.getpgid(0)
        parent.send_signal(getattr(signal, sig))
        assert parent.wait(30) == 2
    finally:
        parent.kill()
    gone(ids)
    assert json.loads((tmp_path / "result").read_text()) == {
        "reasons": ["cancelled"], "slot": ["cancelled"], "committed": False,
        "pings": ["daily:start", "daily:fail"]}


@linux
def test_child_dies_with_killed_parent(tmp_path):
    parent = start_parent(tmp_path)
    try:
        ids = pids(tmp_path / "pids")
    finally:
        parent.kill()
        parent.wait(30)
    gone(ids)
