import assert from "node:assert/strict";
import { beforeEach, mock, test } from "node:test";
import worker from "../src/index.js";
import { dayMs, makeCalendar, makeSlot, openSlots, shouldInspect } from "../src/schedule.js";
import { config, ENV, FakeGitHub, status, T } from "./fake.js";

beforeEach(() => {
  for (const k of ["log", "warn", "error"]) mock.method(console, k, () => {});
});

const D = "daily:2027-01-13"; // 水曜
const isDispatch = (m, p) => m === "POST" && p.endsWith("/dispatches");
const failed = (gh) => gh.pings.some((p) => p.path.endsWith("/fail"));

function setup(now, ...except) {
  return new FakeGitHub().settle(now, ...except);
}

test("初回は slot_id, run_date, mode を付けて起動する", async () => {
  const gh = setup("2027-01-13T06:45", D);
  const r = await gh.tick("2027-01-13T06:45");
  assert.deepEqual(gh.dispatched, [{ workflow: "daily.yml", ref: "main", slot_id: D, run_date: "2027-01-13", mode: "normal" }]);
  assert.deepEqual(r.errors, []);
  assert.equal(gh.pings[0].path, "/testkey/stockradar-scheduler");
  assert.equal(gh.calls[0].headers["X-GitHub-Api-Version"], "2026-03-10");
  await gh.tick("2027-01-13T06:50");
  assert.equal(gh.dispatched.length, 1);
});

test("予定時刻前は起動しない", async () => {
  const gh = setup("2027-01-13T06:40");
  await gh.tick("2027-01-13T06:40");
  assert.deepEqual(gh.ids, []);
});

test("実行中・成功済みは何もしない", async () => {
  for (const c of [null, "success"]) {
    const gh = setup("2027-01-13T08:00", D);
    gh.add(D, "failure", "2027-01-13T06:45", "2027-01-13T06:50");
    gh.add(D, c, "2027-01-13T07:00");
    await gh.tick("2027-01-13T08:00");
    assert.deepEqual(gh.ids, []);
  }
});

test("手動・他ブランチ・replay・他イベントは数えない", async () => {
  const gh = setup("2027-01-13T06:50", D);
  gh.add(D, "success", "2027-01-13T06:46", undefined, { display_title: "daily manual" });
  gh.add(D, "success", "2027-01-13T06:46", undefined, { head_branch: "feature" });
  gh.add(D, "success", "2027-01-13T06:46", undefined, { display_title: `daily [${D}] (replay)` });
  gh.add(D, "success", "2027-01-13T06:46", undefined, { event: "push" });
  await gh.tick("2027-01-13T06:50");
  assert.deepEqual(gh.ids, [D]);
});

// X25
test("開始前の取消は 3 回まで再起動する", async () => {
  const gh = setup("2027-01-13T07:00", D);
  for (let i = 0; i < 3; i++) gh.add(D, "cancelled", `2027-01-13T06:5${i}`);
  await gh.tick("2027-01-13T07:00");
  assert.deepEqual(gh.ids, [D]);
  Object.assign(gh.runs.at(-1), { status: "completed", conclusion: "cancelled" });
  const r = await gh.tick("2027-01-13T07:05");
  assert.equal(gh.ids.length, 1);
  assert.equal(r.slots.find((s) => s.slot === D).reason, "cancel_limit");
});

test("取消後の失敗は 1 回目の失敗として再実行する", async () => {
  const gh = setup("2027-01-13T08:00", D);
  gh.add(D, "cancelled", "2027-01-13T06:45");
  gh.add(D, "failure", "2027-01-13T06:50", "2027-01-13T07:00");
  await gh.tick("2027-01-13T08:00");
  assert.deepEqual(gh.ids, [D]);
});

for (const [c, extra] of [["failure", {}], ["timed_out", {}],
  ["cancelled", { jobs: [{ conclusion: "cancelled", steps: [{ status: "completed", conclusion: "success" }] }] }]]) {
  test(`${c} は 30 分後に 1 回だけ再実行する`, async () => {
    const gh = setup("2027-01-13T07:30", D);
    gh.add(D, c, "2027-01-13T06:45", "2027-01-13T07:00", extra);
    await gh.tick("2027-01-13T07:25");
    assert.deepEqual(gh.ids, []);
    await gh.tick("2027-01-13T07:30");
    assert.deepEqual(gh.ids, [D]);
    Object.assign(gh.runs.at(-1), { status: "completed", conclusion: "failure" });
    await gh.tick("2027-01-13T09:00");
    assert.equal(gh.ids.length, 1);
  });
}

