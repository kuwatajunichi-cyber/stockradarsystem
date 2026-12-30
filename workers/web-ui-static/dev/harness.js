// 開発・E2E 用ハーネス。本物の BFF / 静的 Worker ハンドラを Fake Supabase と Fake R2 で動かす。
// 起動: npm run build && npm run dev  → 表示された URL を開く。
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { FAKE_R2, FAKE_SECRETS, FAKE_USER, createFakeBackend, fakeLimiter } from "../../web-ui-bff/dev/fakes.js";
import { buildSecurityHeaders } from "../build/security.js";
import { createStaticHandler } from "../src/handler.js";

const here = path.dirname(fileURLToPath(import.meta.url));
const DIST = path.resolve(here, "../dist");
const FIXTURE = path.resolve(here, "../../../tests/fixtures/adr006/web/bundle.json");
export const DEV_EMAIL = "operator@example.com";

const MIME = { ".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".json": "application/json", ".woff2": "font/woff2", ".svg": "image/svg+xml" };

export function loadFixture() {
  return JSON.parse(fs.readFileSync(FIXTURE, "utf8"));
}

/** fixture から日付と比較指数を差し替えたバンドルを作る。 */
export function makeBundle(asOf, bench, edit) {
  const fx = loadFixture();
  const b = fx.plain;
  b.as_of = asOf;
  b.benchmark = bench;
  const shift = Date.parse(asOf) - Date.parse(b.axis_dates[b.axis_dates.length - 1]);
  b.axis_dates = b.axis_dates.map((d) => new Date(Date.parse(d) + shift).toISOString().slice(0, 10));
  if (edit) edit(b);
  return b;
}

async function toRequest(req, origin) {
  const chunks = [];
  for await (const c of req) chunks.push(c);
  const hasBody = !["GET", "HEAD"].includes(req.method);
  return new Request(origin + req.url, { method: req.method, headers: req.headers, body: hasBody ? Buffer.concat(chunks) : undefined });
}

async function send(res, response) {
  const headers = Object.fromEntries(response.headers);
  const body = Buffer.from(await response.arrayBuffer());
  res.writeHead(response.status, headers);
  res.end(body);
}

function listen(server, port) {
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(port, "127.0.0.1", () => resolve(`http://127.0.0.1:${server.address().port}`));
  });
}

const jsonRes = (body, status = 200, headers = {}) =>
  new Response(body === null ? null : JSON.stringify(body), { status, headers: { "content-type": "application/json", ...headers } });

