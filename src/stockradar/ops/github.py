"""GitHub Actions API の最小クライアント。"""
from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol
from urllib.parse import quote

from stockradar.core.outcome import PipelineError
from stockradar.ops.common import env_get, env_of, iso, log, utc
from stockradar.ops.http import RETRYABLE, Http, HttpError, RequestsHttp, Response, TransportError, with_retry
from stockradar.ops.schedule import load_schedule, slot_id_from_title

API = "https://api.github.com"
API_VERSION = "2026-03-10"
MAX_PAGES = 20


@dataclass(frozen=True)
class GhRun:
    id: int
    workflow: str
    title: str
    status: str
    conclusion: str | None
    branch: str
    event: str
    created_at: datetime
    updated_at: datetime
    run_attempt: int = 1

    @property
    def active(self) -> bool:
        return self.status != "completed"

    @property
    def slot_id(self) -> str | None:
        return slot_id_from_title(self.title)

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "GhRun":
        return cls(int(d["id"]), str(d.get("path") or "").split("@")[0].rsplit("/", 1)[-1],
                   str(d.get("display_title") or ""), str(d.get("status") or ""), d.get("conclusion"),
                   str(d.get("head_branch") or ""), str(d.get("event") or ""), utc(d["created_at"]),
                   utc(d.get("updated_at") or d["created_at"]), int(d.get("run_attempt") or 1))


class GitHub(Protocol):
    def get_run(self, run_id: int) -> GhRun | None:
        """存在しなければ None。"""

    def list_runs(self, workflow: str, since: datetime) -> list[GhRun]:
        """main 上の workflow_dispatch 実行。"""

    def dispatch(self, workflow: str, inputs: Mapping[str, str]) -> int | None: ...

    def open_issues(self) -> list[dict[str, Any]]: ...

    def workflow_state(self, workflow: str) -> str | None: ...


def _retryable(r: Response) -> bool:
    if r.status in RETRYABLE:
        return True
    return r.status == 403 and (r.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in r.headers)


