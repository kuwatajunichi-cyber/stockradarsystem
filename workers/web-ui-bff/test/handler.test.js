import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import fs from "node:fs";
import test from "node:test";
import { FAKE_SECRETS, FAKE_USER, createFakeBackend, fakeLimiter, newSigningKey } from "../dev/fakes.js";
import { JWKS_REFETCH_MIN_MS, JWKS_TTL_MS } from "../src/jwt.js";

const D = "2026-12-29";
const mintBody = (o = {}) => ({ as_of: D, benchmark: "topix", protocol: 2, ...o });
const opsBody = (ops, o = {}) => ({ op_batch_id: randomUUID(), base_revision: 0, protocol: 2, ops, ...o });
const add = (code, list_id = "lst_default") => ({ op: "fav.add", list_id, code });
const lastLog = (be) => JSON.parse(be.logs[be.logs.length - 1]);

async function setup(opts) {
  const be = await createFakeBackend(opts);
  be.row = be.publish(D, "topix");
  return be;
}

test("session, dates, mint succeed and carry request_id", async () => {
  const be = await setup();
  const s = await be.call("POST", "/v1/session");
  assert.equal(s.status, 200);
  assert.equal(s.body.uid, FAKE_USER);
  assert.equal(s.body.request_id, lastLog(be).request_id);
  const d = await be.call("GET", "/v1/dates");
  assert.deepEqual(d.body.dates, [D]);
  assert.equal(d.body.min_client_protocol, 2);
  assert.equal(d.body.next_before, null);
  const m = await be.call("POST", "/v1/mint", mintBody());
  assert.equal(m.status, 200);
  assert.equal(m.body.sha256, be.row.byte_sha256);
  assert.equal(m.body.version, d.body.commits[0].version);
  assert.ok(!m.body.version.includes(be.row.id));
  assert.ok(decodeURIComponent(m.body.signed_url).includes("/fake-bucket/stock-radar-system/derived-web-asof/"));
  assert.equal(be.grants.length, 1);
  assert.equal(be.grants[0].request_id, m.body.request_id);
  be.publish(D, "topix", { as_of: D, benchmark: "topix", rows: [{ code: "1301" }], series: {} });
  const d2 = await be.call("GET", "/v1/dates");
  assert.notEqual(d2.body.commits[0].version, m.body.version);
});

test("auth and entitlement failures", async () => {
  const be = await setup();
  assert.equal((await be.call("POST", "/v1/session", undefined, { token: null })).status, 401);
  assert.equal((await be.call("POST", "/v1/session", undefined, { token: "garbage" })).status, 401);
  assert.equal((await be.call("POST", "/v1/session", undefined, { token: await be.token({ exp: 1 }) })).status, 401);
  assert.equal((await be.call("POST", "/v1/session", undefined, { token: await be.token({}, { alg: "HS256" }) })).status, 401);
  const other = await newSigningKey("kid-1");
  assert.equal((await be.call("POST", "/v1/session", undefined, { token: await be.token({}, {}, other) })).status, 401);
  be.entitlements[0].status = "revoked";
  const r = await be.call("GET", "/v1/dates");
  assert.equal(r.status, 403);
  assert.equal(r.body.copy, "unavailable");
  assert.equal((await be.call("GET", "/nope")).status, 404);
});

test("each dependency failure is classified in one log line without secrets", async () => {
  const cases = [
    ["jwks", "POST", "/v1/session"],
    ["entitlements", "POST", "/v1/session"],
    ["active_metric_set", "GET", "/v1/dates"],
    ["dates", "GET", "/v1/dates"],
    ["resolve", "POST", "/v1/mint", mintBody()],
    ["r2", "POST", "/v1/mint", mintBody()],
    ["grants", "POST", "/v1/mint", mintBody()],
    ["prefs_read", "GET", "/v1/preferences"],
    ["prefs_write", "POST", "/v1/preferences/ops", opsBody([add("7203")])],
  ];
  for (const [dep, method, path, body] of cases) {
    for (const [fault, kind] of [[{ status: 502 }, "upstream_status"], [{ throws: true }, "upstream_unreachable"], [{ hang: true }, "upstream_timeout"]]) {
      const be = await setup({ timeoutMs: 30 });
      const token = await be.token({ email: "someone@example.com" });
      be.faults[dep] = fault;
      const r = await be.call(method, path, body, { token });
      assert.equal(r.status, 503, dep);
      assert.equal(r.body.copy, "temporary");
      assert.equal(be.logs.length, 1);
      const line = lastLog(be);
      assert.equal(line.dep, dep);
      assert.equal(line.error, kind);
      assert.equal(line.dep_status, fault.status || null);
      assert.equal(line.request_id, r.body.request_id);
      assert.equal(line.route, `${method} ${path}`);
      assert.equal(line.commit, "c0ffee");
      assert.equal(typeof line.duration_ms, "number");
      for (const secret of [token, "someone@example.com", FAKE_USER, "https://", ...Object.values(FAKE_SECRETS)]) {
        assert.ok(!be.logs[0].includes(secret), `log leaked for ${dep}`);
      }
    }
  }
});

