from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from stockradar.core.codec import gz
from stockradar.core.outcome import Outcome
from stockradar.ops import slots
from stockradar.pipeline import checks, daily, maintenance, preflight, production, runner
from stockradar.pipeline.context import BUNDLE, SNAPSHOT
from stockradar.pipeline.events_exec import Subprocess
from stockradar.selection import api as selection
from stockradar.selection.fake import FakeUniverseFetch
from stockradar.store.fake import FakeStore
from tests.fixtures.adr006.pipeline import world as w

pytestmark = pytest.mark.job_integration

SLOT = f"daily:{w.D1}"
FX = Path(__file__).resolve().parents[1] / "fixtures" / "adr006" / "selection"
BASE = "https://www.jpx.co.jp/listing/stocks/delisted/"


def jpx():
    return selection.FakeFetcher({BASE + "index.html": (FX / "before_index.html").read_bytes(),
                                  BASE + "archives-01.html": (FX / "before_archives-01.html").read_bytes()})


def run(c, *args):
    return c("run", "daily", *args)


def last_run(W):
    return list(W.store.runs.values())[-1]


def test_daily_and_duplicate(tmp_path):
    W = w.World()
    c = w.Cli(W, tmp_path)
    args = (f"--slot-id={SLOT}", f"--run-date={w.D1}", "--mode=normal", "--approve-exclusions=")
    code, out = run(c, *args)
    assert (code, out["reasons"]) == (0, ["ok"])
    assert c.pings.sent == ["daily:start", "daily:success", "daily-degraded:success"]
    assert slots.get_slot(W.store, SLOT).status == "success" and last_run(W)["status"] == "success"
    assert "success: ok" in (tmp_path / "summary").read_text(encoding="utf-8")
    c.pings.sent.clear()
    code, out = run(c.next_run(), *args)
    assert code == 0 and out["reasons"] == ["slot_not_claimed"] and not c.pings.sent


def test_daily_failures(tmp_path, monkeypatch):
    W = w.World()
    c = w.Cli(W, tmp_path)
    assert run(c, "--run-date=bad")[0] == 1 and c.pings.sent == ["daily:fail"]
    c.env["GITHUB_RUN_ATTEMPT"] = "2"
    assert run(c.next_run(), f"--slot-id={SLOT}")[0] == 1 and len(c.pings.sent) == 1
    c.env["GITHUB_RUN_ATTEMPT"] = "1"
    with monkeypatch.context() as m:
        m.setattr(daily, "run_events", lambda *a: c.ctl.request())
        code, out = run(c.next_run(), f"--slot-id={SLOT}")
    assert code == 2 and out["reasons"] == ["cancelled"] and slots.get_slot(W.store, SLOT).status == "failed"
    monkeypatch.setattr(W.deps.events, "enrich", lambda *a, **k: 1 / 0)
    code, out = run(c.next_run(), f"--slot-id={SLOT}", "--mode=recover")
    assert code == 0 and out["reasons"] == ["events_job_failed"] and "daily-degraded:fail" in c.pings.sent


def test_preflight_blocks_start(tmp_path):
    W = w.World()
    cur = W.store.get("price_store", "current")
    del W.store.objects[cur.id]
    c = w.Cli(W, tmp_path)
    fin, out = run(c, f"--slot-id={SLOT}")
    assert fin == 1 and out["reasons"] == ["preflight_failed"] and not W.deps.provider.calls
    assert last_run(W)["status"] == "failed" and c.pings.sent[-1] == "daily:fail"


def test_closed_day(tmp_path):
    W = w.World(date(2027, 1, 1))
    fin, out = run(w.Cli(W, tmp_path), "--slot-id=daily:2027-01-01")
    assert fin == 0 and out["reasons"] == ["market_closed"]


def test_slot_released_when_record_fails(tmp_path):
    W = w.World()
    W.store.fail_on.add("finish_run")
    c = w.Cli(W, tmp_path)
    code, out = c("run", "daily", f"--slot-id={SLOT}")
    assert code == 2 and "storage_error" in out["reasons"]
    assert slots.get_slot(W.store, SLOT).status == "failed" and c.pings.sent[-1] == "daily:fail"


def test_outside_actions_only_replay(tmp_path):
    W = w.World()
    c = w.Cli(W, tmp_path)
    c.env = {}
    before = list(W.shared_writes())
    assert c("run", "daily", "--mode=normal")[0] == 1
    assert c("close", "daily")[0] == 1
    code, out = c("run", "daily", "--mode=replay", f"--run-date={w.D1}")
    assert code == 0 and "replay_only" in out["reasons"] and W.shared_writes() == before