test("権利落ち日は 3 時間後と翌朝 8:00 JST に再実行する", async () => {
  const X = "daily:2027-03-30";
  const gh = setup("2027-03-30T09:55", X).settle("2027-03-31T06:00", X);
  gh.add(X, "failure", "2027-03-30T06:45", "2027-03-30T07:00");
  await gh.tick("2027-03-30T09:55");
  assert.deepEqual(gh.ids, []);
  await gh.tick("2027-03-30T10:00");
  assert.deepEqual(gh.ids, [X]);
  Object.assign(gh.runs.at(-1), { status: "completed", conclusion: "failure", updated_at: "2027-03-30T10:15:00Z" });
  await gh.tick("2027-03-30T22:45");
  assert.equal(gh.ids.length, 1);
  await gh.tick("2027-03-30T23:00");
  assert.equal(gh.ids.length, 2);
  assert.equal(gh.dispatched[1].mode, "normal");
  Object.assign(gh.runs.at(-1), { status: "completed", conclusion: "failure" });
  await gh.tick("2027-03-31T02:00");
  assert.equal(gh.ids.length, 2);
});

test("先行ジョブを待ち、上限を過ぎたら起動する", async () => {
  const P = "patch:2027-01-13";
  const gh = setup("2027-01-13T07:45", P, D);
  gh.add(P, null, "2027-01-13T03:00");
  const r = await gh.tick("2027-01-13T07:40");
  assert.equal(r.slots.find((s) => s.slot === D).dependency, P);
  assert.deepEqual(gh.ids, []);
  await gh.tick("2027-01-13T07:45");
  assert.deepEqual(gh.ids, [D]);
});

test("patch は monthly を最大 3 時間待つ", async () => {
  const gh = setup("2027-02-01T06:00", "monthly:2027-02-01", "patch:2027-02-01");
  gh.add("monthly:2027-02-01", null, "2027-02-01T02:00");
  await gh.tick("2027-02-01T05:55");
  assert.deepEqual(gh.ids, []);
  await gh.tick("2027-02-01T06:00");
  assert.deepEqual(gh.ids, ["patch:2027-02-01"]);
});

test("同じ tick で起動した先行ジョブを待つ", async () => {
  const gh = setup("2027-01-13T09:00", "patch:2027-01-13", D);
  await gh.tick("2027-01-13T09:00");
  assert.deepEqual(gh.ids, ["patch:2027-01-13"]);
});

test("古い枠から順に、24 時間後は recover で起動する", async () => {
  const gh = setup("2027-01-14T07:00", D, "daily:2027-01-14");
  await gh.tick("2027-01-14T07:00");
  assert.deepEqual(gh.dispatched.map((d) => [d.slot_id, d.mode]), [[D, "recover"]]);
});

test("期限切れの枠は起動しない", async () => {
  const gh = setup("2027-01-15T07:00");
  await gh.tick("2027-01-15T07:00");
  assert.deepEqual(gh.ids, []);
  const cfg = config();
  const cal = makeCalendar(cfg.calendar);
  const daily = cfg.jobs.find((j) => j.id === "daily");
  // 金曜の枠の期限は火曜。
  assert.equal(makeSlot(cfg, cal, daily, dayMs("2027-01-15")).deadline, T("2027-01-19T06:45"));
});

test("確認不要な tick ではトークンを発行しない", async () => {
  const gh = setup("2027-01-13T14:05");
  const env = { GH_APP_ID: "1", GH_APP_INSTALLATION_ID: "2", GH_APP_PRIVATE_KEY: "unused", HEALTHCHECKS_PING_KEY: "k" };
  const r = await gh.tick("2027-01-13T14:05", env);
  assert.equal(r.inspected, false);
  assert.equal(gh.calls.length + gh.pings.length, 0);
  const cfg = config();
  const cal = makeCalendar(cfg.calendar);
  assert.equal(shouldInspect(cfg, openSlots(cfg, cal, T("2027-01-13T14:00")), T("2027-01-13T14:00")), true);
});

