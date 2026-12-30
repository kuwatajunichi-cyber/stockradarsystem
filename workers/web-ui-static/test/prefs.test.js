import assert from "node:assert/strict";
import test from "node:test";
import { InvalidOpError, LIMITS, applyOps, cleanName, isValidOp, mergeLegacyPatch, normalizeBag } from "../../shared/prefs-ops.js";
import { FAKE_USER, createFakeBackend } from "../../web-ui-bff/dev/fakes.js";
import { createApi } from "../ui/lib/api.js";
import { createPrefsStore } from "../ui/lib/prefs-store.js";

const add = (code, list_id = "lst_default") => ({ op: "fav.add", list_id, code });
const codes = (bag, i = 0) => bag.favorites.lists[i].codes;

test("normalizeBag repairs legacy content and keeps unknown keys", () => {
  const b = normalizeBag({ other: 1, favorites: { codes: [7203, "7203", "130A", "<x>", ""] } });
  assert.deepEqual(codes(b), ["7203", "130A"]);
  assert.equal(b.other, 1);
  const c = normalizeBag({ favorites: { lists: [{ id: "a", name: " ", codes: [] }, { id: "a", name: "n".repeat(30), hue: 99 }] } });
  assert.notEqual(c.favorites.lists[1].id, "a");
  assert.equal(c.favorites.lists[1].name.length, LIMITS.name);
  assert.equal(cleanName("a\u0000b\ud800"), "ab");
});

test("applyOps is pure and reports drops", () => {
  const base = normalizeBag({});
  const { bag, dropped } = applyOps(base, [
    add("7203"), add("7203"),
    { op: "list.create", list_id: "b", name: "B", hue: 1, codes: ["1301"] },
    { op: "list.rename", list_id: "b", name: "C" },
    { op: "list.reorder", ids: ["b"] },
    { op: "set", key: "favFilter", value: { filter_ids: ["b", "zz"], include_blank: false, favOnly: true } },
    add("7203", "zz"),
  ]);
  assert.deepEqual(codes(base), []);
  assert.deepEqual(bag.favorites.lists.map((l) => l.name), ["C", "お気入り"]);
  assert.deepEqual(bag.favorites.codes, ["1301", "7203"]);
  assert.deepEqual(bag.favorites.filter_ids, ["b"]);
  assert.deepEqual(dropped, [{ index: 6, op: "fav.add", reason: "list_missing" }]);
  const r = applyOps(bag, [{ op: "list.delete", list_id: "b" }, { op: "list.delete", list_id: "lst_default" }]);
  assert.deepEqual(r.dropped.map((d) => d.reason), ["last_list"]);
  assert.deepEqual(r.bag.favorites.filter_ids, []);
});

test("invalid ops are rejected", () => {
  for (const op of [null, { op: "toString" }, add("1"), { op: "set", key: "__proto__", value: 1 },
    { op: "set", key: "bench", value: "sp500" }, { op: "set", key: "colFilters", value: { a: { op: "gt", a: "1" } } },
    { op: "list.create", list_id: "x", name: "", hue: 0 }]) {
    assert.equal(isValidOp(op), false);
    assert.throws(() => applyOps({}, [op]), InvalidOpError);
  }
  assert.throws(() => applyOps({}, []), InvalidOpError);
  assert.equal(mergeLegacyPatch({ display: { bench: "nikkei" } }, { display: { favOnly: true } }).display.bench, "nikkei");
});

