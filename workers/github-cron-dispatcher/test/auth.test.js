import assert from "node:assert/strict";
import { generateKeyPairSync, verify } from "node:crypto";
import { beforeEach, mock, test } from "node:test";
import { authMode, appJwt, tokenDaysLeft } from "../src/auth.js";
import { FakeGitHub, status, T } from "./fake.js";

const { privateKey, publicKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
const pkcs1 = privateKey.export({ type: "pkcs1", format: "pem" });
const pkcs8 = privateKey.export({ type: "pkcs8", format: "pem" });
const APP = { GH_APP_ID: "123", GH_APP_INSTALLATION_ID: "456", GH_APP_PRIVATE_KEY: pkcs1, GH_DISPATCH_TOKEN: "pat" };
const NOW = "2027-01-13T06:45";

beforeEach(() => {
  for (const k of ["log", "warn", "error"]) mock.method(console, k, () => {});
});

test("PKCS#1 と PKCS#8 で RS256 署名できる", async () => {
  for (const pem of [pkcs1, pkcs8, pkcs1.replace(/\n/g, "\\n")]) {
    const [h, p, s] = (await appJwt("123", pem, T(NOW))).split(".");
    assert.ok(verify("RSA-SHA256", Buffer.from(`${h}.${p}`), publicKey, Buffer.from(s, "base64url")));
    const claims = JSON.parse(Buffer.from(p, "base64url"));
    assert.equal(claims.iss, "123");
    assert.ok(claims.exp - claims.iat <= 600);
  }
});

test("認証方式の選択", () => {
  assert.equal(authMode(APP), "github_app");
  assert.equal(authMode({ GH_DISPATCH_TOKEN: "x" }), "pat_fallback");
  assert.throws(() => authMode({ GH_APP_ID: "1", GH_DISPATCH_TOKEN: "x" }), /incomplete/);
  assert.throws(() => authMode({}), /no GitHub credentials/);
});

test("App トークンは対象リポジトリと Actions 権限に限る", async () => {
  const gh = new FakeGitHub().settle(NOW);
  const r = await gh.tick(NOW, APP);
  assert.equal(r.auth, "github_app");
  assert.equal(gh.calls[0].path, "/app/installations/456/access_tokens");
  assert.deepEqual(gh.calls[0].body, { repositories: [gh.cfg.repo], permissions: { actions: "write" } });
  assert.ok(gh.calls.slice(1).every((c) => c.headers.Authorization === "Bearer inst-token"));
  assert.ok(console.log.mock.calls.some((c) => c.arguments[0].includes('"mode":"github_app"')));
});

test("App 認証の失敗時に PAT へ切り替えない", async () => {
  const gh = new FakeGitHub().settle(NOW).fault((m, p) => p.endsWith("access_tokens"), status(401));
  const r = await gh.tick(NOW, APP);
  assert.equal(r.errors.length, 1);
  assert.equal(gh.calls.length, 1);
});

test("不正な鍵の内容を漏らさない", async () => {
  const gh = new FakeGitHub().settle(NOW);
  const r = await gh.tick(NOW, { ...APP, GH_APP_PRIVATE_KEY: "supersecretvalue" });
  assert.ok(!r.errors[0].includes("supersecretvalue"));
});

test("予備 PAT の使用を記録する", async () => {
  const gh = new FakeGitHub().settle(NOW);
  await gh.tick(NOW);
  assert.ok(console.warn.mock.calls.some((c) => c.arguments[0].includes('"mode":"pat_fallback"')));
  assert.equal(tokenDaysLeft("2027-01-14 06:45:00 +0000", T(NOW)), 1);
  assert.equal(tokenDaysLeft(null, T(NOW)), null);
});
