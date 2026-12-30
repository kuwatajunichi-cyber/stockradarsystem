import { test as base, expect } from "@playwright/test";
import { FAKE_USER } from "../../web-ui-bff/dev/fakes.js";
import { startHarness } from "../dev/harness.js";

export { expect, FAKE_USER };

export const test = base.extend({
  harness: [async ({}, use) => {
    const h = await startHarness();
    await use(h);
    await h.close();
  }, { scope: "worker" }],

  h: async ({ harness }, use) => {
    await harness.reset();
    await use(harness);
  },

  // すべてのテストで外部通信を遮断し、CSP 違反と未捕捉例外が 0 件であることを確かめる。
  context: async ({ context, h }, use) => {
    const problems = [];
    await context.route(/^https?:\/\/(?!127\.0\.0\.1)/, (route) => {
      const host = new URL(route.request().url()).hostname;
      if (host === "kabutan.jp" || host === "www.kabutan.jp") {
        return route.fulfill({ contentType: "text/html", body: "<!doctype html><p>kabutan stub</p>" });
      }
      problems.push("external request: " + host);
      return route.abort();
    });
    await context.exposeBinding("__reportCsp", (_, v) => problems.push("csp: " + v));
    await context.addInitScript(() => {
      document.addEventListener("securitypolicyviolation", (e) => window.__reportCsp(`${e.effectiveDirective} ${e.blockedURI}`));
    });
    context.on("weberror", (e) => problems.push("pageerror: " + e.error().message));
    context.on("console", (m) => {
      if (/Content Security Policy/i.test(m.text())) problems.push("console: " + m.text());
    });
    await use(context);
    expect(problems).toEqual([]);
    expect(h.cspReports.filter((r) => r.event === "csp_violation")).toEqual([]);
  },
});

export async function signIn(page, h) {
  await page.goto(await h.loginUrl());
  await expectReady(page);
}

export async function expectReady(page, date = "2026-12-29") {
  await expect(page.locator("#app-root")).toBeVisible();
  await expect(page.locator("#asof-banner")).toContainText(`基準日 ${date}`);
  await expect(page.locator("#grid tbody tr").first()).toBeVisible();
}

export const star = (page, code) => page.locator(`#grid button.fav-star[data-fav-code="${code}"]`);
export const notice = (page, id) => page.locator(`[data-notice="${id}"]`);

export async function toggleFav(page, code, list = "お気入り") {
  await star(page, code).click();
  await page.locator(".fav-flyout > button", { hasText: list }).click();
  await page.keyboard.press("Escape");
  await expect(page.locator(".fav-flyout")).toHaveCount(0);
}

/** 変更がサーバーに届き、画面も保存済みになるまで待つ。 */
export async function saved(page, h, revision) {
  await expect.poll(() => h.be.prefs.row(FAKE_USER).revision).toBe(revision);
  await expect(page.locator("#app-root")).toHaveAttribute("data-prefs", "saved");
}

export const favCodes = (h, id = "lst_default") =>
  h.be.prefs.row(FAKE_USER).bag.favorites.lists.find((l) => l.id === id).codes;

export async function choose(page, id, value) {
  await page.locator(`#${id}`).click();
  await page.locator(`#${id} wa-option[value="${value}"]`).click();
}

export const selectValue = (page, id) => page.locator(`#${id}`).evaluate((el) => el.value);

export async function resume(page) {
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
}

/** ブラウザとハーネスの時計をそろえて固定する。 */
export async function fixClock(page, h, iso) {
  const t = Date.parse(iso);
  h.clockOffset = t - Date.now();
  await page.clock.install({ time: t });
}

export async function advance(page, h, ms) {
  h.clockOffset += ms;
  await page.clock.fastForward(ms);
}

export const count = (h, key) => h.requests.filter((r) => r.key === key).length;

export async function account(page, item) {
  await page.locator("#account-toggle").click();
  await page.locator(`#account-${item}`).click();
}