def test_patch_and_forced_rebuild(tmp_path):
    W = w.World()
    c = w.Cli(W, tmp_path, fetcher=jpx())
    before = list(W.shared_writes())
    code, out = c("run", "patch", "--mode=replay", f"--run-date={w.D1}")
    assert code == 0 and "replay_only" in out["reasons"] and W.shared_writes() == before
    assert c.next_run()("run", "patch", f"--slot-id=patch:{w.D1}")[0] == 0
    cur = W.store.get("universe_daily", str(w.D1))
    old = W.store.put("universe_daily", cur.slot, gz(w.members(["6001"])[w.FILES["core"]]), meta=cur.meta,
                      expected=cur.sha256)
    code, out = c.next_run()("run", "patch", f"--run-date={w.D1}", "--mode=recover", "--force=true")
    assert code == 0, out
    assert last_run(W)["slot_id"] is None and W.store.get("universe_daily", str(w.D1)).id != old.id


def test_monthly_distributes(tmp_path):
    W = w.World(date(2027, 1, 1), store=FakeStore(w.SET, w.at(w.D0)))
    for o in list(W.store.objects.values()):
        if o.slot == "2027-01" or o.kind == "universe_daily":
            del W.store.objects[o.id]
    values = {**{k: 50e6 for k in w.CODES}, "7001": (50e6, 100), "7002": 1e6}
    c = w.Cli(W, tmp_path, listing=selection.Listing(date(2026, 11, 30), {k: f"会社{k}" for k in values}),
              fetch=FakeUniverseFetch(values), delisted_fetcher=jpx())
    code, out = c("run", "monthly", "--mode=replay")
    assert code == 0, out
    assert W.store.get("monthly", "2027-01") is None and len(W.store.list("run_artifact")) == 3
    code, out = c.next_run()("run", "monthly", "--slot-id=monthly:2027-01-01")
    assert code == 0, out
    obj = W.store.get("monthly", "2027-01")
    assert W.store.mirrors(obj.id) and all(W.store.mirrors(obj.id).values())
    code, out = c.next_run()("run", "monthly", "--run-date=2027-01-01", "--mode=recover", f"--replace={obj.sha256}")
    assert code == 0 and last_run(W)["slot_id"] is None, out


def maint(W, **kw):
    return maintenance.run_maintenance(W.deps, w.D1, kw.pop("mode", "normal"), slot_id=f"maintenance:{w.D1}",
                                       env=w.ENV, **{**w.ops_kw(W), **kw})


def test_maintenance():
    W = w.World()
    W.mirrors["drive"].fail_put = True
    daily.run_daily(W.deps, w.D1, "normal")
    W.mirrors["drive"].fail_put = False
    W.go(w.D1, 18)
    before = list(W.shared_writes())
    out = maint(W, mode="replay", force=True)
    assert out.status == "success" and "replay_only" in out.reasons, out
    assert W.shared_writes() == before and W.store.failed_mirrors()
    out = maint(W, force=True, cleanup="dry_run")
    assert out.reasons == ("slot_missed",), out  # 1/1〜1/3 の未実行
    assert out.detail["cleanup_dry_run"] and not W.store.failed_mirrors()
    assert W.store.get("history_quality", str(w.D1))
    assert maint(W).reasons == ("ok",)


def test_maintenance_isolates_failures(tmp_path):
    W = w.World()
    W.go(w.D1, 18)
    kw = w.ops_kw(W)
    kw["github"].fail.add("open_issues")
    c = w.Cli(W, tmp_path, **kw)
    code, out = c("run", "maintenance", f"--slot-id=maintenance:{w.D1}", "--force=true")
    assert code == 2 and out["detail"]["failed_tasks"] == ["stale_issues"], out
    assert "missing_days" in out["reasons"] and out["detail"]["stages"]["gc"]["status"] == "success"
    assert c.next_run()("run", "maintenance", f"--slot-id=maintenance:{w.D1}", "--cleanup=x")[0] == 1
    W.store.now = W.now
    code, out = c.next_run()("run", "maintenance", f"--slot-id=maintenance:{w.D1}")
    assert code == 0, out


def test_adhoc_maintenance(tmp_path):
    W = w.World()
    W.go(w.D1, 18)
    W.store.now = W.now
    c = w.Cli(W, tmp_path, **w.ops_kw(W))
    slot = f"maintenance:{w.D1}"
    assert c("run", "maintenance", f"--slot-id={slot}", "--only=gaps")[0] == 1
    assert c.next_run()("run", "maintenance", "--only=nope")[0] == 1
    code, out = c.next_run()("run", "maintenance", "--only=gaps,calendar")
    assert code == 0 and set(out["detail"]["stages"]) == {"gaps", "calendar"}, out
    assert out["detail"]["cleanup_dry_run"] and not out["detail"]["dry_run"]
    assert last_run(W)["slot_id"] is None and str(last_run(W)["run_date"]) == str(w.D1)
    held = slots.get_slot(W.store, slot)
    assert (held is None or held.status == "due") and not c.pings.sent
    assert c.next_run()("run", "maintenance", f"--slot-id={slot}")[0] == 0
    code, out = c.next_run()("run", "maintenance", "--only=gc", "--cleanup=apply")
    assert code == 0 and not out["detail"]["cleanup_dry_run"], out
    W.go(w.D2, 8)  # 予定時刻前は前日の枠を対象にする
    assert c.next_run()("run", "maintenance", "--only=calendar")[0] == 0
    assert str(last_run(W)["run_date"]) == str(w.D1)
    c.env["GITHUB_REF"] = "refs/heads/dev"
    assert c.next_run()("run", "maintenance", "--only=calendar")[0] == 1


