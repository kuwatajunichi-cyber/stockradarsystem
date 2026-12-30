from __future__ import annotations

import io
import sys
from datetime import date, datetime, timedelta, timezone

import pytest
import yaml

from stockradar.core.outcome import Outcome, PipelineError
from stockradar.ops import checks as C
from stockradar.ops import policy as P
from stockradar.ops import slots as L
from stockradar.ops.github import FakeGitHub
from stockradar.ops.http import FakeHttp, HttpError, json_response
from stockradar.ops.mirror import TARGETS, FakeMirror
from stockradar.ops.runlog import run_logged
from stockradar.core.settings import load_config
from stockradar.ops.schedule import INPUT_NAMES, load_schedule, parse_schedule
from stockradar.store.fake import FakeStore

pytestmark = pytest.mark.unit

T0 = datetime(2027, 1, 13, 6, 50, tzinfo=timezone.utc)
NOW = T0 + timedelta(hours=3)
DAY = date(2027, 1, 13)
SB = {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_PUBLISHABLE_KEY": "pub"}


def test_reap_stale_runs():  # F60
    store, gh = FakeStore(now=T0), FakeGitHub()
    sid = "daily:2027-01-13"
    s = parse_schedule({**load_config("schedule.yaml"), "enabled_from": "2027-01-01"})
    L.claim(store, sid, workflow="daily.yml", github_run_id=1, attempt=1, ref="main", now=T0, schedule=s)
    done = store.start_run("daily.yml", 1, 1, DAY, "normal", sid)
    live = store.start_run("unknown.yml", 2, 1, DAY, "normal", None)
    gone = store.start_run("smoke-test", 3, 1, None, "normal", None)
    store.now = NOW
    fresh = store.start_run("daily.yml", 4, 1, DAY, "normal", None)
    gh.add(1, "daily.yml", conclusion="cancelled")
    gh.add(2, "unknown.yml", status="in_progress")

    dry = C.reap_stale_runs(store, gh, NOW, dry_run=True)
    assert len(dry.detail["closed"]) == 2 and store.runs[done]["status"] == "running"
    out = C.reap_stale_runs(store, gh, NOW)
    assert out.reasons == ("stale_runs_closed",) and out.detail["released_slots"] == [sid]
    assert store.runs[done]["reasons"] == ["cancelled"] and store.runs[gone]["reasons"] == ["stale_run"]
    assert store.runs[live]["status"] == store.runs[fresh]["status"] == "running"
    assert L.get_slot(store, sid).status == "failed"


def test_reap_keeps_runs_when_github_fails():
    store, gh = FakeStore(now=T0), FakeGitHub(fail={"get_run"})
    rid = store.start_run("daily.yml", 1, 1, DAY, "normal", None)
    assert C.reap_stale_runs(store, gh, NOW).failed and store.runs[rid]["status"] == "running"


def test_calendar():  # F102
    assert C.check_calendar(DAY, horizon=DAY + timedelta(days=179)).reasons == ("calendar_expiring",)
    assert C.check_calendar(DAY, horizon=DAY + timedelta(days=180)).status == "success"
    assert C.check_calendar(DAY).status == "success"


def test_flags():
    assert C.check_feature_flags(DAY).status == "success"
    out = C.check_feature_flags(DAY, flags={"a": {"remove_after": "2027-01-12"}, "b": {}, "c": {"remove_after": DAY}})
    assert out.reasons == ("config_drift",) and out.detail == {"expired_flags": ["a"], "invalid_flags": ["b"]}


def test_signup():
    def run(resp):
        http = FakeHttp(lambda c: resp)
        return C.check_signup_disabled(env=SB, http=http, sleep=lambda s: None), http

    out, http = run(json_response(200, {"disable_signup": True}))
    assert out.status == "success" and http.calls[0].url == "https://x.supabase.co/auth/v1/settings"
    assert run(json_response(200, {"disable_signup": False}))[0].reasons == ("signup_enabled",)
    assert run(json_response(200, {}))[0].failed
    with pytest.raises(HttpError):
        run(json_response(401, {}))
    with pytest.raises(PipelineError):
        C.check_signup_disabled(env={})


def test_issues():  # F68
    gh = FakeGitHub(issues=[{"number": 1, "updated_at": "2026-01-01T00:00:00Z"},
                            {"number": 2, "updated_at": "2027-01-01T00:00:00Z"}])
    out = C.check_stale_issues(gh, NOW)
    assert out.reasons == ("issues_stale",) and out.detail["stale_issues"] == [1]


def test_readonly():
    gh = FakeGitHub(workflows={"regenerate.yml": "active", "derived_backfill.yml": "active"})
    assert C.check_readonly_workflows(gh, {"regenerate.yml": Outcome.of}).status == "success"

    def boom():
        raise RuntimeError("x")

    out = C.check_readonly_workflows(gh, {"regenerate.yml": boom})
    assert out.failed and out.detail["stages"]["derived_backfill.yml"]["status"] == "success"
    gh.workflows["derived_backfill.yml"] = "disabled_manually"
    assert C.check_readonly_workflows(gh).reasons == ("config_drift",)


def test_runner_isolates_failures():
    def boom():
        raise RuntimeError("https://secret.test/x broke")

    def soft():
        raise PipelineError("config_drift", "x")

    ran = []
    tasks = [C.Task("a", boom), C.Task("b", lambda: ran.append(1) or Outcome.of(["missing_days"])),
             C.Task("c", lambda: None), C.Task("d", soft), C.Task("w", boom, "weekly"), C.Task("m", boom, "monthly")]
    out = C.run_tasks(tasks, DAY)
    assert ran and out.detail["failed_tasks"] == ["a", "c", "d"]
    assert "secret.test" not in str(out.detail) and "missing_days" in out.reasons
    assert out.detail["stages"]["w"]["reasons"] == ["check_skipped"]
    assert "w" in C.run_tasks(tasks, DAY, force=True).detail["failed_tasks"]
    assert C.is_due("weekly", date(2027, 1, 4)) and C.is_due("monthly", date(2027, 1, 5))
    with pytest.raises(PipelineError):
        C.run_tasks([tasks[0], tasks[0]], DAY)


def test_run_maintenance():
    store = FakeStore(now=T0)
    gh = FakeGitHub(workflows={"regenerate.yml": "active", "derived_backfill.yml": "active"})
    kw = {"github": gh, "env": SB, "http": FakeHttp(lambda c: json_response(200, {"disable_signup": True})),
          "mirrors": {t: FakeMirror() for t in TARGETS}, "force": True}
    out = C.run_maintenance(store, NOW, day=DAY, dry_run=True, extra=[C.Task("gc", Outcome.of)], **kw)
    assert out.status == "success" and "gc" in out.detail["stages"] and L.list_slots(store) == []
    out = C.run_maintenance(store, NOW, day=DAY, dry_run=False, **kw)
    assert out.reasons == ("slot_missed",)


def test_missing_github_token_fails_only_its_tasks():
    out = C.run_maintenance(FakeStore(), NOW, day=DAY, dry_run=True, env={},
                            mirrors={t: FakeMirror() for t in TARGETS})
    assert out.detail["failed_tasks"] == ["stale_runs"]


# ---- policy

S = load_schedule()


def good_workflows():
    reg = P.load_registry()["entries"]
    env = {n: f"${{{{ secrets.{n} }}}}" for n, e in reg.items() if e["required"] and e["kind"] == "secret"
           and "github" in e["where"]}
    docs = {}
    for j in S.jobs.values():
        docs[j.workflow] = {
            "run-name": f"{j.id} [${{{{ inputs.slot_id }}}}]",
            "on": {"workflow_dispatch": {"inputs": {i: {} for i in INPUT_NAMES}}},
            "permissions": {"contents": "read"}, "concurrency": {"group": j.concurrency_group}, "env": env,
            "jobs": {"run": {"runs-on": "ubuntu-latest", "timeout-minutes": 10, "steps": []}}}
    docs["fallback_dispatch.yml"] = {
        "on": {"schedule": [{"cron": S.fallback["cron"]}]}, "permissions": {"contents": "read"},
        "jobs": {"run": {"timeout-minutes": 5, "permissions": {"actions": "write"}}}}
    return docs


def write(root, docs):
    d = root / ".github/workflows"
    d.mkdir(parents=True, exist_ok=True)
    for n, doc in docs.items():
        (d / n).write_text(yaml.safe_dump(doc), encoding="utf-8")


def test_policy_accepts_conforming_repo(tmp_path):
    write(tmp_path, good_workflows())
    assert P.check_repo(tmp_path) == []
    assert P.main(["check", "--root", str(tmp_path)]) == 0


@pytest.mark.parametrize("mutate,needle", [
    (lambda d: d["on"].update(schedule=[{"cron": "0 0 * * *"}]), "schedule trigger"),
    (lambda d: d["jobs"]["run"].pop("timeout-minutes"), "timeout-minutes"),
    (lambda d: d["permissions"].update(contents="write"), "write permission contents"),
    (lambda d: d["jobs"]["run"].update(permissions={"actions": "write"}), "not allowed"),
    (lambda d: d.pop("permissions"), "permissions are required"),
    (lambda d: d["jobs"]["run"]["steps"].append({"uses": "actions/upload-artifact@v7"}), "retention-days"),
    (lambda d: d["on"]["workflow_dispatch"]["inputs"].pop("slot_id"), "input slot_id"),
    (lambda d: d.update({"run-name": "daily"}), "run-name"),
    (lambda d: d.pop("concurrency"), "concurrency"),
])
def test_policy_violations(mutate, needle):
    doc = good_workflows()["daily.yml"]
    mutate(doc)
    assert any(needle in e for e in P.check_workflow("daily.yml", doc, S))


def test_policy_retired_and_secrets(tmp_path):
    docs = good_workflows()
    docs["cleanup_releases.yml"] = {}
    docs["daily.yml"]["env"] = {**docs["daily.yml"]["env"], "X": "${{ secrets.GDRIVE_SA_JSON }}",
                                "Y": "${{ secrets.UNKNOWN }}"}
    write(tmp_path, docs)
    errs = " ".join(P.check_repo(tmp_path))
    assert "retired workflow" in errs and "retired secret GDRIVE_SA_JSON" in errs and "UNKNOWN" in errs
    assert P.main(["check", "--root", str(tmp_path)]) == 2
    assert P.check_secrets({}, P.load_registry())
    assert P.referenced("jobs:\n  a:\n    if: vars.WEB_DEPLOY_ENABLED == 'true'\n") == {("vars", "WEB_DEPLOY_ENABLED")}


def test_registry_covers_ops_env():
    import re

    from stockradar.core.settings import repo_root

    names = set(P.load_registry()["entries"])
    pat = re.compile(r"\b((?:GDRIVE|DROPBOX|HEALTHCHECKS|GH|SUPABASE)_[A-Z0-9_]+)\b")
    files = [*(repo_root() / "src/stockradar/ops").glob("*.py"),
             *(repo_root() / "workers/github-cron-dispatcher/src").glob("*.js"), repo_root() / "config/schedule.yaml"]
    used = {m for f in files for m in pat.findall(f.read_text(encoding="utf-8"))}
    used -= {"HEALTHCHECKS_JSON"}
    assert used and used <= names, used - names


# ---- F97

def test_runlog_keeps_output_on_failure(tmp_path):
    buf = io.StringIO()
    code = "import sys; print('partial'); print('err', file=sys.stderr); sys.exit(3)"
    r = run_logged([sys.executable, "-c", code], tmp_path / "l.txt", stream=buf)
    assert r.returncode == 3 and "partial" in buf.getvalue() and "err" in r.log.read_text()
    buf = io.StringIO()
    run_logged([sys.executable, "-c", code], tmp_path / "l.txt", stdout_path=tmp_path / "o", stream=buf)
    assert "partial" in buf.getvalue()
    assert run_logged(["no-such-binary-xyz"], tmp_path / "m.txt", stream=buf).returncode == 127
