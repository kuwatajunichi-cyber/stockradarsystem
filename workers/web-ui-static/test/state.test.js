import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";
import { gzipSync } from "node:zlib";
import { FAKE_R2, createFakeBackend } from "../../web-ui-bff/dev/fakes.js";
import { ApiError, createApi, fetchAllDates, fetchSnapshot, needsUpgrade, parseBundle } from "../ui/lib/api.js";
import { INBOX_COPY, TRANSITIONS, classifyOtpError, createAuthMachine } from "../ui/lib/auth-machine.js";
import { BUSY_INTERVAL_MS, IDLE_INTERVAL_MS, createFreshness, findUpdates, pollInterval } from "../ui/lib/freshness.js";
import { createLoader } from "../ui/lib/loader.js";

const apiFor = (be, getToken = () => be.token()) =>
  createApi({ origin: "https://bff.test", getToken, fetchImpl: (u, i) => be.handler.fetch(new Request(u, i), be.env) });

test("api classifies errors and refreshes the token once", async () => {
  const be = await createFakeBackend();
  const forced = [];
  const api = apiFor(be, async (force) => { forced.push(force); return force ? be.token() : be.token({ exp: 1 }); });
  assert.equal((await api.session()).ok, true);
  assert.deepEqual(forced, [false, true]);
  await assert.rejects(apiFor(be, () => null).session(), { kind: "login" });
  be.env.MIN_CLIENT_PROTOCOL = "3";
  assert.equal(needsUpgrade(await api.session()), true);
  await assert.rejects(fetchAllDates(api), { kind: "upgrade" });
  await assert.rejects(api.mint("2026-12-29", "topix"), { kind: "upgrade" });
  be.env.MIN_CLIENT_PROTOCOL = "2";
  await assert.rejects(api.ackNotice(0), { kind: "rejected" });
  be.faults.entitlements = { status: 500 };
  await assert.rejects(api.session(), (e) => e.kind === "temporary" && !!e.requestId);
  delete be.faults.entitlements;
  be.entitlements = [];
  await assert.rejects(api.session(), { kind: "unavailable" });
  const hang = createApi({ origin: "https://x", getToken: () => "t", timeoutMs: 10,
    fetchImpl: (_, { signal }) => new Promise((_r, rej) => signal.addEventListener("abort", () => rej(signal.reason))) });
  await assert.rejects(hang.session(), { kind: "temporary", reason: "network" });
});

test("all date pages are read", async () => {
  const pages = { undefined: { dates: ["2026-12-29"], commits: [1], default: "2026-12-29", next_before: "2026-12-29" },
    "2026-12-29": { dates: ["2025-01-06"], commits: [2], next_before: null } };
  const r = await fetchAllDates({ dates: async (q = {}) => pages[q.before] });
  assert.deepEqual(r, { dates: ["2026-12-29", "2025-01-06"], commits: [1, 2], default: "2026-12-29", truncated: false });
  await assert.rejects(fetchAllDates({ dates: async () => pages.undefined }), { reason: "bad_cursor" });
});

test("bundles are verified before decoding", async () => {
  const be = await createFakeBackend();
  const row = be.publish("2026-12-29", "topix");
  const api = apiFor(be);
  const target = { asOf: "2026-12-29", bench: "topix" };
  const snap = await fetchSnapshot(api, target, { fetchImpl: async (u) => { assert.ok(u.startsWith(FAKE_R2)); return be.r2(u); } });
  assert.equal(snap.bundle.as_of, "2026-12-29");
  assert.equal(snap.version, (await api.dates()).commits[0].version);
  const bad = Buffer.from(be.object(row).bytes);
  bad[bad.length - 1] ^= 1;
  await assert.rejects(fetchSnapshot(api, target, { fetchImpl: async () => new Response(bad) }), { reason: "checksum_mismatch" });
  await assert.rejects(fetchSnapshot(api, target, { fetchImpl: async () => new Response("", { status: 403 }) }), { reason: "download_failed" });
  const parse = (o) => { const b = gzipSync(JSON.stringify(o)); return parseBundle(b, createHash("sha256").update(b).digest("hex")); };
  await assert.rejects(parse({ encoding: "future" }), { kind: "upgrade" });
  await assert.rejects(parse({ rows: 1 }), { reason: "bundle_invalid" });
  await assert.rejects(parseBundle(Buffer.from("x"), undefined), { reason: "checksum_mismatch" });
});

