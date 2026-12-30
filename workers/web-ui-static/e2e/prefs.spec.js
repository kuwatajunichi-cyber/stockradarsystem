// F87: お気に入りが失われないこと。
import { FAKE_USER, account, count, expect, expectReady, favCodes, notice, resume, saved, signIn, star, test, toggleFav } from "./fixtures.js";

const OPS = "POST /v1/preferences/ops";

test("読込失敗の間は保存せず、再試行で元の内容が出る", async ({ page, h }) => {
  h.be.faults.prefs_read = { status: 500 };
  await page.goto(await h.loginUrl());
  await expect(page.locator("#login-shell")).toHaveAttribute("data-auth-state", "temporary");
  await expect(page.locator("#app-root")).toBeHidden();
  expect(count(h, OPS)).toBe(0);
  expect(count(h, "PATCH /v1/preferences")).toBe(0);
  delete h.be.faults.prefs_read;
  await page.locator("#auth-retry").click();
  await expectReady(page);
  await expect(star(page, "1001")).toHaveClass(/on/);
  await toggleFav(page, "1002");
  await saved(page, h, 1);
  expect(favCodes(h)).toEqual(["1001", "1002"]);
});

test("2 つのタブで同時に追加しても両方が残る", async ({ page, context, h }) => {
  await signIn(page, h);
  const other = await context.newPage();
  await other.goto(h.uiOrigin + "/");
  await expectReady(other);
  await toggleFav(page, "1002");
  await saved(page, h, 1);
  await toggleFav(other, "1003");
  await saved(other, h, 2);
  expect(favCodes(h)).toEqual(["1001", "1002", "1003"]);
  await expect(star(other, "1002")).toHaveClass(/on/);
  await resume(page);
  await expect(star(page, "1003")).toHaveClass(/on/);
});

test("応答が失われても同じ ID で再送し、二重に適用しない", async ({ page, h }) => {
  await signIn(page, h);
  // 再送の前に別の画面で外されても、再送で戻らない。
  let status = 0;
  h.dropResponses[OPS] = async () => {
    ({ status } = await h.be.call("POST", "/v1/preferences/ops", {
      protocol: 2, base_revision: 1, op_batch_id: crypto.randomUUID(),
      ops: [{ op: "fav.remove", list_id: "lst_default", code: "1002" }],
    }));
  };
  await toggleFav(page, "1002");
  await saved(page, h, 2);
  expect(status).toBe(200);
  await expect(star(page, "1002")).not.toHaveClass(/on/);
  const sent = h.requests.filter((x) => x.key === OPS);
  expect(sent.length).toBeGreaterThanOrEqual(2);
  expect(new Set(sent.map((x) => x.body.op_batch_id)).size).toBe(1);
  expect(favCodes(h)).toEqual(["1001"]);
});

test("保存失敗を表示し、復旧後に保存する", async ({ page, h }) => {
  await signIn(page, h);
  h.be.faults.prefs_write = { status: 500 };
  await toggleFav(page, "1002");
  await expect(notice(page, "prefs-error")).toBeVisible();
  delete h.be.faults.prefs_write;
  await notice(page, "prefs-error").getByText("今すぐ再試行").click();
  await saved(page, h, 1);
  await expect(notice(page, "prefs-error")).toHaveCount(0);
  expect(favCodes(h)).toEqual(["1001", "1002"]);
});

test("旧タブの全量上書きは拒否され、内容を知らせる", async ({ page, h }) => {
  const empty = await h.be.call("PATCH", "/v1/preferences", { bag: { favorites: { lists: [], codes: [] } } });
  expect(empty.status).toBe(400);
  await signIn(page, h);
  await toggleFav(page, "1002");
  await saved(page, h, 1);
  const old = await h.be.call("PATCH", "/v1/preferences", {
    bag: { favorites: { lists: [{ id: "lst_default", name: "お気入り", hue: 0, codes: ["1005"] }] } },
  });
  expect(old.status).toBe(428);
  expect(favCodes(h)).toEqual(["1001", "1002"]);
  await resume(page);
  const n = notice(page, "legacy");
  await expect(n).toContainText("古いタブの変更は反映されていません");
  await n.getByText("内容を確認").click();
  await expect(n.locator("li")).toContainText("1005");
  await n.getByText("確認済みにする").click();
  await expect(n).toHaveCount(0);
  await page.reload();
  await expectReady(page);
  await expect(n).toHaveCount(0);
});

test("別の画面で消えたリストへの追加は知らせる", async ({ page, h }) => {
  await signIn(page, h);
  await h.be.call("POST", "/v1/preferences/ops", {
    protocol: 2, base_revision: 0, op_batch_id: crypto.randomUUID(), ops: [{ op: "list.delete", list_id: "lst_b" }],
  });
  await toggleFav(page, "1002", "監視");
  await expect(notice(page, "prefs-dropped")).toContainText("削除されたリスト");
  await expect(star(page, "1002")).not.toHaveClass(/on/);
});

test("リストの作成・削除と表示設定が操作として保存される", async ({ page, h }) => {
  await signIn(page, h);
  await account(page, "fav-lists");
  await page.locator("#fav-list-new-name").fill("新規");
  await page.locator("#fav-list-add").click();
  await saved(page, h, 1);
  const lists = () => h.be.prefs.row(FAKE_USER).bag.favorites.lists;
  expect(lists().map((l) => l.name)).toContain("新規");
  await page.locator("#fav-lists-nav").getByText("監視").click();
  await page.locator("#fav-list-delete").click();
  await page.locator("#confirm-dialog-ok").click();
  await saved(page, h, 2);
  expect(lists().map((l) => l.name)).not.toContain("監視");
  await page.locator("#fav-lists-done").click();

  await page.locator("#filter-toggle").click();
  await page.locator("#filter-exclude-all-rs-neg").click();
  await saved(page, h, 3);
  expect(h.be.prefs.row(FAKE_USER).bag.display.excludeAllRsNeg).toBe(true);
  await page.locator("#filter-modal-done").click();

  await page.locator("#cols-toggle").click();
  await page.locator("#cols-panel wa-checkbox").last().click();
  await saved(page, h, 4);
  expect(h.be.prefs.row(FAKE_USER).bag.display.visibleKeys.length).toBeGreaterThan(0);
  await page.locator("#cols-modal-done").click();

  await page.locator("#tab-settings-toggle").click();
  await page.locator("#tab-settings-panel wa-checkbox").last().click();
  await saved(page, h, 5);
  expect(h.be.prefs.row(FAKE_USER).bag.display.tabSettings).toBeTruthy();
  await page.locator("#tab-settings-done").click();

  await page.locator("#grid thead [data-surface-header]").filter({ hasText: /\S/ }).last().click();
  await page.getByText("↑ 昇順でソート").click();
  await saved(page, h, 6);
  expect(h.be.prefs.row(FAKE_USER).bag.display.sortDir).toBe("asc");
  await expect(notice(page, "prefs-dropped")).toHaveCount(0);
});
