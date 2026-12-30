import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { createFakeBackend } from "../../web-ui-bff/dev/fakes.js";
import { buildCsp, buildSecurityHeaders, renderHeadersFile } from "../build/security.js";
import { EXIT, manualRollback, release } from "../deploy/release.js";
import { startHarness } from "../dev/harness.js";
import security from "../security.config.js";
import { createStaticHandler, sanitizeCspReport } from "../src/handler.js";

const read = (p) => JSON.parse(fs.readFileSync(new URL(p, import.meta.url), "utf8"));
const ui = read("../wrangler.jsonc");
const bff = read("../../web-ui-bff/wrangler.jsonc");
const opts = { cspMode: security.cspMode, supabaseUrl: ui.vars.SUPABASE_URL, bffOrigin: ui.vars.BFF_ORIGIN, r2Origin: security.r2Origin };

test("CSP is enforced by default and can switch to report-only", () => {
  assert.equal(security.cspMode, "enforce");
  assert.equal(security.r2Origin, `https://${bff.vars.R2_ACCOUNT_ID}.r2.cloudflarestorage.com`);
  const csp = buildCsp(opts);
  assert.match(csp, /script-src 'self';/);
  assert.doesNotMatch(csp, /unsafe-eval|\*/);
  assert.ok(buildSecurityHeaders(opts)["Content-Security-Policy"]);
  const ro = buildSecurityHeaders({ ...opts, cspMode: "report-only" });
  assert.ok(ro["Content-Security-Policy-Report-Only"] && !ro["Content-Security-Policy"]);
  assert.throws(() => buildSecurityHeaders({ ...opts, cspMode: "off" }));
  assert.throws(() => buildCsp({ ...opts, bffOrigin: "http://127.0.0.1:1" }));
  assert.throws(() => buildCsp({ ...opts, bffOrigin: "https://a.example/path" }));
  assert.match(renderHeadersFile(buildSecurityHeaders(opts)), /^\/\*\n  Content-Security-Policy: /);
});

test("static worker serves config, version and csp reports", async () => {
  const logs = [];
  const h = createStaticHandler({ log: (l) => logs.push(l) });
  const env = { ...ui.vars, SUPABASE_PUBLISHABLE_KEY: "pub", CF_VERSION_METADATA: { id: "v", tag: "t" },
    ASSETS: { fetch: async () => Response.json(buildSecurityHeaders(opts)) } };
  const call = (p, init, e = env) => h.fetch(new Request("https://ui.test" + p, init), e);
  const cfg = await call("/config.json");
  assert.equal((await cfg.json()).emailRedirectTo, "https://ui.test/");
  assert.ok(cfg.headers.get("content-security-policy"));
  assert.equal((await call("/config.json", {}, { ...env, SUPABASE_PUBLISHABLE_KEY: "" })).status, 503);
  assert.equal((await (await call("/version.json")).json()).commit, "t");
  const body = JSON.stringify({ "csp-report": { "effective-directive": "script-src", "blocked-uri": "inline", "document-uri": "https://ui.test/#access_token=abc" } });
  assert.equal((await call("/csp-report", { method: "POST", body })).status, 204);
  assert.ok(!logs.join().includes("abc"));
  assert.equal((await call("/csp-report", { method: "POST", body: "x".repeat(9000) })).status, 413);
  assert.equal((await call("/csp-report", { method: "POST", body: "{" })).status, 400);
  assert.equal((await call("/csp-report")).status, 405);
  assert.equal(sanitizeCspReport([{ body: { effectiveDirective: "img-src", blockedURL: "data:x" } }])[0].blocked, "data:");
  const broken = createStaticHandler({ log: () => {} });
  assert.equal((await broken.fetch(new Request("https://ui.test/config.json"), { ASSETS: { fetch: async () => new Response("", { status: 404 }) } })).status, 503);
});

test("dev harness serves the real handlers", async () => {
  const dist = fs.mkdtempSync(path.join(os.tmpdir(), "web-dist-"));
  fs.writeFileSync(path.join(dist, "index.html"), "<html></html>");
  const h = await startHarness({ dist });
  try {
    const cfg = await (await fetch(h.uiOrigin + "/config.json")).json();
    const { access_token } = await h.session();
    const r = await fetch(cfg.bffOrigin + "/v1/mint", { method: "POST", headers: { authorization: "Bearer " + access_token },
      body: JSON.stringify({ as_of: "2026-12-29", benchmark: "topix", protocol: 2 }) });
    const m = await r.json();
    assert.equal((await (await fetch(m.signed_url)).arrayBuffer()).byteLength, m.size_bytes);
  } finally {
    await h.close();
    fs.rmSync(dist, { recursive: true });
  }
});

const SHA = "a".repeat(40);
const id = (n) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const fast = { attempts: 2, sleep: async () => {} };