// F53
test("401/403/404/422 は再試行せず通知する", async () => {
  for (const code of [401, 403, 404, 422]) {
    const gh = setup("2027-01-13T06:45", D).fault(isDispatch, status(code));
    const r = await gh.tick("2027-01-13T06:45");
    assert.equal(r.errors.length, 1);
    assert.equal(gh.calls.filter((c) => isDispatch(c.method, c.path)).length, 1);
    assert.ok(failed(gh));
  }
  const gh = setup("2027-01-13T06:45", D).fault(() => true, status(401));
  await gh.tick("2027-01-13T06:45");
  assert.equal(gh.calls.length, 1);
  assert.ok(failed(gh));
});

test("5xx・429・通信断は再試行し、応答消失でも実行は 1 回", async () => {
  for (const make of [status(500), status(429), () => "throw", () => "lost"]) {
    const gh = setup("2027-01-13T06:45", D).fault(isDispatch, make, 1).fault((m) => m === "GET", status(503), 1);
    const r = await gh.tick("2027-01-13T06:45");
    assert.deepEqual(r.errors, []);
    assert.deepEqual(gh.ids, [D]);
  }
});

test("204 も成功として扱う", async () => {
  const gh = setup("2027-01-13T06:45", D).fault(isDispatch, () => new Response(null, { status: 204 }));
  assert.deepEqual((await gh.tick("2027-01-13T06:45")).errors, []);
});

test("1 つの workflow の障害は他を止めない", async () => {
  const gh = setup("2027-01-13T18:00", "maintenance:2027-01-13").fault((m, p) => p.includes("/daily.yml/"), status(404));
  const r = await gh.tick("2027-01-13T18:00");
  assert.deepEqual(gh.ids, ["maintenance:2027-01-13"]);
  assert.ok(r.errors.length > 0 && failed(gh));
});

test("外部リクエスト数の上限を守る", async () => {
  const gh = setup("2027-01-13T18:00").fault(() => true, status(500));
  gh.cfg.dispatch.max_subrequests = 6;
  const r = await gh.tick("2027-01-13T18:00");
  assert.equal(gh.calls.length, 6);
  assert.ok(r.errors.length > 0 && failed(gh));
});

test("複数ページの実行一覧を読む", async () => {
  const gh = setup("2027-01-13T08:00");
  for (let i = 0; i < 60; i++) gh.add(D, "success", "2027-01-13T07:00", undefined, { display_title: "manual" });
  await gh.tick("2027-01-13T08:00");
  assert.deepEqual(gh.ids, []);
});

test("dry-run では起動しない", async () => {
  const gh = setup("2027-01-13T06:45", D);
  const r = await gh.tick("2027-01-13T06:45", { ...ENV, DISPATCH_DRY_RUN: "true" });
  assert.deepEqual(gh.ids, []);
  assert.ok(r.slots.some((s) => s.action === "would_dispatch"));
});

test("資格情報なし・カレンダー期限切れ・PAT 期限接近を通知する", async () => {
  let gh = setup("2027-01-13T06:45");
  assert.equal((await gh.tick("2027-01-13T06:45", { HEALTHCHECKS_PING_KEY: "k" })).errors.length, 1);
  assert.ok(failed(gh));

  gh = setup("2027-01-13T06:45");
  gh.headers = { "github-authentication-token-expiration": "2027-01-20 00:00:00 UTC" };
  assert.match((await gh.tick("2027-01-13T06:45")).warnings[0], /expires in 6 days/);
  assert.ok(failed(gh));

  gh = new FakeGitHub();
  gh.cfg.calendar.end = "2027-01-08";
  gh.settle("2027-01-13T06:45", D);
  await gh.tick("2027-01-13T06:45");
  assert.deepEqual(gh.ids, [D]);
  assert.ok(failed(gh));
});

test("監視が未設定でも起動する", async () => {
  const gh = setup("2027-01-13T06:45", D);
  await gh.tick("2027-01-13T06:45", { GH_DISPATCH_TOKEN: "t" });
  assert.deepEqual(gh.ids, [D]);
});

test("scheduled ハンドラは失敗を例外にする", async () => {
  await assert.rejects(worker.scheduled({ scheduledTime: T("2027-01-13T06:45") }, {}), /dispatch tick failed/);
});
