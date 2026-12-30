// F82, F88, F93: 注記、CSP、外部リンク。
import { loadFixture, makeBundle, startHarness } from "../dev/harness.js";
import { choose, expect, expectReady, notice, signIn, test } from "./fixtures.js";

const row = (page, code) => page.locator(`#grid tbody tr[data-code="${code}"]`);
const select = (page, code) => row(page, code).getByText(code, { exact: true }).click();
const cand = (page, n) => page.locator(`#kabutan-tabs-main [data-kab="cand:${n}"]`);

test("強制 CSP のもとで主な画面を操作できる", async ({ page, h }) => {
  const res = await page.goto(await h.loginUrl());
  const csp = res.headers()["content-security-policy"];
  expect(csp).toContain("script-src 'self'");
  expect(csp).toContain("frame-ancestors 'none'");
  await expectReady(page);
  await expect(page.locator("#chart-host wa-card").first()).toBeVisible();
  await select(page, "1001");
  await expect(page.locator("#kabutan-frame")).toHaveAttribute("src", /^https:\/\/kabutan\.jp\//);
  await cand(page, 1).click();
  await expect(page.locator("#kabutan-blocked")).toBeVisible();
  await expect(page.locator("#kabutan-blocked-open")).toHaveAttribute("href", /^https:\/\/www\.release\.tdnet\.info\//);
  await cand(page, 2).click();
  await expect(page.locator("#kabutan-frame")).toHaveAttribute("src", /news\/marketnews/);
  await select(page, "1002");
  await expect(page.locator(".kabutan-unknown-material")).toHaveText("材料不明・需給起因疑い");
  await page.locator("#grid thead [data-surface-header]").first().click();
  await page.keyboard.press("Escape");
  await expect(page.locator("[data-notice]")).toHaveCount(0);
});

test("不正なリンクはリンクにしない", async ({ page, h }) => {
  await signIn(page, h);
  await expect(page.locator("#app-root")).toHaveAttribute("data-rejected-links", "2");
  await select(page, "1005");
  await cand(page, 1).click();
  await expect(page.locator("#kabutan-blocked")).toBeVisible();
  const hrefs = await page.evaluate(() => [...document.querySelectorAll("[href],[src]")].map((e) => e.getAttribute("href") || e.getAttribute("src")));
  expect(hrefs.filter((u) => /javascript:|evil/i.test(u))).toEqual([]);
});

test("市場全体の急増と収集の欠けを知らせる", async ({ page, h }) => {
  h.be.publish("2026-12-29", "topix", makeBundle("2026-12-29", "topix", (b) => {
    b.market_context = { ratio: 0.2, surge: true, note: null };
    b.event_coverage.sources.kabutan = "blocked";
    b.rows[1].event_status = "unavailable";
  }));
  await signIn(page, h);
  await expect(notice(page, "market")).toContainText("20%");
  await expect(notice(page, "coverage")).toContainText("株探");
  await select(page, "1002");
  await expect(page.locator(".kabutan-unknown-material")).toHaveText("ニュース・開示情報を取得できませんでした");
  await choose(page, "asof-mode", "2026-12-28");
  await expectReady(page, "2026-12-28");
  await expect(page.locator("[data-notice]")).toHaveCount(0);
});

test("列指向の形式と旧形式の両方を読める", async ({ page, h }) => {
  h.be.publish("2026-12-29", "topix", loadFixture().encoded);
  h.be.publish("2026-12-28", "topix", makeBundle("2026-12-28", "topix", (b) => {
    delete b.event_coverage;
    delete b.market_context;
    delete b.input;
    for (const r of b.rows) delete r.event_status;
  }));
  await signIn(page, h);
  await select(page, "1001");
  await expect(cand(page, 2)).toBeVisible();
  await choose(page, "asof-mode", "2026-12-28");
  await expectReady(page, "2026-12-28");
  await select(page, "1002");
  await expect(page.locator(".kabutan-unknown-material")).toHaveText("材料不明・需給起因疑い");
});

test("CSP が外部スクリプトを拒み、報告専用にも切り替えられる", async ({ browser }) => {
  for (const mode of ["enforce", "report-only"]) {
    const h = await startHarness({ cspMode: mode });
    const ctx = await browser.newContext();
    try {
      const page = await ctx.newPage();
      const res = await page.goto(h.uiOrigin + "/");
      const name = mode === "enforce" ? "content-security-policy" : "content-security-policy-report-only";
      expect(res.headers()[name]).toContain("default-src 'none'");
      await page.evaluate(() => {
        const s = document.createElement("script");
        s.textContent = "window.__ran = true";
        document.head.append(s);
      });
      expect(await page.evaluate(() => window.__ran === true)).toBe(mode === "report-only");
      await expect.poll(() => h.cspReports.length).toBeGreaterThan(0);
    } finally {
      await ctx.close();
      await h.close();
    }
  }
});