async function fakeCloud() {
  const origins = { "web-ui-bff": "https://bff.test", "web-ui-static": "https://ui.test" };
  const headers = buildSecurityHeaders(opts);
  const c = { seq: 10, log: [], active: {}, hist: {}, tags: {}, broken: new Set(), failDeploy: null, failRollback: false, secrets: ["S"] };
  for (const [i, w] of Object.keys(origins).entries()) { c.active[w] = id(i); c.hist[w] = [id(i)]; }
  const be = await createFakeBackend({ staticOrigin: origins["web-ui-static"] });
  const st = createStaticHandler({ log: () => {} });
  const assets = { fetch: async (req) => {
    const p = new URL(req.url).pathname;
    if (p === "/security-headers.json") return Response.json(headers);
    if (p.endsWith(".js")) return new Response("1", { headers: { "content-type": "text/javascript" } });
    return new Response('<div id="login-shell"></div><script src="/assets/i.js"></script>', { headers });
  } };
  c.http = async (url, init = {}) => {
    const u = new URL(url);
    const w = u.origin === origins["web-ui-bff"] ? "web-ui-bff" : "web-ui-static";
    if (c.broken.has(w)) return { status: 500, headers: {}, text: "" };
    const meta = { id: c.active[w], tag: c.tags[c.active[w]] };
    const req = new Request(url, init);
    const res = w === "web-ui-bff" ? await be.handler.fetch(req, { ...be.env, CF_VERSION_METADATA: meta })
      : await st.fetch(req, { ASSETS: assets, CF_VERSION_METADATA: meta, SUPABASE_URL: "https://s.test", SUPABASE_PUBLISHABLE_KEY: "p", BFF_ORIGIN: origins["web-ui-bff"] });
    return { status: res.status, headers: Object.fromEntries(res.headers), text: await res.text() };
  };
  c.platform = {
    secrets: async () => c.secrets,
    current: async (w) => c.active[w],
    history: async (w) => c.hist[w],
    dryRun: async () => {},
    deploy: async (w, { tag }) => {
      if (c.failDeploy === w) throw new Error("deploy failed");
      const v = id(c.seq++);
      c.tags[v] = tag; c.active[w] = v; c.hist[w].unshift(v); c.log.push("deploy " + w);
      return v;
    },
    rollback: async (w, v) => {
      if (c.failRollback) throw new Error("rollback failed");
      c.active[w] = v; c.hist[w].unshift(v); c.log.push("rollback " + w);
    },
  };
  c.args = { platform: c.platform, http: c.http, origins, headers, commit: SHA, runUrl: "https://run",
    workers: Object.keys(origins).map((name) => ({ name, secrets: ["S"] })) };
  return c;
}

test("release deploys BFF first and records measured versions", async () => {
  const c = await fakeCloud();
  const { code, report } = await release(c.args, fast);
  assert.equal(code, EXIT.ok, report.summary);
  assert.deepEqual(c.log, ["deploy web-ui-bff", "deploy web-ui-static"]);
  assert.equal(report.deployments["web-ui-bff"].checks.commit, SHA);
  assert.equal(report.deployments["web-ui-static"].deployed, c.active["web-ui-static"]);
  const back = await manualRollback({ platform: c.platform, workers: c.args.workers }, fast);
  assert.equal(back.code, EXIT.ok);
  assert.deepEqual(c.active, { "web-ui-bff": id(0), "web-ui-static": id(1) });
});

test("release preflight stops before any deploy", async () => {
  const c = await fakeCloud();
  assert.equal((await release({ ...c.args, commit: "main" }, fast)).code, EXIT.preflight);
  c.secrets = [];
  assert.match((await release(c.args, fast)).report.summary, /missing secrets S/);
  const args = { platform: c.platform, workers: c.args.workers };
  assert.equal((await manualRollback({ ...args, targets: { "web-ui-bff": "--help" } }, fast)).code, EXIT.preflight);
  assert.equal((await manualRollback(args, fast)).code, EXIT.preflight);
  assert.deepEqual(c.log, []);
});

test("failed checks roll back in reverse order", async () => {
  const c = await fakeCloud();
  c.broken.add("web-ui-static");
  assert.equal((await release(c.args, fast)).code, EXIT.rolledBack);
  assert.deepEqual(c.log.slice(2), ["rollback web-ui-static", "rollback web-ui-bff"]);
  const d = await fakeCloud();
  d.failDeploy = "web-ui-static";
  assert.equal((await release(d.args, fast)).code, EXIT.rolledBack);
  assert.equal(d.active["web-ui-bff"], id(0));
  const e = await fakeCloud();
  e.broken.add("web-ui-bff"); e.failRollback = true;
  assert.equal((await release(e.args, fast)).code, EXIT.rollbackFailed);
});

test("rollback drill restores both workers", async () => {
  const c = await fakeCloud();
  const { code, report } = await release({ ...c.args, drill: true }, fast);
  assert.equal(code, EXIT.ok);
  assert.equal(report.status, "drill_passed");
  assert.deepEqual(c.active, { "web-ui-bff": id(0), "web-ui-static": id(1) });
});
