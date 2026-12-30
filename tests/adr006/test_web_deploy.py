"""ADR-006 K8: ビルド、CSP、配備 workflow の取り決め（F88, F90, F95）。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from stockradar.ops import policy
from stockradar.ops.schedule import load_schedule

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "workers" / "web-ui-static"
BFF = ROOT / "workers" / "web-ui-bff"
WORKFLOW = ROOT / ".github" / "workflows" / "deploy_web.yml"


def text(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def load(p: Path) -> Any:
    return json.loads(text(p))


@pytest.fixture(scope="module")
def wf() -> dict[Any, Any]:
    return yaml.safe_load(text(WORKFLOW))


def steps(wf: dict[Any, Any]) -> list[dict[str, Any]]:
    return [s for job in wf["jobs"].values() for s in job["steps"]]


# ---------------------------------------------------------------- ビルドと CSP
def test_dependencies_are_pinned_and_locked() -> None:
    pkg, lock = load(STATIC / "package.json"), load(STATIC / "package-lock.json")
    assert {"test", "build", "test:e2e"} <= set(pkg["scripts"])
    for section in ("dependencies", "devDependencies"):
        assert lock["packages"][""][section] == pkg[section]
        for name, ver in pkg[section].items():
            assert re.fullmatch(r"\d+\.\d+\.\d+", ver), name
            assert lock["packages"][f"node_modules/{name}"]["version"] == ver
    assert "@supabase/supabase-js" in pkg["dependencies"] and "wrangler" in pkg["devDependencies"]
    assert "dist/" in text(STATIC / ".gitignore").split()


def test_ui_loads_no_third_party_code() -> None:
    html = text(STATIC / "ui" / "index.html")
    assert re.findall(r"<script[^>]*>", html) == ['<script type="module" src="/main.js">']
    assert not re.search(r"<(link|script)[^>]+(href|src)=\"(https?:)?//", html)
    assert not re.search(r"\son[a-z]+=\"", html)
    for p in (STATIC / "ui").rglob("*.js"):
        assert not re.search(r"""(from|import)\s*\(?\s*["']https?:""", text(p)), p.name
        assert "BroadcastChannel" not in text(p)


def test_csp_is_enforced_by_default() -> None:
    assert 'cspMode: "enforce"' in text(STATIC / "security.config.js")
    sec = text(STATIC / "build" / "security.js")
    assert "script-src 'self'" in sec and "Content-Security-Policy-Report-Only" in sec
    assert "process.env.WEB_CSP_MODE" in text(STATIC / "vite.config.js")


def test_login_never_creates_users() -> None:
    src = "".join(text(p) for p in (STATIC / "ui").rglob("*.js"))
    assert re.findall(r"shouldCreateUser:\s*(\w+)", src) == ["false"]
    assert ".signUp(" not in src


def test_worker_configs_agree() -> None:
    bff, static = load(BFF / "wrangler.jsonc"), load(STATIC / "wrangler.jsonc")
    assert bff["vars"]["SUPABASE_URL"] == static["vars"]["SUPABASE_URL"]
    assert bff["vars"]["STATIC_ORIGIN"].startswith("https://web-ui-static.")
    assert static["vars"]["BFF_ORIGIN"].startswith("https://web-ui-bff.")
    assert f"https://{bff['vars']['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com" in text(STATIC / "security.config.js")
    assert static["assets"]["directory"] == "./dist"
    assert set(static["assets"]["run_worker_first"]) == {"/config.json", "/version.json", "/csp-report"}
    entries = policy.load_registry()["entries"]
    for cfg in (bff, static):
        assert cfg["observability"]["enabled"] is True
        assert cfg["version_metadata"]["binding"] == "CF_VERSION_METADATA"
        for name in [*cfg["secrets"]["required"], *cfg["vars"]]:
            assert f"worker:{cfg['name']}" in entries[name]["where"], name


# ---------------------------------------------------------------- 配備
def test_workflow_triggers_are_gated(wf: dict[Any, Any]) -> None:
    on = wf.get("on", wf.get(True))
    assert set(on) == {"push", "workflow_dispatch"}
    assert on["push"]["branches"] == ["main"]
    assert "config/link_policy.json" in on["push"]["paths"]
    cond = wf["jobs"]["verify"]["if"]
    assert "vars.WEB_DEPLOY_ENABLED == 'true'" in cond and "refs/heads/main" in cond
    assert wf["jobs"]["deploy"]["needs"] == "verify"
    assert on["workflow_dispatch"]["inputs"]["action"]["options"] == ["deploy", "drill", "rollback"]
    assert wf["concurrency"]["cancel-in-progress"] is False


def test_workflow_pins_actions_and_isolates_secrets(wf: dict[Any, Any]) -> None:
    uses = [s["uses"] for s in steps(wf) if "uses" in s]
    assert uses
    for u in uses:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", u), u
    for s in steps(wf):
        assert "${{" not in s.get("run", "")
    assert "secrets." not in json.dumps(wf["jobs"]["verify"])
    assert wf["jobs"]["deploy"]["environment"]["name"]
    assert wf["permissions"] == {"contents": "read"}


def test_workflow_runs_checks_before_deploy(wf: dict[Any, Any]) -> None:
    runs = "\n".join(s.get("run", "") for s in wf["jobs"]["verify"]["steps"])
    for cmd in ("npm ci --prefix workers/web-ui-static", "npm test --prefix workers/web-ui-bff",
                "npm test --prefix workers/web-ui-static", "npm run build --prefix workers/web-ui-static",
                "playwright install --with-deps chromium", "playwright test", "cli.js dry-run"):
        assert cmd in runs
    deploy = "\n".join(s.get("run", "") for s in wf["jobs"]["deploy"]["steps"])
    assert '--commit "$GITHUB_SHA"' in deploy


def test_workflow_satisfies_ops_policy(wf: dict[Any, Any]) -> None:
    assert policy.check_workflow(WORKFLOW.name, wf, load_schedule()) == []
    assert policy.check_secrets({WORKFLOW.name: text(WORKFLOW)}, policy.load_registry(), require_all=False) == []


def test_release_tags_commit_and_rolls_back() -> None:
    cli, rel = text(STATIC / "deploy" / "cli.js"), text(STATIC / "deploy" / "release.js")
    assert '["web-ui-bff", "web-ui-static"]' in cli
    assert '"--tag", tag' in cli and '"rollback"' in cli
    assert "tag: commit" in rel
    assert not list((ROOT / "scripts").glob("_deploy_web_ui_*.py"))


def test_contract_doc_covers_exit_codes_and_routes() -> None:
    doc = text(ROOT / "docs" / "contracts" / "adr006_web.md")
    for route in re.findall(r'"((?:GET|POST|PATCH) /v1/[\w/]+)":', text(BFF / "src" / "handler.js")):
        assert route in doc, route
    for status in re.findall(r'done\("(\w+)"', text(STATIC / "deploy" / "release.js")):
        assert status in doc, status
