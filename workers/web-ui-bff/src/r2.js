// BFF 専用の読み取り専用 R2 認証情報で HEAD と署名付き GET だけを行う。
import { configError, fetchErrorKind, upstreamError } from "./errors.js";
import { isR2Url } from "./mint.js";

export const REQUIRED_R2_PREFIX = "stock-radar-system";

function hmacHex(key, data) {
  return crypto.subtle.importKey("raw", key, { name: "HMAC", hash: "SHA-256" }, false, ["sign"])
    .then((cryptoKey) => crypto.subtle.sign("HMAC", cryptoKey, data))
    .then((buf) => new Uint8Array(buf));
}

async function hmac(key, text) {
  return hmacHex(typeof key === "string" ? new TextEncoder().encode(key) : key, new TextEncoder().encode(text));
}

function toHex(bytes) {
  return [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export async function sha256Hex(text) {
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return toHex(new Uint8Array(buf));
}

function amzDate(d) {
  return d.toISOString().replace(/[-:]/g, "").replace(/\.\d{3}Z$/, "Z");
}

export function s3Endpoint(env) {
  const fromEnv = String(env.R2_ENDPOINT_URL || "").trim();
  const account = String(env.R2_ACCOUNT_ID || "").trim();
  const endpoint = (fromEnv || `https://${account}.r2.cloudflarestorage.com`).replace(/\/$/, "");
  if (!isR2Url(endpoint) || new URL(endpoint).origin !== endpoint) throw configError("config_r2_endpoint");
  return endpoint;
}

/** 設定を検査する。共用の R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY は読まない。 */
export function r2Config(env) {
  const access = String(env.R2_READONLY_ACCESS_KEY_ID || "").trim();
  const secret = String(env.R2_READONLY_SECRET_ACCESS_KEY || "").trim();
  const bucket = String(env.R2_BUCKET || "").trim();
  if (!access || !secret) throw configError("config_r2_credentials");
  if (!/^[a-z0-9][a-z0-9.-]{1,62}$/.test(bucket)) throw configError("config_r2_bucket");
  if (env.WEB_R2_PREFIX !== REQUIRED_R2_PREFIX) throw configError("config_r2_prefix");
  return { access, secret, bucket, prefix: REQUIRED_R2_PREFIX, endpoint: s3Endpoint(env) };
}

function keyPathFor(cfg, objectKey) {
  return `${cfg.bucket}/${cfg.prefix}/${objectKey}`.split("/").map(encodeURIComponent).join("/");
}

export function deliveryBucketIsPublic(env) {
  const flag = String(env.R2_PUBLIC_BUCKET || "").trim().toLowerCase();
  return !["0", "false", "no"].includes(flag);
}

async function signingKey(secret, dateStamp) {
  let k = await hmac(`AWS4${secret}`, dateStamp);
  k = await hmac(k, "auto");
  k = await hmac(k, "s3");
  return hmac(k, "aws4_request");
}

async function signS3(env, method, objectKey, { expires }) {
  const cfg = r2Config(env);
  const { access, secret } = cfg;
  const host = new URL(cfg.endpoint).host;
  const keyPath = keyPathFor(cfg, objectKey);
  const now = new Date();
  const dateStamp = amzDate(now).slice(0, 8);
  const amz = amzDate(now);
  const credential = `${access}/${dateStamp}/auto/s3/aws4_request`;
  const params = new URLSearchParams();
  params.set("X-Amz-Algorithm", "AWS4-HMAC-SHA256");
  params.set("X-Amz-Credential", credential);
  params.set("X-Amz-Date", amz);
  params.set("X-Amz-Expires", String(expires));
  params.set("X-Amz-SignedHeaders", "host");
  const canonicalQuery = [...params.entries()]
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`)
    .sort()
    .join("&");
  const canonical = [
    method,
    `/${keyPath}`,
    canonicalQuery,
    `host:${host}\n`,
    "host",
    "UNSIGNED-PAYLOAD",
  ].join("\n");
  const canonicalHash = await sha256Hex(canonical);
  const stringToSign = [
    "AWS4-HMAC-SHA256",
    amz,
    `${dateStamp}/auto/s3/aws4_request`,
    canonicalHash,
  ].join("\n");
  const kSign = await signingKey(secret, dateStamp);
  const sigBuf = await hmacHex(kSign, new TextEncoder().encode(stringToSign));
  const signature = toHex(sigBuf);
  params.set("X-Amz-Signature", signature);
  const query = [...params.entries()]
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`)
    .sort()
    .join("&");
  return `${cfg.endpoint}/${keyPath}?${query}`;
}

export async function presignGetObject(env, objectKey, ttlSeconds) {
  return signS3(env, "GET", objectKey, { expires: ttlSeconds });
}

export async function headObject(env, objectKey, { fetchImpl = fetch, timeoutMs = 5000 } = {}) {
  const cfg = r2Config(env);
  const { access, secret } = cfg;
  const host = new URL(cfg.endpoint).host;
  const keyPath = keyPathFor(cfg, objectKey);
  const now = new Date();
  const amz = amzDate(now);
  const dateStamp = amz.slice(0, 8);
  const payloadHash = "UNSIGNED-PAYLOAD";
  const canonical = [
    "HEAD",
    `/${keyPath}`,
    "",
    `host:${host}\nx-amz-content-sha256:${payloadHash}\nx-amz-date:${amz}\n`,
    "host;x-amz-content-sha256;x-amz-date",
    payloadHash,
  ].join("\n");
  const canonicalHash = await sha256Hex(canonical);
  const stringToSign = [
    "AWS4-HMAC-SHA256",
    amz,
    `${dateStamp}/auto/s3/aws4_request`,
    canonicalHash,
  ].join("\n");
  const kSign = await signingKey(secret, dateStamp);
  const sig = toHex(await hmacHex(kSign, new TextEncoder().encode(stringToSign)));
  const auth = `AWS4-HMAC-SHA256 Credential=${access}/${dateStamp}/auto/s3/aws4_request, SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature=${sig}`;
  const url = `${cfg.endpoint}/${keyPath}`;
  let res;
  try {
    res = await fetchImpl(url, {
      method: "HEAD",
      headers: {
        Authorization: auth,
        "x-amz-content-sha256": payloadHash,
        "x-amz-date": amz,
      },
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (err) {
    throw upstreamError("r2", fetchErrorKind(err));
  }
  if (res.status === 404) {
    const err = new Error("missing");
    err.name = "NotFound";
    throw err;
  }
  if (!res.ok) throw upstreamError("r2", "upstream_status", res.status);
  const size = Number(res.headers.get("content-length") || "0");
  const metaSha = (
    res.headers.get("x-amz-meta-byte_sha256") ||
    res.headers.get("x-amz-meta-byte-sha256") ||
    ""
  ).trim().toLowerCase();
  return { size_bytes: size, byte_sha256: metaSha || null };
}
