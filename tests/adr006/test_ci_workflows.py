"""workflow と CI の取り決め（F18, F24, F31, F83-F86, F97, F98, F100）。"""
from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import tomllib
from datetime import date
from pathlib import Path

import pytest
import yaml

from stockradar.core.codec import gz
from stockradar.core.settings import repo_root
from stockradar.ops import fallback, policy
from stockradar.ops import slots as L
from stockradar.ops.github import FakeGitHub
from stockradar.ops.schedule import healthchecks_config, load_schedule
from stockradar.pipeline import cli, limits, preflight
from stockradar.pipeline.context import cfg
from stockradar.selection import api as selection
from stockradar.selection.fake import FakeUniverseFetch
from stockradar.store.api import MetricSet
from stockradar.store.fake import FakeStore
from tests import conftest
from tests.fixtures.adr006.pipeline import workflow as sim
from tests.fixtures.adr006.pipeline import world as w

pytestmark = pytest.mark.smoke

ROOT = repo_root()
WF = ROOT / ".github" / "workflows"
CLI = "python scripts/stockradar.py"
OTHER = {"test.yml", "deploy_web.yml"}  # 実行経路を通らない workflow


def text(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def load(name: str) -> dict:
    return yaml.safe_load(text(WF / name))


NAMES = sorted(p.name for p in WF.glob("*.y*ml"))


def steps(doc: dict) -> list[dict]:
    return [s for j in doc["jobs"].values() for s in j["steps"]]


def runs(doc: dict) -> str:
    return "\n".join(s.get("run", "") for s in steps(doc))


def inputs(doc: dict) -> dict:
    on = doc.get("on", doc.get(True))
    return (on.get("workflow_dispatch") or {}).get("inputs") or {}


def commands(doc: dict, given: dict | None = None, extra: dict | None = None) -> list[tuple[str, list[str]]]:
    """workflow の run 行を、入力を埋めた引数列にする。"""
    vals = {k: (str(v.get("default", "")).lower() if v.get("type") == "boolean" else str(v.get("default", "")))
            for k, v in inputs(doc).items()}
    vals.update(given or {})
    out = []
    for jid, job in doc["jobs"].items():
        for s in job["steps"]:
            cmd = sim.command(s)
            if cmd is None:
                continue
            env = dict(extra or {})
            for k, v in (s.get("env") or {}).items():
                m = re.fullmatch(r"\$\{\{ inputs\.(\w+) \}\}", str(v))
                if m:
                    env[k] = vals[m[1]]
            out.append((jid, sim.argv(cmd, env)))
    return out


# ---------------------------------------------------------------- 静的な取り決め

def test_every_workflow_has_preflight():
    assert set(NAMES) == set(preflight.SOURCES) | OTHER
    assert set(load_schedule().maintenance["readonly_checks"]) == {"regenerate.yml", "derived_backfill.yml"}


@pytest.mark.parametrize("name", NAMES)
def test_pinned_actions_and_safe_scripts(name):
    doc = load(name)
    for s in steps(doc):
        u = s.get("uses")
        if u:
            assert u.startswith("./") or re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", u), u
            if u.startswith("actions/checkout"):
                assert s["with"]["persist-credentials"] is False
        run = s.get("run", "")
        assert "${{" not in run
        assert "|| true" not in run and "2>/dev/null" not in run and "2> /dev/null" not in run  # F97
        assert "pip install" not in run
    assert policy.check_workflow(name, doc, load_schedule()) == []


def test_shared_setup_uses_lock():
    act = yaml.safe_load(text(ROOT / ".github/actions/setup/action.yml"))
    st = act["runs"]["steps"]
    assert re.fullmatch(r"astral-sh/setup-uv@[0-9a-f]{40}", st[0]["uses"])
    assert st[1]["run"].count("uv sync --locked") == 2
    proj = tomllib.loads(text(ROOT / "pyproject.toml"))["project"]
    lock = tomllib.loads(text(ROOT / "uv.lock"))
    locked = {p["name"] for p in lock["package"]}
    for d in proj["dependencies"] + proj["optional-dependencies"]["dev"]:
        assert re.split(r"[<>=\[!~ ]", d)[0].lower() in locked, d
    for name in preflight.SOURCES:
        for job in load(name)["jobs"].values():
            assert any(s.get("uses") == "./.github/actions/setup" for s in job["steps"])
    eco = {u["package-ecosystem"] for u in yaml.safe_load(text(ROOT / ".github/dependabot.yml"))["updates"]}
    assert eco == {"uv", "npm", "github-actions"}


def test_ci_covers_all_gates():
    doc = load("test.yml")
    on = doc.get("on", doc.get(True))
    assert "pull_request" in on and "secrets." not in text(WF / "test.yml")
    r = runs(doc)
    for cmd in ("ruff check", "mypy src/stockradar", "sha256sum -c -", "actionlint", "gitleaks dir",
                "scripts/ci/leak_scan.py", "stockradar.ops.policy check", "stockradar.ops.schedule check",
                "stockradar.store.lifecycle", f"{CLI} preflight", "postgres_integration",
                "npm test --prefix workers/github-cron-dispatcher", "npm test --prefix workers/web-ui-bff",
                "npm test --prefix workers/web-ui-static", "playwright test"):
        assert cmd in r, cmd
    selected = " ".join(re.findall(r'-m "?([\w ]+)"?', r)).split()
    assert set(conftest.MARKERS) <= set(selected)
    assert doc["jobs"]["postgres"]["env"]["STOCKRADAR_TEST_PG_DSN"]


def test_unmarked_tests_are_rejected():
    class Item:
        nodeid = "x"

        def get_closest_marker(self, m):
            return None

    with pytest.raises(pytest.UsageError):
        conftest.pytest_collection_modifyitems(None, [Item()])


def test_timeouts_fit_schedule():
    for j in load_schedule().enabled_jobs():
        total = sum(job["timeout-minutes"] for job in load(j.workflow)["jobs"].values())
        assert total <= j.timeout_minutes, j.workflow
    assert load("regenerate.yml")["concurrency"]["group"] == load("daily.yml")["concurrency"]["group"]


RUNNERS = sorted(set(preflight.SOURCES) - {"fallback_dispatch.yml"})


def by_id(name: str) -> tuple[dict, dict]:
    (job,) = load(name)["jobs"].values()
    return job, {s["id"]: s for s in job["steps"] if "id" in s}


@pytest.mark.parametrize("name", RUNNERS)
def test_single_job_with_close(name):
    job, st = by_id(name)
    assert "if" not in job and "if" not in st["run"] and "always()" not in text(WF / name)
    assert st["run"]["run"].startswith(f"exec {CLI} ")
    assert st["setup"]["uses"] == "./.github/actions/setup"
    assert "cancelled()" in st["close"]["if"]
    close = cli.parser().parse_args(commands(load(name))[-1][1])
    assert close.cmd == "close" and int(close.step_minutes) == st["run"]["timeout-minutes"]
    assert {**cli.WORKFLOWS, **cli.MANUAL}[close.job] == name
    assert st["run"]["timeout-minutes"] + st["close"]["timeout-minutes"] < job["timeout-minutes"]
    # close は記録と通知に要る資格情報だけを受け取る
    assert set(st["close"]["env"]) - {"STEP"} <= set(st["run"]["env"])
    assert {"SUPABASE_URL", "SUPABASE_SECRET_KEY", "R2_BUCKET"} <= set(st["close"]["env"])
    assert not any(k.startswith(("DROPBOX_", "GDRIVE_", "EVENTS_")) for k in st["close"]["env"])


def test_internal_deadlines_precede_step_timeouts():
    d = cfg()["deadlines"]
    assert d["daily"] == {"prepare": 55, "events": 25, "finalize": 25}
    budget = yaml.safe_load(text(ROOT / "config/events.yaml"))["http"]["budget_seconds"]
    assert budget < limits.seconds("daily", "events")
    job, st = by_id("daily.yml")
    assert (st["run"]["timeout-minutes"], job["timeout-minutes"]) == (110, 120)
    assert load_schedule().job("daily").timeout_minutes == 120
    for j, name in cli.WORKFLOWS.items():
        total = sum(d[j].values()) if isinstance(d[j], dict) else d[j]
        assert total < by_id(name)[1]["run"]["timeout-minutes"], j
    with pytest.raises(ValueError):
        limits.validate({**cfg(), "deadlines": {**d, "patch": 20}}, load_schedule())
    with pytest.raises(ValueError):
        limits.validate({**cfg(), "events_process": {"memory_mb": 0}})


def test_setup_failure_ping_matches_monitoring():
    sched = load_schedule()
    checks = {c["key"]: c for c in healthchecks_config(sched)["checks"]}
    for j, name in cli.WORKFLOWS.items():
        job, st = by_id(name)
        last = job["steps"][-1]
        assert "curl" in last["run"] and "/fail" in last["run"]
        assert "HEALTHCHECKS_PING_KEY" in st["close"]["env"]
        url = checks[j]["url_env"]
        if url:
            assert url in st["close"]["env"] and url in last["env"]["PING_URL"]
        else:
            assert f"{sched.monitoring['ping_base']}/${{PING_KEY}}/{checks[j]['slug']}/fail" in last["run"]


@pytest.mark.parametrize("name", sorted(set(preflight.SOURCES) - {"fallback_dispatch.yml"}))
def test_commands_parse_and_use_every_input(name):
    doc = load(name)
    cmds = commands(doc)
    assert cmds
    for _, argv in cmds:
        cli.parser().parse_args(argv)
    body = text(WF / name)
    for k in inputs(doc):
        assert f"${{{{ inputs.{k} }}}}" in body, k


def test_workflow_env_matches_preflight():
    def names(n):
        return {k for s in steps(load(n)) for k in (s.get("env") or {})}

    for n in preflight.SOURCES:
        assert ("GDRIVE_FOLDER_ID_WORK" in names(n)) == (n in preflight.USES_MIRRORS), n
        if n in preflight.USES_EVENTS or n == "maintenance.yml":
            assert "EVENTS_DISABLED_SOURCES" in names(n), n
    assert inputs(load("regenerate.yml"))["action"]["options"] == list(cli.REGEN_ACTIONS)


def test_legacy_paths_are_gone():
    for d in ("jobs", "observability"):
        assert not list((ROOT / "src/stockradar" / d).glob("*.py"))
    assert not list((ROOT / "scripts").glob("**/*mnc*"))
    for n in NAMES:
        assert not re.search(r"(?i)mnc|monthly_new_core|gh workflow run", text(WF / n)), n


def test_all_internal_imports_resolve():
    src = ROOT / "src"
    missing = []
    for p in [*src.rglob("*.py"), *(ROOT / "tests").rglob("*.py"), ROOT / "scripts/stockradar.py", *(ROOT / "scripts/ci").rglob("*.py")]:
        for node in ast.walk(ast.parse(text(p))):
            mods = []
            if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "stockradar":
                mods = [node.module]
            elif isinstance(node, ast.Import):
                mods = [a.name for a in node.names if a.name.startswith("stockradar")]
            for m in mods:
                base = src.joinpath(*m.split("."))
                if not (base.with_suffix(".py").is_file() or base.is_dir()):
                    missing.append(f"{p.name}: {m}")
    assert not missing


def test_entry_script():
    r = subprocess.run([sys.executable, str(ROOT / "scripts/stockradar.py"), "preflight", "maintenance.yml",
                        "--today", "2027-01-04"], capture_output=True, text=True, encoding="utf-8",
                       env={**os.environ, "PYTHONIOENCODING": "utf-8"}, check=False)
    assert r.returncode == 0, r.stderr


# ---------------------------------------------------------------- workflow のコマンドをそのまま実行する

def drive(c: w.Cli, name: str, given: dict) -> tuple[int, dict]:
    (_, argv), (_, close) = commands(load(name), given)
    assert close[0] == "close"
    return c.next_run()(*argv)


@pytest.mark.parametrize("mode", ["normal", "recover", "replay"])
def test_every_mode_of_scheduled_workflows(tmp_path, mode):
    W = w.World()
    given = {"run_date": str(w.D1), "mode": mode}
    code, out = drive(w.Cli(W, tmp_path), "daily.yml", given)
    assert code == 0, out
    code, out = drive(w.Cli(W, tmp_path, fetcher=w.delisted_page()), "daily_universe_patch.yml", given)
    assert code == 0, out
    W.go(w.D1, 18)
    code, out = drive(w.Cli(W, tmp_path, **w.ops_kw(W)), "maintenance.yml", {**given, "only": "gaps,gc"})
    assert code == 0, out

    M = w.World(date(2027, 1, 1), store=FakeStore(w.SET, w.at(w.D0)))
    for o in list(M.store.objects.values()):
        if o.slot == "2027-01" or o.kind == "universe_daily":
            del M.store.objects[o.id]
    values = {**{k: 50e6 for k in w.CODES}, "7001": (50e6, 100), "7002": 1e6}
    c = w.Cli(M, tmp_path, listing=selection.Listing(date(2026, 11, 30), {k: f"会社{k}" for k in values}),
              fetch=FakeUniverseFetch(values), delisted_fetcher=w.delisted_page())
    code, out = drive(c, "monthly.yml", {"run_date": "2027-01-01", "mode": mode})
    assert code == 0, out


def test_manual_workflows_end_to_end(tmp_path):
    W = w.World()
    W.go(w.D1, 12)
    d = str(w.BUILT)
    W.store.put("legacy_input", d, gz(w.legacy_csv(w.BUILT)))
    c = w.Cli(W, tmp_path)
    assert drive(c, "regenerate.yml", {"apply": "true"})[0] == 0
    sha = W.store.get("daily_input", d).sha256
    code, out = drive(c, "regenerate.yml", {"action": "correct", "date": d, "expected": sha,
                                            "keep_prices": "true", "apply": "true"})
    assert code == 0, out
    sid = "00000000-0000-4000-8000-000000000002"
    W.store.sets[sid] = MetricSet(sid, "next", w.SET.fingerprint, "shadow")
    code, out = drive(c, "derived_backfill.yml", {"set_id": sid, "apply": "true"})
    assert code == 0, out


def test_fallback_workflow_commands():
    cmds = re.findall(r"python -m stockradar\.ops\.fallback(.*)", runs(load("fallback_dispatch.yml")))
    assert len(cmds) == 2
    for cmd in cmds:
        assert fallback.main(cmd.split(), store=L.MemorySlotStore(), github=FakeGitHub(), notifier=w.Pings(),
                             now=w.at(w.D1, 12)) == 0


def test_catalog_sql_command(tmp_path):
    f = tmp_path / "s.sql"
    assert cli.main(["catalog-sql", w.SET.fingerprint, "--out", str(f)], cli.Runtime(env={})) == 0
    assert "transition_metric_set" in text(f)
    assert cli.main(["catalog-sql", "0" * 64, "--out", str(f)], cli.Runtime(env={})) == 2