export async function startHarness({ port = 0, backendPort = 0, cspMode = "enforce", dist = DIST, seed = true } = {}) {
  if (!fs.existsSync(path.join(dist, "index.html"))) throw new Error("dist/ not found. Run `npm run build` first.");
  const uiServer = http.createServer();
  const beServer = http.createServer();
  const uiOrigin = await listen(uiServer, port);
  const beOrigin = await listen(beServer, backendPort);

  const h = { uiOrigin, beOrigin, cspReports: [] };
  const headers = buildSecurityHeaders({ cspMode, supabaseUrl: beOrigin, bffOrigin: beOrigin, r2Origin: beOrigin, allowLocal: true });
  h.headers = headers;

  h.reset = async () => {
    h.clockOffset = 0;
    h.be = await createFakeBackend({
      now: () => Date.now() + h.clockOffset,
      staticOrigin: uiOrigin,
      rewriteSignedUrl: (u) => u.replace(FAKE_R2, beOrigin + "/r2"),
      env: { MINT_RATE_LIMITER: fakeLimiter(1000) },
    });
    h.otpRequests = [];
    h.otpError = null;
    h.requests = [];
    h.holds = [];
    h.dropResponses = {};
    h.configDown = false;
    h.cspReports.length = 0;
    if (seed) {
      for (const d of ["2026-12-25", "2026-12-28", "2026-12-29"]) {
        for (const b of ["topix", "nikkei"]) h.be.publish(d, b, makeBundle(d, b));
      }
      h.be.prefs.seed(FAKE_USER, {
        favorites: { lists: [{ id: "lst_default", name: "お気入り", hue: 0, codes: ["1001"] }, { id: "lst_b", name: "監視", hue: 1, codes: [] }] },
        display: { bench: "topix" },
      });
    }
  };
  await h.reset();

  /** 条件に合う次の応答を release() まで止める。 */
  h.hold = (match) => {
    let release;
    const gate = new Promise((r) => { release = r; });
    let arrived;
    const reached = new Promise((r) => { arrived = r; });
    h.holds.push({ match, gate, arrived });
    return { release, reached };
  };

  const user = () => ({ id: FAKE_USER, aud: "authenticated", role: "authenticated", email: DEV_EMAIL, app_metadata: {}, user_metadata: {}, created_at: "2026-01-01T00:00:00Z" });
  h.session = async () => {
    const exp = Math.floor((Date.now() + h.clockOffset) / 1000) + 3600;
    return { access_token: await h.be.token({ exp, email: DEV_EMAIL }), refresh_token: "fake-refresh", token_type: "bearer", expires_in: 3600, expires_at: exp, user: user() };
  };
  h.storageKey = "sb-127-auth-token";

  const cors = { "access-control-allow-origin": uiOrigin, "access-control-allow-headers": "*", "access-control-allow-methods": "GET, POST, PUT, DELETE, OPTIONS", "access-control-expose-headers": "content-length, x-supabase-api-version" };

  async function auth(req, url) {
    if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: cors });
    const route = url.pathname.replace("/auth/v1", "");
    if (route === "/otp") {
      const body = await req.json();
      h.otpRequests.push(body);
      const err = h.otpError || (body.email !== DEV_EMAIL ? { status: 422, code: "otp_disabled", msg: "Signups not allowed for otp" } : null);
      if (err) return jsonRes({ code: err.code, error_code: err.code, msg: err.msg, message: err.msg }, err.status, { ...cors, "x-supabase-api-version": "2024-01-01" });
      return jsonRes({}, 200, cors);
    }
    if (route === "/token") return jsonRes(await h.session(), 200, cors);
    if (route === "/user") return jsonRes(user(), 200, cors);
    if (route === "/logout") return new Response(null, { status: 204, headers: cors });
    return jsonRes({}, 404, cors);
  }

  async function backend(req, res) {
    const request = await toRequest(req, beOrigin);
    const url = new URL(request.url);
    if (url.pathname.startsWith("/auth/v1/")) return send(res, await auth(request, url));
    if (url.pathname.startsWith("/r2/")) {
      const r = h.be.r2(FAKE_R2 + url.pathname.slice(3), request.method);
      const out = new Response(r.body, { status: r.status, headers: r.headers });
      for (const [k, v] of Object.entries(cors)) out.headers.set(k, v);
      return send(res, out);
    }
    const key = `${request.method} ${url.pathname}`;
    let body = null;
    if (request.method !== "GET" && request.method !== "OPTIONS") {
      const text = await request.clone().text();
      try { body = text ? JSON.parse(text) : null; } catch { body = null; }
    }
    const entry = { key, url: url.pathname + url.search, body };
    if (request.method !== "OPTIONS") h.requests.push(entry);
    const response = await h.be.handler.fetch(request, h.be.env);
    entry.status = response.status;
    const i = h.holds.findIndex((x) => x.match(entry));
    if (i >= 0) {
      const [held] = h.holds.splice(i, 1);
      held.arrived();
      await held.gate;
    }
    if (h.dropResponses[key]) {
      // 処理は済んだが応答が届かなかった状況。
      const after = h.dropResponses[key];
      delete h.dropResponses[key];
      if (typeof after === "function") await after();
      res.destroy();
      return;
    }
    return send(res, response);
  }

  const assets = {
    async fetch(request) {
      const p = decodeURIComponent(new URL(request.url).pathname);
      if (p === "/security-headers.json") return jsonRes(headers);
      let file = path.join(dist, p);
      if (!file.startsWith(dist) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) file = path.join(dist, "index.html");
      return new Response(fs.readFileSync(file), { headers: { ...headers, "content-type": MIME[path.extname(file)] || "application/octet-stream" } });
    },
  };
  const staticHandler = createStaticHandler({ allowLocal: true, log: (l) => h.cspReports.push(JSON.parse(l)) });
  const staticEnv = () => ({
    ASSETS: assets, SUPABASE_URL: beOrigin, BFF_ORIGIN: beOrigin,
    SUPABASE_PUBLISHABLE_KEY: h.configDown ? "" : FAKE_SECRETS.SUPABASE_PUBLISHABLE_KEY,
    CF_VERSION_METADATA: { id: "dev", tag: "dev", timestamp: "2026-12-30T00:00:00Z" },
  });

  const guard = (fn) => (req, res) => fn(req, res).catch((err) => {
    console.error(err);
    if (!res.headersSent) res.writeHead(500);
    res.end();
  });
  beServer.on("request", guard(backend));
  uiServer.on("request", guard(async (req, res) => send(res, await staticHandler.fetch(await toRequest(req, uiOrigin), staticEnv()))));

  h.loginUrl = async () => {
    const s = await h.session();
    const q = new URLSearchParams({ access_token: s.access_token, refresh_token: s.refresh_token, expires_in: "3600", expires_at: String(s.expires_at), token_type: "bearer", type: "magiclink" });
    return `${uiOrigin}/#${q}`;
  };
  h.close = () => Promise.all([uiServer, beServer].map((s) => new Promise((r) => { s.closeAllConnections(); s.close(r); })));
  return h;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const h = await startHarness({ port: Number(process.env.PORT || 8788), backendPort: Number(process.env.BACKEND_PORT || 8789) });
  console.log(`UI: ${h.uiOrigin}/  (login: ${DEV_EMAIL})`);
  console.log(`signed-in: ${await h.loginUrl()}`);
}
