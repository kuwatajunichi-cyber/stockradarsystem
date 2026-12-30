// テストと開発用ハーネスのための Fake Supabase / Fake R2。本番には含まれない。
// RPC の意味は supabase/migrations/045, 046 と同じ（tests/fixtures/adr006/web/prefs_rpc_cases.json で照合）。
import { createHash, randomUUID } from "node:crypto";
import { gzipSync } from "node:zlib";
import { LIMITS, unionCodes } from "../../shared/prefs-ops.js";
import { createHandler } from "../src/handler.js";

export const FAKE_SUPABASE = "https://fake.supabase.test";
export const FAKE_ACCOUNT = "fakeaccount";
export const FAKE_R2 = `https://${FAKE_ACCOUNT}.r2.cloudflarestorage.com`;
export const FAKE_USER = "00000000-0000-4000-8000-000000000001";
export const FAKE_SET = "00000000-0000-4000-8000-0000000000aa";
export const FAKE_SECRETS = {
  SUPABASE_SECRET_KEY: "fake-supabase-secret-value",
  SUPABASE_PUBLISHABLE_KEY: "fake-publishable-value",
  R2_READONLY_ACCESS_KEY_ID: "fakereadonlyid",
  R2_READONLY_SECRET_ACCESS_KEY: "fake-readonly-secret-value",
  R2_BUCKET: "fake-bucket",
};

const clone = (v) => JSON.parse(JSON.stringify(v));
const reply = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const size = (v) => Buffer.byteLength(JSON.stringify(v));
export const sha256 = (buf) => createHash("sha256").update(buf).digest("hex");
const b64u = (v) => Buffer.from(typeof v === "string" || v instanceof Uint8Array ? v : JSON.stringify(v)).toString("base64url");

function violation(bag) {
  if (!bag || typeof bag !== "object") return "bag_not_object";
  if (!bag.favorites || typeof bag.favorites !== "object") return "favorites_missing";
  const lists = bag.favorites.lists;
  if (!Array.isArray(lists) || !lists.length) return "favorites_lists_empty";
  if (lists.length > LIMITS.lists) return "too_many_lists";
  const ids = new Set();
  let total = 0;
  for (const l of lists) {
    if (typeof l.id !== "string" || !/^[A-Za-z0-9_-]{1,64}$/.test(l.id)) return "list_id_invalid";
    if (ids.has(l.id)) return "list_id_duplicate";
    ids.add(l.id);
    if (typeof l.name !== "string" || !l.name.trim() || Array.from(l.name).length > LIMITS.name) return "list_name_invalid";
    if (!Array.isArray(l.codes)) return "list_codes_invalid";
    if (l.codes.length > LIMITS.codesPerList) return "too_many_codes";
    if (l.codes.some((c) => typeof c !== "string" || !/^[0-9A-Za-z]{4,16}$/.test(c))) return "code_invalid";
    if (new Set(l.codes).size !== l.codes.length) return "code_duplicate";
    total += l.codes.length;
  }
  return total > LIMITS.memberships ? "too_many_memberships" : null;
}

export class FakePrefsDb {
  constructor() {
    this.rows = new Map();
    this.history = [];
    this.seq = 0;
  }

  row(uid) {
    return this.rows.get(uid) || { schema_version: 1, revision: 0, bag: {}, ops: false };
  }

  seed(uid, bag) {
    this.rows.set(uid, { schema_version: 1, revision: 0, bag: clone(bag), ops: false });
  }

  mine(uid) {
    return this.history.filter((h) => h.user_id === uid);
  }

  record(h) {
    this.history.push({ id: ++this.seq, created_at_utc: new Date().toISOString(), dropped: [], ack: false, ...clone(h) });
    const mine = this.mine(h.user_id);
    if (mine.length > LIMITS.history) {
      const drop = new Set(mine.slice(0, mine.length - LIMITS.history).map((x) => x.id));
      this.history = this.history.filter((x) => !drop.has(x.id));
    }
  }

