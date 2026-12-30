// GitHub App 認証（RS256）。App の資格情報が 1 つもないときだけ予備 PAT を使う。
import { call, GitHubError } from "./github.js";

const APP_KEYS = ["GH_APP_ID", "GH_APP_INSTALLATION_ID", "GH_APP_PRIVATE_KEY"];
const val = (env, k) => (typeof env[k] === "string" ? env[k].trim() : "");

export class AuthConfigError extends Error {}

/** "github_app" か "pat_fallback"。 */
export function authMode(env) {
  const present = APP_KEYS.filter((k) => val(env, k));
  if (present.length === APP_KEYS.length) return "github_app";
  if (present.length > 0) {
    throw new AuthConfigError(`incomplete GitHub App credentials: missing ${APP_KEYS.filter((k) => !val(env, k)).join(",")}`);
  }
  if (val(env, "GH_DISPATCH_TOKEN")) return "pat_fallback";
  throw new AuthConfigError("no GitHub credentials configured");
}

const enc = new TextEncoder();

function b64url(bytes) {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function der(tag, body) {
  const n = body.length;
  const len = n < 128 ? [n] : n < 256 ? [0x81, n] : [0x82, n >> 8, n & 0xff];
  const out = new Uint8Array(1 + len.length + n);
  out.set([tag, ...len]);
  out.set(body, 1 + len.length);
  return out;
}

/** PKCS#1 の RSA 秘密鍵を PKCS#8 で包む。 */
export function wrapPkcs1(pkcs1) {
  const head = [0x02, 0x01, 0x00, 0x30, 0x0d, 0x06, 0x09, 0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x01, 0x05, 0x00];
  const octet = der(0x04, pkcs1);
  const body = new Uint8Array(head.length + octet.length);
  body.set(head);
  body.set(octet, head.length);
  return der(0x30, body);
}

export function pemToPkcs8(pem) {
  const m = /-----BEGIN (RSA )?PRIVATE KEY-----([\s\S]*?)-----END (RSA )?PRIVATE KEY-----/.exec(pem.replace(/\\n/g, "\n"));
  if (!m) throw new AuthConfigError("GH_APP_PRIVATE_KEY is not a PKCS#1 or PKCS#8 PEM");
  let bytes;
  try {
    bytes = Uint8Array.from(atob(m[2].replace(/\s+/g, "")), (c) => c.charCodeAt(0));
  } catch {
    throw new AuthConfigError("GH_APP_PRIVATE_KEY has invalid base64");
  }
  return m[1] ? wrapPkcs1(bytes) : bytes;
}

export async function appJwt(appId, pem, now) {
  let key;
  try {
    key = await crypto.subtle.importKey("pkcs8", pemToPkcs8(pem), { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
      false, ["sign"]);
  } catch (err) {
    if (err instanceof AuthConfigError) throw err;
    throw new AuthConfigError("GH_APP_PRIVATE_KEY could not be imported");
  }
  const iat = Math.floor(now / 1000);
  const part = (o) => b64url(enc.encode(JSON.stringify(o)));
  const data = `${part({ alg: "RS256", typ: "JWT" })}.${part({ iat: iat - 60, exp: iat + 540, iss: appId })}`;
  const sig = await crypto.subtle.sign("RSASSA-PKCS1-v1_5", key, enc.encode(data));
  return `${data}.${b64url(new Uint8Array(sig))}`;
}

export async function getToken(env, http, cfg, now) {
  if (authMode(env) === "pat_fallback") return val(env, "GH_DISPATCH_TOKEN");
  const inst = val(env, "GH_APP_INSTALLATION_ID");
  if (!/^\d+$/.test(inst)) throw new AuthConfigError("GH_APP_INSTALLATION_ID must be numeric");
  const jwt = await appJwt(val(env, "GH_APP_ID"), val(env, "GH_APP_PRIVATE_KEY"), now);
  const { body } = await call(http, "app token", jwt, "POST", `/app/installations/${inst}/access_tokens`, {
    repositories: [cfg.repo], permissions: { actions: "write" },
  });
  if (!body?.token) throw new GitHubError("app token", 200, "no token in response");
  return body.token;
}

/** github-authentication-token-expiration ヘッダーから残り日数。 */
export function tokenDaysLeft(header, now) {
  if (!header) return null;
  const t = Date.parse(header.replace(/^(\S+) (\S+) UTC$/, "$1T$2Z").replace(/^(\S+) (\S+) ([+-]\d{2})(\d{2})$/, "$1T$2$3:$4"));
  return Number.isNaN(t) ? null : (t - now) / 86_400_000;
}