test("loader keeps the committed snapshot and drops stale responses", async () => {
  const calls = [];
  const events = [];
  const loader = createLoader({ fetchFn: (t, { signal }) => new Promise((res, rej) => calls.push({ t, signal, res, rej })),
    onChange: (_s, e) => events.push(e) });
  const ok = (c, over = {}) => c.res({ bundle: { as_of: c.t.asOf, benchmark: c.t.bench, ...over }, version: "v" });
  const t = (asOf) => ({ asOf, bench: "topix" });
  let p = loader.load(t("a")); ok(calls[0]); assert.equal(await p, "committed");
  const p1 = loader.load(t("b")), p2 = loader.load(t("c"));
  assert.equal(calls[1].signal.aborted, true);
  ok(calls[2]); assert.equal(await p2, "committed");
  ok(calls[1]); assert.equal(await p1, "superseded");
  assert.equal(loader.state.snapshot.asOf, "c");
  p = loader.load(t("d")); ok(calls[3], { as_of: "z" }); assert.equal(await p, "failed");
  assert.equal(loader.state.error.reason, "snapshot_mismatch");
  assert.equal(loader.state.snapshot.asOf, "c");
  p = loader.retry(); ok(calls[4]); assert.equal(await p, "committed");
  p = loader.load(t("e")); loader.cancel(); calls[5].rej(new Error("x")); assert.equal(await p, "superseded");
  assert.equal(loader.state.status, "ready");
  assert.deepEqual(events.slice(-2), ["start", "cancel"]);
});

test("freshness schedule and update detection", () => {
  const at = (s) => Date.parse(s + "+09:00");
  assert.equal(pollInterval(at("2026-12-30T16:00:00")), BUSY_INTERVAL_MS);
  assert.equal(pollInterval(at("2026-12-30T22:00:00")), IDLE_INTERVAL_MS);
  assert.equal(pollInterval(at("2026-12-30T15:59:00")), IDLE_INTERVAL_MS);
  assert.equal(pollInterval(at("2026-12-26T17:00:00")), IDLE_INTERVAL_MS);
  const snap = { asOf: "2026-12-25", bench: "topix", version: "1" };
  const c = (trade_date, version, benchmark = "topix") => ({ trade_date, version, benchmark });
  assert.deepEqual(findUpdates(snap, [c("2026-12-25", "1"), c("2026-12-28", "9"), c("2026-12-30", "9", "nikkei")], "2026-12-28"), []);
  assert.deepEqual(findUpdates(snap, [c("2026-12-25", "2"), c("2026-12-29", "3")], "2026-12-28").map((u) => u.kind), ["updated", "newer"]);
});

test("freshness throttles, dismisses and reports staleness", async () => {
  let now = Date.parse("2026-12-30T17:00:00+09:00");
  const start = now;
  const snap = { asOf: "2026-12-28", bench: "topix", version: "1" };
  let commits = [{ trade_date: "2026-12-28", benchmark: "topix", version: "1" }];
  let fail = false, seen = null, stale = null, n = 0;
  const f = createFreshness({ now: () => now, initialCommits: commits, getSnapshot: () => snap,
    fetchIndex: async () => { n++; if (fail) throw new Error("x"); return { commits }; },
    onUpdates: (u) => { seen = u; }, onStale: (s) => { stale = s; } });
  assert.equal(await f.onResume(), false);
  now += 60000;
  commits = [...commits, { trade_date: "2026-12-29", benchmark: "topix", version: "2" }];
  assert.equal(await f.tick(), false);
  assert.equal(await f.onResume(), true);
  assert.equal(seen[0].kind, "newer");
  f.dismiss(seen);
  now += BUSY_INTERVAL_MS;
  await f.tick();
  assert.deepEqual(seen, []);
  const lastOk = now;
  fail = true;
  now += BUSY_INTERVAL_MS; await f.tick(); assert.equal(stale, null);
  now += BUSY_INTERVAL_MS; await f.tick(); assert.equal(stale, lastOk);
  assert.ok(stale > start);
  f.stop();
  now += BUSY_INTERVAL_MS;
  assert.equal(await f.tick(), false);
  assert.equal(n, 4);
});