def test_gaps():
    W = w.World()
    W.store.fail_on.add(f"gen:{BUNDLE}")
    daily.run_daily(W.deps, w.D1, "normal")
    assert checks.find_gaps(W.deps, w.D2) == {str(w.D1): [BUNDLE], str(w.D2): ["daily_input"]}
    assert checks.find_gaps(W.deps, w.D0) == {}


def test_manual_commands(tmp_path):
    W = w.World()
    W.go(w.D1, 12)
    d = w.BUILT
    W.store.put("legacy_input", str(d), gz(f"date,code,name\n{d},6001,a\n{d},6002,b\n".encode()))
    c = w.Cli(W, tmp_path)
    assert c("status")[1]["detail"]["pending_regeneration"] == [str(d)]
    assert c("regenerate", "regenerate", "--apply=false", "--limit=")[1]["reasons"] == ["replay_only"]
    assert last_run(W)["mode"] == "regenerate:dry_run"
    assert c.next_run()("regenerate", "regenerate", "--limit=x")[0] == 1
    c.env["GITHUB_REF"] = "refs/heads/dev"
    assert c.next_run()("regenerate", "regenerate", "--apply")[0] == 1
    c.env["GITHUB_REF"] = "refs/heads/main"
    assert c.next_run()("regenerate", "regenerate", "--apply=true")[0] == 0
    info = c("status", f"--date={d}")[1]["detail"]
    sha = info["daily_input"]["sha256"]
    assert info[SNAPSHOT]["input_id"] == info["daily_input"]["id"]
    fix = ("regenerate", "correct", f"--date={d}", "--keep-prices=true")
    assert c.next_run()(*fix, "--expected=bad")[0] == 2
    assert c.next_run()(*fix, f"--expected={sha}")[0] == 0
    assert c.next_run()(*fix, f"--expected={sha}", "--apply")[0] == 0
    assert c.next_run()("regenerate", "restore")[0] == 1
    assert c.next_run()("regenerate", "restore", "--generation=g", "--expected=e")[0] == 0
    assert c.next_run()("regenerate", "migrate-import")[0] == 0
    assert c.next_run()("regenerate", "migrate-build")[0] == 0
    assert c.next_run()("regenerate", "migrate-complete")[0] == 1
    assert c.next_run()("backfill", f"--set-id={w.SET.id}")[0] == 1
    for ext in ("csv", "parquet"):
        f = tmp_path / f"p.{ext}"
        assert c("projection", f"--out={f}", "--codes=6001,6002")[0] == 0
        assert len(pd.read_csv(f) if ext == "csv" else pd.read_parquet(f)) == 2
    assert c("projection", "--out=p.txt")[0] == 1
    assert c("fetch", "daily_input", str(d), str(tmp_path / "f"))[0] == 0
    assert c("fetch", "daily_input", "none", str(tmp_path / "f"))[0] == 1


@pytest.mark.parametrize("wf", list(preflight.SOURCES))
def test_static_preflight(wf):
    out = preflight.static(wf, today=w.D1, env={})
    assert out.reasons == ("ok",), out


def test_live_preflight(tmp_path):
    W = w.World()
    c = w.Cli(W, tmp_path)
    assert c("preflight", "--live")[0] == 0
    assert c("preflight", "nope.yml")[0] == 1
    assert preflight.mirrors({}).failed
    out = preflight.check(W.deps, "daily.yml", day=date(2027, 6, 1), env=w.ENV)
    assert "monthly_expired" in out.reasons


def test_production_wiring():
    deps = production.build(FakeStore(w.SET), run_key="k")
    assert deps.headroom() > 0 and production.legacy(deps.store)
    assert isinstance(deps.events_executor, Subprocess)


def test_runner_helpers():
    st = runner.RunState("daily", "2027-01-04", "normal", outcome={"reasons": ["ok"]})
    assert runner.decided(st, Outcome.of(["timeout"])).reasons == ("ok",)
    big = {"stages": {"a": Outcome.of(x="y" * 20000).to_dict()}}
    assert runner.compact(big) == {"truncated": True, "stages": {"a": {"status": "success", "reasons": ["ok"]}}}