  replay(uid, batch) {
    const h = this.mine(uid).find((x) => x.op_batch_id === batch);
    if (!h) return null;
    const ok = h.outcome === "applied";
    return clone({
      status: ok ? "applied" : "client_upgrade_required", replayed: true, schema_version: 1,
      revision: h.revision, bag: ok ? h.result_bag : h.prev_bag, dropped: h.dropped,
    });
  }

  get({ p_user_id: uid, p_op_batch_id: batch }) {
    const r = this.row(uid);
    const n = this.mine(uid).filter((h) => h.outcome === "legacy_rejected" && !h.ack).pop();
    return clone({
      exists: this.rows.has(uid), schema_version: 1, revision: r.revision, bag: r.bag, ops_protocol: r.ops,
      legacy_notice: n ? { id: n.id, created_at_utc: n.created_at_utc, bag: n.result_bag } : null,
      replay: batch ? this.replay(uid, batch) : null,
    });
  }

  commit({ p_user_id: uid, p_expected_revision: expected, p_op_batch_id: batch, p_new_bag: input, p_writer: writer = "ops", p_dropped: dropped = [] }) {
    const again = this.replay(uid, batch);
    if (again) return again;
    if (size(input) > LIMITS.bagBytes) return { status: "too_large" };
    const reason = violation(input);
    if (reason) return { status: "invalid", reason };
    const bag = clone(input);
    bag.favorites.codes = unionCodes(bag.favorites.lists);
    if (size(bag) > LIMITS.bagBytes) return { status: "too_large" };
    const r = this.row(uid);
    if (writer === "legacy" && r.ops) {
      const last = this.mine(uid).filter((h) => h.outcome === "legacy_rejected").pop();
      if (!last || JSON.stringify(last.result_bag) !== JSON.stringify(bag)) {
        this.record({ user_id: uid, op_batch_id: batch, writer, outcome: "legacy_rejected", revision: r.revision, prev_bag: r.bag, result_bag: bag });
      }
      return { status: "client_upgrade_required", revision: r.revision };
    }
    if (r.revision !== expected) {
      return clone({ status: "conflict", schema_version: 1, revision: r.revision, bag: r.bag, ops_protocol: r.ops });
    }
    const revision = r.revision + 1;
    this.rows.set(uid, { schema_version: 1, revision, bag, ops: r.ops || writer === "ops" });
    this.record({ user_id: uid, op_batch_id: batch, writer, outcome: "applied", revision, prev_bag: r.bag, result_bag: bag, dropped });
    return clone({ status: "applied", replayed: false, schema_version: 1, revision, bag, dropped });
  }

  ack({ p_user_id: uid, p_notice_id: id }) {
    const hits = this.mine(uid).filter((h) => h.outcome === "legacy_rejected" && !h.ack && h.id <= id);
    for (const h of hits) h.ack = true;
    return { acknowledged: hits.length };
  }
}

export function fakeLimiter(max = Infinity) {
  const counts = new Map();
  return {
    max,
    async limit({ key }) {
      const n = (counts.get(key) || 0) + 1;
      counts.set(key, n);
      return { success: n <= this.max };
    },
    reset() { counts.clear(); },
  };
}

export async function newSigningKey(kid = "kid-1") {
  const pair = await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
  const jwk = { ...(await crypto.subtle.exportKey("jwk", pair.publicKey)), kid, alg: "ES256", use: "sig" };
  return { kid, jwk, privateKey: pair.privateKey };
}

export async function signJwt(key, claims, header = {}) {
  const head = b64u({ alg: "ES256", typ: "JWT", kid: key.kid, ...header });
  const body = b64u(claims);
  const sig = await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, key.privateKey, new TextEncoder().encode(`${head}.${body}`));
  return `${head}.${body}.${b64u(new Uint8Array(sig))}`;
}

function matches(row, params) {
  for (const [k, v] of params) {
    if (["select", "order", "limit"].includes(k)) continue;
    const [op, ...rest] = v.split(".");
    const want = rest.join(".");
    const got = String(row[k]);
    if (op === "eq" && got !== want) return false;
    if (op === "lt" && !(got < want)) return false;
    if (op !== "eq" && op !== "lt") throw new Error("unsupported filter " + op);
  }
  return true;
}