test("successful logs contain no signed url or body", async () => {
  const be = await setup();
  await be.call("POST", "/v1/mint", mintBody());
  await be.call("POST", "/v1/preferences/ops", opsBody([add("7203")]));
  await be.call("GET", "/v1/secret-path?token=abc");
  const all = be.logs.join("\n");
  for (const s of ["X-Amz", "derived-web-asof", "7203", "secret-path", "token=abc", FAKE_USER]) assert.ok(!all.includes(s));
});

test("malformed upstream payloads are 503", async () => {
  const be = await setup();
  be.faults.entitlements = { body: "not json" };
  assert.equal((await be.call("POST", "/v1/session")).status, 503);
  assert.equal(lastLog(be).error, "upstream_invalid");
  be.faults = { prefs_read: { body: "{}" } };
  assert.equal((await be.call("PATCH", "/v1/preferences", { bag: { display: {} } })).status, 503);
  assert.equal(be.prefs.history.length, 0);
});

test("config is fail-closed", async () => {
  for (const [k, v, kind] of [
    ["WEB_R2_PREFIX", "", "config_r2_prefix"],
    ["WEB_R2_PREFIX", "other", "config_r2_prefix"],
    ["R2_READONLY_ACCESS_KEY_ID", "", "config_r2_credentials"],
    ["R2_ENDPOINT_URL", "https://evil.test/r2.cloudflarestorage.com", "config_r2_endpoint"],
    ["MINT_RATE_LIMITER", undefined, "config_rate_limiter"],
    ["SUPABASE_SECRET_KEY", "", "config_supabase_key"],
    ["MIN_CLIENT_PROTOCOL", "x", "config_min_client_protocol"],
  ]) {
    const be = await setup({ env: { [k]: v, R2_ACCESS_KEY_ID: "shared", R2_SECRET_ACCESS_KEY: "shared" } });
    assert.equal((await be.call("GET", "/version.json")).status, 503);
    assert.equal(lastLog(be).error, kind);
  }
  const be = await setup();
  const v = await be.call("GET", "/version.json", undefined, { token: null });
  assert.equal(v.body.commit, "c0ffee");
  assert.equal(v.body.version_id, "ver-test");
});

test("exact key match and mandatory hash", async () => {
  const mutate = async (fn) => {
    const be = await setup();
    fn(be, be.row, be.object(be.row));
    const r = await be.call("POST", "/v1/mint", mintBody());
    assert.equal(r.body.signed_url, undefined);
    return r.body.reason_code;
  };
  assert.equal(await mutate((_, r) => { r.object_key = "published/x.csv"; }), "prefix_rejected");
  assert.equal(await mutate((_, r) => { r.object_key = r.object_key.replace(D, "2026-12-28"); }), "prefix_rejected");
  assert.equal(await mutate((_, r) => { r.object_key = r.object_key.replace("topix", "nikkei"); }), "prefix_rejected");
  assert.equal(await mutate((_, r) => { r.object_key += ".bak"; }), "prefix_rejected");
  assert.equal(await mutate((_, r) => { r.generation_id = randomUUID(); }), "prefix_rejected");
  assert.equal(await mutate((_, r) => { r.byte_sha256 = null; }), "checksum_mismatch");
  assert.equal(await mutate((_, r) => { r.size_bytes = null; }), "checksum_mismatch");
  assert.equal(await mutate((_, __, o) => { o.meta = null; }), "checksum_mismatch");
  assert.equal(await mutate((_, __, o) => { o.meta = "0".repeat(64); }), "checksum_mismatch");
  assert.equal(await mutate((be) => be.objects.clear()), "object_missing");
  assert.equal(await mutate((be) => { be.env.R2_PUBLIC_BUCKET = "true"; }), "public_bucket_forbidden");
  const be = await setup();
  assert.equal((await be.call("POST", "/v1/mint", mintBody({ as_of: "2026-02-30" }))).status, 403);
  assert.equal((await be.call("POST", "/v1/mint", mintBody({ as_of: "2026-12-01" }))).status, 404);
  assert.deepEqual(be.r2Methods, []);
});

