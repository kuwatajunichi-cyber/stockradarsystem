// F91, F92: 読み込みの状態機械と鮮度確認。
import { makeBundle } from "../dev/harness.js";
import { FAKE_USER, advance, choose, count, expect, expectReady, fixClock, notice, resume, saved, selectValue, signIn, test } from "./fixtures.js";

const isMint = (d) => (r) => r.key === "POST /v1/mint" && r.body.as_of === d;

test("応答が逆転しても最後の選択を表示する", async ({ page, h }) => {
  await signIn(page, h);
  const held = h.hold(isMint("2026-12-28"));
  await choose(page, "asof-mode", "2026-12-28");
  await held.reached;
  await expect(page.locator("#asof-banner")).toContainText("基準日 2026-12-29");
  // 読み込み中は覆いがかかるので、変更イベントを直接送る。
  await page.locator("#asof-mode").evaluate((el) => {
    el.value = "2026-12-25";
    el.dispatchEvent(new Event("change"));
  });
  await expectReady(page, "2026-12-25");
  await expect(notice(page, "load-error")).toHaveCount(0);
  held.release();
  await page.waitForTimeout(300);
  await expectReady(page, "2026-12-25");
  expect(await selectValue(page, "asof-mode")).toBe("2026-12-25");
});

test("切替に失敗したら選択と表示を保ち、再試行できる", async ({ page, h }) => {
  await signIn(page, h);
  h.be.faults.resolve = { status: 500 };
  await choose(page, "bench-mode", "nikkei");
  await expect(notice(page, "load-error")).toContainText("比較指数");
  await expect.poll(() => selectValue(page, "bench-mode")).toBe("topix");
  expect(h.be.prefs.row(FAKE_USER).revision).toBe(0);
  delete h.be.faults.resolve;
  await notice(page, "load-error").getByText("再試行").click();
  await saved(page, h, 1);
  expect(await selectValue(page, "bench-mode")).toBe("nikkei");
  expect(h.be.prefs.row(FAKE_USER).bag.display.bench).toBe("nikkei");
});

test("中身の日付が違うバンドルと改ざんされたバンドルを拒む", async ({ page, h }) => {
  h.be.publish("2026-12-28", "topix", makeBundle("2026-12-24", "topix"));
  const row = h.be.publish("2026-12-25", "topix", makeBundle("2026-12-25", "topix"));
  const obj = h.be.object(row);
  obj.bytes = Buffer.from(obj.bytes);
  obj.bytes[obj.bytes.length - 5] ^= 0xff;
  await signIn(page, h);
  for (const d of ["2026-12-28", "2026-12-25"]) {
    await choose(page, "asof-mode", d);
    await expect(notice(page, "load-error")).toContainText("基準日");
    await expectReady(page, "2026-12-29");
    await expect.poll(() => selectValue(page, "asof-mode")).toBe("2026-12-29");
    await notice(page, "load-error").getByText("閉じる").click();
  }
});

test("再生成された過去日を知らせ、操作するまで切り替えない", async ({ page, h }) => {
  await fixClock(page, h, "2026-12-30T10:00:00+09:00");
  await signIn(page, h);
  await choose(page, "asof-mode", "2026-12-28");
  await expectReady(page, "2026-12-28");
  const before = count(h, "GET /v1/dates");
  h.be.publish("2026-12-28", "topix", makeBundle("2026-12-28", "topix", (b) => { b.rows[0].name = "再生成後"; }));
  await resume(page);
  await page.waitForTimeout(200);
  expect(count(h, "GET /v1/dates")).toBe(before);
  await advance(page, h, 61000);
  await resume(page);
  await expect(page.locator("#bundle-notice-text")).toContainText("2026-12-28 のデータが更新されました");
  await expect(page.locator("#bundle-notice-switch")).toBeHidden();
  await expect(page.locator("#grid")).not.toContainText("再生成後");
  await page.locator("#bundle-notice-reload").click();
  await expect(page.locator("#grid")).toContainText("再生成後");
  await expect(page.locator("#bundle-notice")).toBeHidden();
});

test("配信時間帯は 5 分ごとに確認し、新しい日付を知らせる", async ({ page, h }) => {
  await fixClock(page, h, "2026-12-30T17:00:00+09:00");
  await signIn(page, h);
  for (const b of ["topix", "nikkei"]) h.be.publish("2026-12-30", b, makeBundle("2026-12-30", b));
  await advance(page, h, 5 * 60000 + 1000);
  await expect(page.locator("#bundle-notice-text")).toContainText("2026-12-30 のデータが配信されました");
  await expectReady(page, "2026-12-29");
  await page.locator("#bundle-notice-switch").click();
  await expectReady(page, "2026-12-30");
});

test("確認に続けて失敗したら最終確認時刻を出す", async ({ page, h }) => {
  await fixClock(page, h, "2026-12-30T17:00:00+09:00");
  await signIn(page, h);
  h.be.faults.dates = { status: 500 };
  for (let i = 0; i < 2; i++) {
    const n = count(h, "GET /v1/dates");
    await advance(page, h, 5 * 60000 + 1000);
    await expect.poll(() => count(h, "GET /v1/dates")).toBe(n + 1);
  }
  await expect(notice(page, "stale")).toContainText("最終確認");
  delete h.be.faults.dates;
  await advance(page, h, 5 * 60000 + 1000);
  await expect(notice(page, "stale")).toHaveCount(0);
});
