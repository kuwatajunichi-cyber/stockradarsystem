// F90, F94, X27: 認証の状態機械。
import { DEV_EMAIL } from "../dev/harness.js";
import { account, expect, expectReady, notice, resume, signIn, test } from "./fixtures.js";

const state = (page, s) => expect(page.locator("#login-shell")).toHaveAttribute("data-auth-state", s);

async function submit(page, email) {
  await page.locator("#email input").fill(email);
  await page.locator("#send").click();
}

test("新規登録を求めず、未登録でも同じ案内を出す", async ({ page, h }) => {
  await page.goto(h.uiOrigin + "/");
  await state(page, "signed_out");
  await submit(page, "stranger@example.com");
  await state(page, "sent");
  await expect(page.locator("#msg")).toHaveText("メールを確認してください");
  await submit(page, DEV_EMAIL);
  await expect.poll(() => h.otpRequests.length).toBe(2);
  await state(page, "sent");
  await expect(page.locator("#msg")).toHaveText("メールを確認してください");
  expect(h.otpRequests.map((r) => r.create_user)).toEqual([false, false]);
});

test("送信制限中は待たせる", async ({ page, h }) => {
  h.otpError = { status: 429, code: "over_email_send_rate_limit", msg: "For security purposes, you can only request this after 2 seconds." };
  await page.goto(h.uiOrigin + "/");
  await state(page, "signed_out");
  await submit(page, DEV_EMAIL);
  await state(page, "rate_limited");
  await expect(page.locator("#send")).toHaveAttribute("disabled", "");
  await state(page, "signed_out");
});

test("設定を取得できなければ再試行できる", async ({ page, h }) => {
  h.configDown = true;
  await page.goto(h.uiOrigin + "/");
  await state(page, "temporary");
  h.configDown = false;
  await page.locator("#auth-retry").click();
  await state(page, "signed_out");
});

for (const dep of ["jwks", "entitlements", "active_metric_set", "dates", "resolve", "r2", "grants"]) {
  test(`${dep} の障害から再試行で復帰する`, async ({ page, h }) => {
    h.be.faults[dep] = { status: 500 };
    await page.goto(await h.loginUrl());
    await state(page, "temporary");
    await expect(page.locator("#auth-ref")).toContainText("問い合わせ番号");
    delete h.be.faults[dep];
    await page.locator("#auth-retry").click();
    await expectReady(page);
  });
}

test("権限がなければログアウトだけを出す", async ({ page, h }) => {
  h.be.entitlements[0].status = "revoked";
  await page.goto(await h.loginUrl());
  await state(page, "unavailable");
  await expect(page.locator("#auth-retry")).toBeHidden();
  await page.locator("#auth-logout").click();
  await state(page, "signed_out");
});

test("ログアウト後に同じタブで入り直せる", async ({ page, h }) => {
  await signIn(page, h);
  await account(page, "logout");
  await state(page, "signed_out");
  await expect(page.locator("#grid tbody tr")).toHaveCount(0);
  await page.goto("about:blank");
  await signIn(page, h);
});

test("利用中に権限を失うと画面を閉じる", async ({ page, h }) => {
  await signIn(page, h);
  h.be.entitlements[0].status = "revoked";
  await resume(page);
  await state(page, "unavailable");
  await expect(page.locator("#app-root")).toBeHidden();
});

test("古い画面には再読み込みを求める", async ({ page, h }) => {
  h.be.env.MIN_CLIENT_PROTOCOL = "3";
  await page.goto(await h.loginUrl());
  await state(page, "upgrade");
  h.be.env.MIN_CLIENT_PROTOCOL = "2";
  await page.locator("#auth-reload").click();
  await expectReady(page);
  h.be.env.MIN_CLIENT_PROTOCOL = "3";
  await page.evaluate(() => {
    const real = Date.now;
    Date.now = () => real() + 120000;
  });
  await resume(page);
  await expect(notice(page, "upgrade")).toBeVisible();
});