test("burst and daily limits return 429 without new rows", async () => {
  const be = await setup({ env: { MINT_RATE_LIMITER: fakeLimiter(2), MINT_DAILY_LIMIT: "3" } });
  assert.equal((await be.call("POST", "/v1/mint", mintBody())).status, 200);
  assert.equal((await be.call("POST", "/v1/mint", mintBody())).status, 200);
  const burst = await be.call("POST", "/v1/mint", mintBody());
  assert.equal(burst.status, 429);
  assert.equal(burst.body.reason_code, "rate_limited");
  be.env.MINT_RATE_LIMITER = fakeLimiter();
  assert.equal((await be.call("POST", "/v1/mint", mintBody())).status, 200);
  const quota = await be.call("POST", "/v1/mint", mintBody());
  assert.equal(quota.status, 429);
  assert.equal(quota.body.reason_code, "quota_exceeded");
  assert.equal(be.grants.length, 3);
  be.env.API_RATE_LIMITER = fakeLimiter(0);
  assert.equal((await be.call("GET", "/v1/dates")).status, 429);
});

test("jwks cache, rotation and outage", async () => {
  let t = Date.parse("2026-12-30T00:00:00Z");
  const be = await setup({ now: () => t });
  const fetches = () => be.calls.filter((c) => c === "jwks").length;
  const hit = async (token) => (await be.call("POST", "/v1/session", undefined, { token: token || await be.token() })).status;
  assert.equal(await hit(await be.token({}, { kid: undefined })), 401);
  assert.equal(fetches(), 0);
  assert.equal(await hit(), 200);
  assert.equal(await hit(), 200);
  assert.equal(fetches(), 1);
  const next = await newSigningKey("kid-2");
  be.jwks = [be.key.jwk, next.jwk];
  const rotated = await be.token({}, {}, next);
  for (let i = 0; i < 5; i++) assert.equal(await hit(rotated), 401);
  assert.equal(fetches(), 1);
  t += JWKS_REFETCH_MIN_MS;
  assert.equal(await hit(rotated), 200);
  assert.equal(fetches(), 2);
  const unknown = await be.token({}, {}, await newSigningKey("kid-x"));
  t += JWKS_REFETCH_MIN_MS;
  for (let i = 0; i < 5; i++) assert.equal(await hit(unknown), 401);
  assert.equal(fetches(), 3);
  be.faults.jwks = { status: 500 };
  assert.equal(await hit(), 200);
  t += JWKS_TTL_MS;
  assert.equal(await hit(), 503);
});

test("dates paginate over 1200 days", async () => {
  const be = await createFakeBackend();
  const all = [];
  for (let i = 0; i < 1200; i++) {
    const d = new Date(Date.UTC(2022, 0, 1) + i * 86400000).toISOString().slice(0, 10);
    all.push(d);
    be.publish(d, "topix", Buffer.from(d));
    be.publish(d, "nikkei", Buffer.from(d));
  }
  const seen = [];
  let before = null;
  let pages = 0;
  do {
    const r = await be.call("GET", "/v1/dates" + (before ? `?before=${before}` : ""));
    assert.ok(r.body.dates.length <= 250);
    assert.equal(r.body.commits.length, r.body.dates.length * 2);
    seen.push(...r.body.dates);
    before = r.body.next_before;
    pages++;
  } while (before);
  assert.equal(pages, 5);
  assert.deepEqual(seen, all.reverse());
  const inc = await be.call("GET", "/v1/dates?include=2022-01-01");
  assert.equal(inc.body.commits.filter((c) => c.trade_date === "2022-01-01").length, 2);
  assert.equal((await be.call("GET", "/v1/dates?before=x&y=1")).status, 400);
});

test("min_client_protocol rejects old clients", async () => {
  const be = await setup({ env: { MIN_CLIENT_PROTOCOL: "3" } });
  assert.equal((await be.call("GET", "/v1/dates")).body.min_client_protocol, 3);
  for (const [path, body] of [["/v1/mint", mintBody()], ["/v1/mint", mintBody({ protocol: undefined })], ["/v1/preferences/ops", opsBody([add("7203")])]]) {
    const r = await be.call("POST", path, body);
    assert.equal(r.status, 428);
    assert.equal(r.body.reason_code, "client_upgrade_required");
  }
});

