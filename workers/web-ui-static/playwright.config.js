import fs from "node:fs";
import { chromium, defineConfig } from "@playwright/test";

// 手元で Playwright のブラウザが無いときは、導入済みの Edge / Chrome を使う。
function channel() {
  if (process.env.PW_CHANNEL) return process.env.PW_CHANNEL;
  if (process.env.CI || fs.existsSync(chromium.executablePath())) return undefined;
  return process.platform === "win32" ? "msedge" : "chrome";
}

export default defineConfig({
  testDir: "./e2e",
  testMatch: "*.spec.js",
  timeout: 45000,
  expect: { timeout: 10000 },
  workers: process.env.CI ? 2 : 4,
  retries: process.env.CI ? 1 : 0,
  forbidOnly: !!process.env.CI,
  reporter: process.env.CI ? [["list"], ["html", { open: "never" }]] : "list",
  use: {
    browserName: "chromium",
    channel: channel(),
    viewport: { width: 1440, height: 900 },
    locale: "ja-JP",
    timezoneId: "Asia/Tokyo",
    trace: "retain-on-failure",
  },
});
