// GitHub API クライアント。再試行と外部リクエスト数の上限を持つ。
import { slotIdFromTitle } from "./schedule.js";

export const API = "https://api.github.com";
export const API_VERSION = "2026-03-10";
const RETRYABLE = new Set([429, 500, 502, 503, 504]);
const PER_PAGE = 50;
const MAX_PAGES = 4;
const MAX_BACKOFF = 10_000;

export class GitHubError extends Error {
  constructor(what, status, message = "") {
    super(`${what}: ${status || "network"}${message ? ` ${message}` : ""}`);
    this.what = what;
    this.status = status;
  }
  get auth() {
    return this.status === 401;
  }
}

export class BudgetError extends Error {
  constructor() {
    super("subrequest budget exhausted");
  }
}

export function createHttp({ fetchImpl, sleep, cfg }) {
  const d = cfg.dispatch;
  const state = { used: 0 };
  async function once(url, init) {
    if (state.used >= d.max_subrequests) throw new BudgetError();
    state.used++;
    const res = await fetchImpl(url, { ...init, redirect: "manual", signal: AbortSignal.timeout(d.http_timeout_ms) });
    return { status: res.status, headers: res.headers, text: await res.text() };
  }
  function backoff(i, res) {
    const base = d.http_backoff_ms * 2 ** i;
    const after = Number(res?.headers?.get("retry-after") || 0) * 1000;
    return Math.min(MAX_BACKOFF, Math.max(base, Number.isFinite(after) ? after : 0));
  }
  return { once, backoff, sleep, state, retries: d.http_retries };
}

function headers(token) {
  return {
    Authorization: `Bearer ${token}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": API_VERSION,
    "Content-Type": "application/json",
    "User-Agent": "stockradar-github-cron-dispatcher",
  };
}

function parse(text) {
  try {
    return text ? JSON.parse(text) : null;
  } catch {
    return null;
  }
}

const fail = (what, res) => new GitHubError(what, res.status, String(parse(res.text)?.message || "").slice(0, 120));

/** 冪等な呼出し。 */
export async function call(http, what, token, method, path, body) {
  for (let i = 0; ; i++) {
    let res;
    try {
      res = await http.once(API + path, {
        method, headers: headers(token), body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch (err) {
      if (err instanceof BudgetError) throw err;
      if (i >= http.retries) throw new GitHubError(what, 0, err?.name || "error");
      await http.sleep(http.backoff(i));
      continue;
    }
    if (res.status >= 200 && res.status < 300) return { body: parse(res.text), headers: res.headers };
    if (!RETRYABLE.has(res.status) || i >= http.retries) throw fail(what, res);
    await http.sleep(http.backoff(i, res));
  }
}

function toRun(r) {
  const created = Date.parse(r.created_at);
  return {
    id: r.id, slotId: slotIdFromTitle(r.display_title), status: r.status, conclusion: r.conclusion,
    created, updated: Date.parse(r.updated_at) || created,
  };
}

export function createGitHub(http, cfg, token, onHeaders = () => {}) {
  const base = `/repos/${cfg.owner}/${cfg.repo}/actions`;
  const wf = (name) => `${base}/workflows/${encodeURIComponent(name)}`;

  async function listRuns(workflow, since) {
    const runs = new Map();
    const created = `>=${new Date(since).toISOString().slice(0, 19)}Z`;
    for (let page = 1; page <= MAX_PAGES; page++) {
      const q = new URLSearchParams({
        event: "workflow_dispatch", branch: cfg.ref, created, per_page: String(PER_PAGE),
        page: String(page), exclude_pull_requests: "true",
      });
      const { body, headers: h } = await call(http, `list ${workflow}`, token, "GET", `${wf(workflow)}/runs?${q}`);
      onHeaders(h);
      if (!Array.isArray(body?.workflow_runs)) throw new GitHubError(`list ${workflow}`, 200, "malformed response");
      for (const r of body.workflow_runs) {
        if (r.head_branch !== cfg.ref || r.event !== "workflow_dispatch") continue;
        runs.set(r.id, toRun(r));
      }
      if (body.workflow_runs.length < PER_PAGE) return [...runs.values()];
    }
    throw new GitHubError(`list ${workflow}`, 0, "too many pages");
  }

  /** 取り消された実行でジョブが 1 つでも動いたか。 */
  async function hasStarted(runId) {
    const { body } = await call(http, "jobs", token, "GET", `${base}/runs/${runId}/jobs?filter=all&per_page=100`);
    if (!Array.isArray(body?.jobs)) throw new GitHubError("jobs", 200, "malformed response");
    return body.jobs.some((j) => ["success", "failure", "timed_out"].includes(j.conclusion)
      || (j.steps || []).some((s) => s.status === "in_progress"
        || (s.conclusion && !["skipped", "cancelled"].includes(s.conclusion))));
  }

  /** 応答が不明なときは、新しい実行ができていないことを確かめてから再送する。 */
  async function dispatch(workflow, inputs, known, since) {
    let last;
    for (let i = 0; i <= http.retries; i++) {
      if (i > 0) {
        await http.sleep(http.backoff(i - 1, last));
        const fresh = (await listRuns(workflow, since)).find((r) => r.slotId === inputs.slot_id && !known.has(r.id));
        if (fresh) return fresh.id;
      }
      try {
        last = await http.once(API + `${wf(workflow)}/dispatches`, {
          method: "POST", headers: headers(token), body: JSON.stringify({ ref: cfg.ref, inputs }),
        });
      } catch (err) {
        if (err instanceof BudgetError) throw err;
        last = undefined;
        continue;
      }
      if (last.status === 200 || last.status === 201 || last.status === 204) {
        return parse(last.text)?.workflow_run_id ?? null;
      }
      if (!RETRYABLE.has(last.status)) throw fail(`dispatch ${workflow}`, last);
    }
    throw last ? fail(`dispatch ${workflow}`, last) : new GitHubError(`dispatch ${workflow}`, 0);
  }

  return { listRuns, hasStarted, dispatch };
}