async function setup() {
  const be = await createFakeBackend();
  be.prefs.seed(FAKE_USER, normalizeBag({ favorites: { codes: ["1001"] } }));
  const net = { drop: 0, sent: [] };
  const api = createApi({
    origin: "https://bff.test",
    getToken: () => be.token(),
    fetchImpl: async (url, init) => {
      if (init.body) net.sent.push(JSON.parse(init.body));
      const res = await be.handler.fetch(new Request(url, init), be.env);
      if (init.body && net.drop > 0) { net.drop--; throw new TypeError("lost"); }
      return res;
    },
  });
  const make = () => {
    const s = { timers: [], changes: [], dropped: [], notices: [], fatal: [], status: null };
    s.store = createPrefsStore({
      api,
      onChange: (v) => s.changes.push(v), onStatus: (v) => { s.status = v; }, onDropped: (d) => s.dropped.push(...d),
      onNotice: (n) => s.notices.push(n), onFatal: (e) => s.fatal.push(e.kind),
      setTimer: (fn, ms) => { s.timers.push({ fn, ms }); return s.timers.length; }, clearTimer: () => {},
    });
    return s;
  };
  return { be, net, make, row: () => be.prefs.row(FAKE_USER) };
}

test("store refuses writes until loaded", async () => {
  const { be, make } = await setup();
  const s = make();
  assert.equal(s.store.dispatch(add("1002")), false);
  be.faults.prefs_read = { status: 500 };
  await assert.rejects(s.store.load());
  assert.equal(s.store.status, "error");
  assert.equal(s.store.dispatch(add("1002")), false);
  assert.equal(await s.store.flush(), false);
});

test("two stores merge", async () => {
  const { make, row } = await setup();
  const a = make(), b = make();
  await a.store.load(); await b.store.load();
  a.store.dispatch(add("1002")); b.store.dispatch(add("1003"));
  await Promise.all([a.store.flush(), b.store.flush()]);
  assert.deepEqual(codes(row().bag), ["1001", "1002", "1003"]);
  await a.store.refresh(); await b.store.refresh();
  assert.deepEqual(codes(a.store.view), codes(b.store.view));
});

test("retries reuse the batch id and keep later edits", async () => {
  const { net, make, row } = await setup();
  const s = make();
  await s.store.load();
  net.drop = 1;
  s.store.dispatch(add("1002"));
  assert.equal(await s.store.flush(), false);
  assert.equal(s.status.unsaved, true);
  assert.ok(s.status.error);
  s.store.dispatch(add("1003"));
  assert.deepEqual(codes(s.store.view), ["1001", "1002", "1003"]);
  s.timers.at(-1).fn();
  await s.store.flush();
  assert.equal(net.sent[0].op_batch_id, net.sent[1].op_batch_id);
  assert.notEqual(net.sent[1].op_batch_id, net.sent[2].op_batch_id);
  assert.equal(row().revision, 2);
  assert.deepEqual(s.status, { saving: false, unsaved: false, error: null });
});

test("sets coalesce, rejections roll back, fatal errors surface", async () => {
  const { be, net, make } = await setup();
  const s = make();
  await s.store.load();
  s.store.dispatch({ op: "set", key: "bench", value: "nikkei" }, { op: "set", key: "bench", value: "topix" });
  await s.store.flush();
  assert.equal(net.sent[0].ops.length, 1);
  be.faults.prefs_write = { body: JSON.stringify({ status: "too_large" }) };
  s.store.dispatch(add("1002"));
  await s.store.flush();
  assert.deepEqual(codes(s.store.view), ["1001"]);
  assert.equal(s.dropped[0].reason, "prefs_too_large");
  delete be.faults.prefs_write;
  be.env.MIN_CLIENT_PROTOCOL = "3";
  s.store.dispatch(add("1002"));
  await s.store.flush();
  assert.deepEqual(s.fatal, ["upgrade"]);
});

test("legacy notice is shown once and acknowledged", async () => {
  const { be, make } = await setup();
  const s = make();
  await s.store.load();
  s.store.dispatch(add("1002"));
  await s.store.flush();
  const r = await be.call("PATCH", "/v1/preferences", { bag: normalizeBag({}) });
  assert.equal(r.status, 428);
  await s.store.refresh(); await s.store.refresh();
  assert.equal(s.notices.length, 1);
  await s.store.ackNotice();
  assert.equal(s.notices[1], null);
});
