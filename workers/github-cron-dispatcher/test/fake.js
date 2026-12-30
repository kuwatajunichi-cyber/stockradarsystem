import generated from "../src/schedule.generated.json" with { type: "json" };
import { runTick } from "../src/dispatch.js";
import { makeCalendar, openSlots } from "../src/schedule.js";

export const T = (s) => Date.parse(s.length === 16 ? `${s}:00Z` : s);
const iso = (ms) => new Date(ms).toISOString();

export function config(from = "2027-01-01") {
  const cfg = structuredClone(generated);
  for (const j of cfg.jobs) j.enabled_from = from;
  return cfg;
}

export const ENV = { GH_DISPATCH_TOKEN: "test-pat", HEALTHCHECKS_PING_KEY: "testkey" };

export class FakeGitHub {
  constructor(cfg = config()) {
    this.cfg = cfg;
    this.runs = [];
    this.calls = [];
    this.pings = [];
    this.dispatched = [];
    this.faults = []; // (method, url) => Response | "throw" | "lost" | undefined
    this.headers = {};
    this.now = 0;
    this.seq = 100;
    this.fetch = this.fetch.bind(this);
  }

  wf(slot) {
    return this.cfg.jobs.find((j) => j.id === slot.split(":")[0]).workflow;
  }

  add(slot, conclusion, created, updated = created, extra = {}) {
    const run = {
      id: ++this.seq, workflow: this.wf(slot), display_title: `${slot.split(":")[0]} [${slot}]`,
      status: conclusion ? "completed" : "in_progress", conclusion: conclusion || null,
      head_branch: "main", event: "workflow_dispatch", created_at: iso(T(created)), updated_at: iso(T(updated)),
      jobs: [], ...extra,
    };
    this.runs.push(run);
    return run;
  }

  /** now 時点で期限内の枠を、except 以外すべて成功済みにする。 */
  settle(now, ...except) {
    for (const s of openSlots(this.cfg, makeCalendar(this.cfg.calendar), T(now))) {
      if (!except.includes(s.id) && !this.runs.some((r) => r.display_title.includes(`[${s.id}]`))) {
        this.add(s.id, "success", iso(s.start));
      }
    }
    return this;
  }

  async fetch(url, init = {}) {
    const u = new URL(url);
    const method = init.method || "GET";
    if (u.hostname === "hc-ping.com") {
      this.pings.push({ path: u.pathname, body: init.body });
      return new Response("OK");
    }
    this.calls.push({ method, path: u.pathname, headers: init.headers, body: init.body && JSON.parse(init.body) });
    let fault;
    for (const f of this.faults) {
      fault = f(method, u.pathname);
      if (fault) break;
    }
    if (fault === "throw") throw new TypeError("network");
    if (fault instanceof Response) return fault;
    const res = this.route(method, u, init);
    return fault === "lost" ? new Response("{}", { status: 502 }) : res;
  }

  json(body, status = 200) {
    return new Response(JSON.stringify(body), { status, headers: this.headers });
  }

  route(method, u, init) {
    let m;
    if (u.pathname.endsWith("/access_tokens")) return this.json({ token: "inst-token" }, 201);
    if ((m = /workflows\/([^/]+)\/runs$/.exec(u.pathname))) {
      const since = Date.parse(u.searchParams.get("created").slice(2));
      const per = Number(u.searchParams.get("per_page"));
      const page = Number(u.searchParams.get("page"));
      const all = this.runs.filter((r) => r.workflow === m[1] && Date.parse(r.created_at) >= since).reverse();
      return this.json({ workflow_runs: all.slice((page - 1) * per, page * per) });
    }
    if ((m = /runs\/(\d+)\/jobs$/.exec(u.pathname))) {
      return this.json({ jobs: this.runs.find((r) => r.id === Number(m[1])).jobs });
    }
    if ((m = /workflows\/([^/]+)\/dispatches$/.exec(u.pathname))) {
      const { inputs, ref } = JSON.parse(init.body);
      this.dispatched.push({ workflow: m[1], ref, ...inputs });
      const run = this.add(inputs.slot_id, null, iso(this.now), iso(this.now), { status: "queued" });
      return this.json({ workflow_run_id: run.id });
    }
    return this.json({ message: "Not Found" }, 404);
  }

  /** 条件に合う呼出しを n 回失敗させる。 */
  fault(match, make, n = Infinity) {
    this.faults.push((method, path) => (n > 0 && match(method, path) ? (n--, make()) : undefined));
    return this;
  }

  tick(now, env = ENV) {
    this.now = T(now);
    return runTick({ cfg: this.cfg, env, now: this.now, fetchImpl: this.fetch, sleep: async () => {} });
  }

  get ids() {
    return this.dispatched.map((d) => d.slot_id);
  }
}

export const status = (code) => () => new Response(JSON.stringify({ message: "x" }), { status: code });