test("prefs ops merge across tabs, replay and retry conflicts", async () => {
  const be = await setup();
  const first = await be.call("GET", "/v1/preferences");
  assert.equal(first.body.revision, 0);
  const a = opsBody([add("7203")]);
  assert.equal((await be.call("POST", "/v1/preferences/ops", a)).body.revision, 1);
  const b = await be.call("POST", "/v1/preferences/ops", opsBody([add("6758")]));
  assert.deepEqual(b.body.bag.favorites.codes, ["6758", "7203"]);
  const again = await be.call("POST", "/v1/preferences/ops", a);
  assert.equal(again.body.replayed, true);
  assert.equal(again.body.revision, 1);

  let races = 2;
  be.beforeRpc = (name) => {
    if (name === "commit_user_preferences" && races-- > 0) be.prefs.rows.get(FAKE_USER).revision++;
  };
  assert.equal((await be.call("POST", "/v1/preferences/ops", opsBody([add("1301")]))).status, 200);
  races = 10;
  const lost = await be.call("POST", "/v1/preferences/ops", opsBody([add("1332")]));
  assert.equal(lost.status, 409);
  assert.equal(races, 6);
  be.beforeRpc = null;

  const dropped = await be.call("POST", "/v1/preferences/ops", opsBody([add("1301", "gone")]));
  assert.deepEqual(dropped.body.dropped, [{ index: 0, op: "fav.add", reason: "list_missing" }]);
  assert.equal((await be.call("POST", "/v1/preferences/ops", opsBody([{ op: "nuke" }]))).status, 400);
  assert.equal((await be.call("POST", "/v1/preferences/ops", opsBody([add("1301")], { op_batch_id: "x" }))).status, 400);
  assert.equal((await be.call("POST", "/v1/preferences/ops", "{")).status, 400);
  assert.equal((await be.call("POST", "/v1/preferences/ops", "x".repeat(140000))).status, 413);
  be.prefs.rows.get(FAKE_USER).bag.blob = "x".repeat(65600);
  assert.equal((await be.call("POST", "/v1/preferences/ops", opsBody([add("1333")]))).status, 413);
});

test("legacy PATCH rules", async () => {
  const be = await setup();
  const bag = (codes) => ({ bag: { favorites: { lists: [{ id: "lst_default", name: "A", hue: 0, codes }] } } });
  assert.equal((await be.call("PATCH", "/v1/preferences", { bag: { favorites: { lists: [] } } })).status, 400);
  assert.equal((await be.call("PATCH", "/v1/preferences", { bag: { x: { signed_url: "u" } } })).status, 403);
  assert.equal((await be.call("PATCH", "/v1/preferences", bag(["7203"]))).status, 200);
  await be.call("POST", "/v1/preferences/ops", opsBody([add("6758")]));
  const r = await be.call("PATCH", "/v1/preferences", bag(["9984"]));
  assert.equal(r.status, 428);
  assert.equal(r.body.reason_code, "client_upgrade_required");
  const now = (await be.call("GET", "/v1/preferences")).body;
  assert.deepEqual(now.bag.favorites.codes, ["6758", "7203"]);
  assert.deepEqual(now.legacy_notice.bag.favorites.codes, ["9984"]);
  assert.equal((await be.call("POST", "/v1/preferences/ack", { id: now.legacy_notice.id })).body.acknowledged, 1);
  assert.equal((await be.call("GET", "/v1/preferences")).body.legacy_notice, null);
});

test("fake prefs db follows the shared RPC contract", async () => {
  const spec = JSON.parse(fs.readFileSync(new URL("../../../tests/fixtures/adr006/web/prefs_rpc_cases.json", import.meta.url), "utf8"));
  const be = await createFakeBackend();
  for (const s of spec.steps) {
    const r = be.prefs.commit({
      p_user_id: FAKE_USER, p_expected_revision: s.expected, p_op_batch_id: String(s.batch),
      p_new_bag: spec.bags[s.bag], p_writer: s.writer || "ops",
    });
    assert.equal(r.status, s.status);
    if (s.reason) assert.equal(r.reason, s.reason);
    if (s.revision !== undefined) assert.equal(r.revision, s.revision);
    if (s.replayed) assert.equal(r.replayed, true);
    if (s.codes) assert.deepEqual(r.bag.favorites.codes, s.codes);
  }
  const end = be.prefs.get({ p_user_id: FAKE_USER });
  assert.equal(end.revision, spec.final.revision);
  assert.deepEqual(end.bag.favorites.codes, spec.final.codes);
  assert.deepEqual(end.legacy_notice.bag.favorites.codes, spec.final.notice_codes);
  assert.equal(be.prefs.mine(FAKE_USER).length, spec.final.history);
});

test("R2 access is read-only", async () => {
  const r2 = await import("../src/r2.js");
  assert.ok(!Object.keys(r2).some((k) => /put|delete|write|upload/i.test(k)));
  const be = await setup();
  const m = await be.call("POST", "/v1/mint", mintBody({ operation: "PutObject", object_key: "other", ttl_seconds: 3600 }));
  assert.equal(m.status, 200);
  assert.deepEqual(be.r2Methods, ["HEAD"]);
  assert.equal(be.grants[0].operation, "GetObject");
  assert.equal(be.grants[0].object_key, be.row.object_key);
  assert.equal(new URL(m.body.signed_url).searchParams.get("X-Amz-Expires"), "300");
  assert.equal(be.r2(m.body.signed_url, "PUT").status, 403);
});