class GitHubClient:
    def __init__(self, repository: str, token: str, *, ref: str = "main", http: Http | None = None,
                 sleep: Callable[[float], None] = time.sleep, retries: int = 3):
        self.base = f"{API}/repos/{repository}"
        self.ref, self.http, self.sleep, self.retries = ref, http or RequestsHttp(), sleep, retries
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": API_VERSION, "User-Agent": "stockradar-ops"}

    def _get(self, path: str, what: str, params: Mapping[str, Any] | None = None) -> Response:
        return with_retry(self.http, "GET", self.base + path, what=what, retries=self.retries, sleep=self.sleep,
                          retryable=_retryable, headers=self._headers, params=params)

    def _json(self, path: str, what: str, params: Mapping[str, Any] | None = None) -> Any:
        r = self._get(path, what, params)
        if not r.ok:
            raise HttpError(what, r.status)
        return r.json()

    def get_run(self, run_id: int) -> GhRun | None:
        r = self._get(f"/actions/runs/{int(run_id)}", "github get_run")
        if r.status == 404:
            return None
        if not r.ok:
            raise HttpError("github get_run", r.status)
        return GhRun.from_json(r.json())

    def list_runs(self, workflow: str, since: datetime) -> list[GhRun]:
        out: dict[int, GhRun] = {}
        created = ">=" + iso(since.replace(microsecond=0))
        for page in range(1, MAX_PAGES + 1):
            body = self._json(f"/actions/workflows/{quote(workflow)}/runs", "github list_runs",
                              {"event": "workflow_dispatch", "branch": self.ref, "created": created,
                               "per_page": 100, "page": page, "exclude_pull_requests": "true"})
            runs = body.get("workflow_runs") or []
            for d in runs:
                run = GhRun.from_json(d)
                out[run.id] = run
            if len(runs) < 100:
                return list(out.values())
        raise HttpError("github list_runs", 0, "too many pages")

    def dispatch(self, workflow: str, inputs: Mapping[str, str]) -> int | None:
        """応答が不明なときは、新しい実行ができていないことを確かめてから再送する。"""
        slot_id = inputs.get("slot_id")
        since = datetime.fromtimestamp(time.time() - 600, timezone.utc)
        before = {r.id for r in self.list_runs(workflow, since) if r.slot_id == slot_id}
        url = f"{self.base}/actions/workflows/{quote(workflow)}/dispatches"
        status = 0
        for i in range(self.retries + 1):
            if i:
                self.sleep(2.0 ** i)
                new = [r for r in self.list_runs(workflow, since) if r.slot_id == slot_id and r.id not in before]
                if new:
                    return new[0].id
                log.warning("github dispatch %s: retry %d/%d", workflow, i, self.retries)
            try:
                r = self.http.request("POST", url, headers=self._headers,
                                      json={"ref": self.ref, "inputs": dict(inputs)})
            except TransportError:
                status = 0
                continue
            if r.status in (200, 201, 204):
                body = r.json_or_none() or {}
                return int(body["workflow_run_id"]) if body.get("workflow_run_id") else None
            status = r.status
            if not _retryable(r):
                break
        raise HttpError(f"github dispatch {workflow}", status)

    def open_issues(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            items = self._json("/issues", "github issues", {"state": "open", "per_page": 100, "page": page})
            out += [i for i in items if "pull_request" not in i]
            if len(items) < 100:
                return out
        raise HttpError("github issues", 0, "too many pages")

    def workflow_state(self, workflow: str) -> str | None:
        r = self._get(f"/actions/workflows/{quote(workflow)}", "github workflow")
        if r.status == 404:
            return None
        if not r.ok:
            raise HttpError("github workflow", r.status)
        return str(r.json().get("state"))


def github_from_env(env: Mapping[str, str] | None = None, http: Http | None = None) -> GitHubClient:
    e = env_of(env)
    token = env_get(e, "GITHUB_TOKEN") or env_get(e, "GH_TOKEN")
    if not token:
        raise PipelineError("preflight_failed", "GITHUB_TOKEN is not set")
    sched = load_schedule()
    return GitHubClient(env_get(e, "GITHUB_REPOSITORY") or sched.repository, token, ref=sched.ref, http=http)


@dataclass
class FakeGitHub:
    runs: dict[int, GhRun] = field(default_factory=dict)
    issues: list[dict[str, Any]] = field(default_factory=list)
    workflows: dict[str, str] = field(default_factory=dict)
    dispatched: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    fail: set[str] = field(default_factory=set)

    def _check(self, what: str) -> None:
        if what in self.fail:
            raise HttpError(f"github {what}", 500)

    def add(self, run_id: int, workflow: str, title: str = "", status: str = "completed",
            conclusion: str | None = "success", at: datetime | None = None, branch: str = "main",
            event: str = "workflow_dispatch") -> GhRun:
        t = at or datetime(2027, 1, 4, tzinfo=timezone.utc)
        run = GhRun(run_id, workflow, title, status, conclusion if status == "completed" else None, branch, event,
                    t, t)
        self.runs[run_id] = run
        return run

    def get_run(self, run_id: int) -> GhRun | None:
        self._check("get_run")
        return self.runs.get(run_id)

    def list_runs(self, workflow: str, since: datetime) -> list[GhRun]:
        self._check("list_runs")
        return [r for r in self.runs.values() if r.workflow == workflow and r.created_at >= since]

    def dispatch(self, workflow: str, inputs: Mapping[str, str]) -> int | None:
        self._check("dispatch")
        self.dispatched.append((workflow, dict(inputs)))
        return 1000 + len(self.dispatched)

    def open_issues(self) -> list[dict[str, Any]]:
        self._check("open_issues")
        return list(self.issues)

    def workflow_state(self, workflow: str) -> str | None:
        self._check("workflow_state")
        return self.workflows.get(workflow)