export async function createFakeBackend({ staticOrigin = "https://ui.test", now = () => Date.now(), timeoutMs = 2000, rewriteSignedUrl = null, env: envOverride = {} } = {}) {
  const key = await newSigningKey();
  const be = {
    key,
    jwks: [key.jwk],
    entitlements: [{ user_id: FAKE_USER, role: "operator", status: "proven" }],
    activeSet: [{ pointer_key: "default", metric_set_version_id: FAKE_SET }],
    index: [],
    objects: new Map(),
    grants: [],
    prefs: new FakePrefsDb(),
    logs: [],
    calls: [],
    // 依存先名 -> { status } | { throws } | { hang } | { body }
    faults: {},
    beforeRpc: null,
    r2Methods: [],
  };

  async function fault(dep, init) {
    be.calls.push(dep);
    const f = be.faults[dep];
    if (!f) return null;
    if (f.throws) throw new TypeError("fetch failed " + FAKE_SECRETS.SUPABASE_SECRET_KEY);
    if (f.hang) {
      return new Promise((_, reject) => {
        const keep = setTimeout(() => reject(new Error("no timeout")), 10000);
        init.signal.addEventListener("abort", () => { clearTimeout(keep); reject(init.signal.reason); });
      });
    }
    if (f.body !== undefined) return new Response(f.body, { status: f.status || 200 });
    return reply({ message: "boom" }, f.status || 500);
  }

  const rpcs = {
    get_user_preferences: ["prefs_read", (a) => be.prefs.get(a)],
    commit_user_preferences: ["prefs_write", (a) => be.prefs.commit(a)],
    ack_user_preferences_notice: ["prefs_write", (a) => be.prefs.ack(a)],
    record_download_grant: ["grants", ({ p_grant: g, p_daily_limit: max }) => {
      if (be.grants.filter((x) => x.actor_ref === g.actor_ref).length >= max) return { status: "quota_exceeded" };
      be.grants.push(g);
      return { status: "recorded", grant: g };
    }],
  };

  be.r2 = (url, method = "GET") => {
    be.r2Methods.push(method);
    if (method !== "GET" && method !== "HEAD") return new Response("denied", { status: 403 });
    const path = decodeURIComponent(new URL(url).pathname);
    const obj = be.objects.get(path);
    if (!obj) return new Response(null, { status: 404 });
    const headers = { "content-length": String(obj.bytes.length), "content-type": "application/gzip" };
    if (obj.meta) headers["x-amz-meta-byte_sha256"] = obj.meta;
    return new Response(method === "HEAD" ? null : obj.bytes, { status: 200, headers });
  };

  be.fetch = async (input, init = {}) => {
    const url = new URL(String(input));
    const headers = new Headers(init.headers || {});
    if (url.origin === FAKE_R2) {
      const f = await fault("r2", init);
      if (f) return f;
      if (!(headers.get("authorization") || "").includes(`Credential=${FAKE_SECRETS.R2_READONLY_ACCESS_KEY_ID}/`)) {
        return new Response(null, { status: 403 });
      }
      return be.r2(url.href, init.method);
    }
    if (url.origin !== FAKE_SUPABASE) throw new TypeError("unexpected host");
    if (url.pathname === "/auth/v1/.well-known/jwks.json") {
      return (await fault("jwks", init)) || reply({ keys: be.jwks });
    }
    if (headers.get("apikey") !== FAKE_SECRETS.SUPABASE_SECRET_KEY) return reply({}, 401);
    const path = url.pathname.replace("/rest/v1/", "");
    if (path.startsWith("rpc/")) {
      const name = path.slice(4);
      const [dep, fn] = rpcs[name] || [];
      if (!fn) return reply({}, 404);
      const f = await fault(dep, init);
      if (f) return f;
      const args = JSON.parse(init.body);
      if (be.beforeRpc) be.beforeRpc(name, args);
      return reply(fn(args));
    }
    const tables = {
      entitlements: ["entitlements", be.entitlements],
      active_metric_set: ["active_metric_set", be.activeSet],
      derived_object_index: [url.searchParams.has("benchmark") ? "resolve" : "dates", be.index],
    };
    if (!tables[path] || (init.method && init.method !== "GET")) return reply({}, 403);
    const [dep, rows] = tables[path];
    const f = await fault(dep, init);
    if (f) return f;
    let out = rows.filter((r) => matches(r, url.searchParams));
    if (path === "derived_object_index") {
      out.sort((a, b) => b.trade_date.localeCompare(a.trade_date) || a.benchmark.localeCompare(b.benchmark));
    }
    // PostgREST の暗黙上限。
    out = out.slice(0, Math.min(1000, Number(url.searchParams.get("limit") || 1000)));
    return reply(out);
  };

  be.env = {
    SUPABASE_URL: FAKE_SUPABASE,
    STATIC_ORIGIN: staticOrigin,
    R2_PUBLIC_BUCKET: "false",
    R2_ACCOUNT_ID: FAKE_ACCOUNT,
    WEB_R2_PREFIX: "stock-radar-system",
    MIN_CLIENT_PROTOCOL: "2",
    MINT_DAILY_LIMIT: "500",
    API_RATE_LIMITER: fakeLimiter(),
    MINT_RATE_LIMITER: fakeLimiter(),
    CF_VERSION_METADATA: { id: "ver-test", tag: "c0ffee", timestamp: "2026-12-30T00:00:00Z" },
    ...FAKE_SECRETS,
    ...envOverride,
  };
  be.handler = createHandler({ fetchImpl: be.fetch, now, timeoutMs, rewriteSignedUrl, log: (l) => be.logs.push(l) });

  be.token = (claims = {}, header = {}, signer = be.key) => signJwt(signer, {
    iss: FAKE_SUPABASE + "/auth/v1", aud: "authenticated", sub: FAKE_USER, role: "authenticated",
    exp: Math.floor(now() / 1000) + 3600, ...claims,
  }, header);

  be.call = async (method, path, body, { token, headers = {} } = {}) => {
    const t = token === undefined ? await be.token() : token;
    const res = await be.handler.fetch(new Request("https://bff.test" + path, {
      method,
      headers: { ...(t ? { Authorization: "Bearer " + t } : {}), "Content-Type": "application/json", Origin: staticOrigin, ...headers },
      body: body === undefined ? undefined : typeof body === "string" ? body : JSON.stringify(body),
    }), be.env);
    return { status: res.status, body: await res.json(), headers: res.headers };
  };

  /** バンドルを確定する。同じ座標の既存行は superseded にする。 */
  be.publish = (asOf, bench, content = { as_of: asOf, benchmark: bench, rows: [], series: {} }, { committedAt } = {}) => {
    const bytes = Buffer.isBuffer(content) ? content : gzipSync(Buffer.from(JSON.stringify(content)));
    const hash = sha256(bytes);
    const gen = randomUUID();
    const objectKey = `derived-web-asof/metric-set=${FAKE_SET}/benchmark=${bench}/as-of=${asOf}/generation=${gen}/bundle-sha256=${hash}.json.gz`;
    for (const r of be.index) {
      if (r.trade_date === asOf && r.benchmark === bench && r.status === "committed") r.status = "superseded";
    }
    const row = {
      id: randomUUID(), object_kind: "web_asof_bundle", metric_set_version_id: FAKE_SET, trade_date: asOf,
      benchmark: bench, generation_id: gen, object_key: objectKey, byte_sha256: hash, size_bytes: bytes.length,
      status: "committed", committed_at_utc: committedAt || `${asOf}T07:30:00+00:00`,
    };
    be.index.push(row);
    be.objects.set(`/${FAKE_SECRETS.R2_BUCKET}/stock-radar-system/${objectKey}`, { bytes, meta: hash });
    return row;
  };
  be.object = (row) => be.objects.get(`/${FAKE_SECRETS.R2_BUCKET}/stock-radar-system/${row.object_key}`);
  return be;
}