function machine(over = {}) {
  const m = { session: null, otp: [], timers: [], stopped: 0, check: async () => ({ min_client_protocol: 2 }), ...over };
  m.auth = createAuthMachine({
    render: () => {},
    loadConfig: async () => { if (m.configDown) throw new Error("x"); return { emailRedirectTo: "https://ui/" }; },
    createAuth: () => ({
      getSession: async () => m.session,
      signInWithOtp: async (a) => { m.otp.push(a); return { error: m.otpError || null }; },
      signOut: async () => { m.session = null; },
    }),
    checkSession: () => m.check(),
    startApp: async () => { if (m.startError) throw m.startError; },
    stopApp: () => { m.stopped++; },
  }, { setTimer: (fn) => m.timers.push(fn), clearTimer: () => {} });
  return m;
}

test("auth transitions are closed", () => {
  for (const next of Object.values(TRANSITIONS)) for (const s of next) assert.ok(TRANSITIONS[s], s);
});

test("otp never creates users and hides unknown addresses", async () => {
  const m = machine({ otpError: { code: "otp_disabled", status: 422 } });
  await m.auth.start();
  await m.auth.submit("a@example.com");
  assert.equal(m.otp[0].options.shouldCreateUser, false);
  assert.equal(m.auth.state.message, INBOX_COPY);
  m.otpError = { status: 429, message: "you can only request this after 42 seconds." };
  await m.auth.submit("a@example.com");
  assert.equal(m.auth.state.wait, 42);
  await m.auth.submit("a@example.com");
  assert.equal(m.otp.length, 2);
  m.timers.at(-1)();
  assert.equal(m.auth.state.name, "signed_out");
  assert.equal(classifyOtpError({ code: "validation_failed" }).outcome, "invalid");
  assert.equal(classifyOtpError({ status: 500 }).outcome, "temporary");
});

test("auth failures are recoverable", async () => {
  const m = machine({ configDown: true, session: {} });
  await m.auth.start();
  assert.equal(m.auth.state.name, "temporary");
  m.configDown = false;
  m.startError = new ApiError("temporary", { status: 429, retryAfter: 60, requestId: "r" });
  await m.auth.retry();
  assert.equal(m.auth.state.requestId, "r");
  m.startError = null;
  await m.auth.retry();
  assert.equal(m.auth.state.name, "temporary");
  m.timers.at(-1)();
  await m.auth.retry();
  assert.equal(m.auth.state.name, "ready");
  m.auth.fatal(new ApiError("unavailable"));
  assert.equal(m.auth.state.name, "unavailable");
  await m.auth.logout();
  assert.equal(m.auth.state.name, "signed_out");
  m.check = async () => ({ min_client_protocol: 3 });
  await m.auth.signedIn();
  assert.equal(m.auth.state.name, "upgrade");
  m.auth.signedOut();
  m.check = async () => { throw new ApiError("login"); };
  await m.auth.signedIn();
  assert.equal(m.auth.state.name, "signed_out");
});

test("logout during startup wins", async () => {
  let release;
  const m = machine({ session: {}, check: () => new Promise((r) => { release = r; }) });
  const p = m.auth.start();
  while (!release) await null;
  await m.auth.logout();
  release({});
  await p;
  assert.equal(m.auth.state.name, "signed_out");
});
