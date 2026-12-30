import { isUuid } from "../../shared/protocol.js";
import { fetchErrorKind, unauthenticated, upstreamError } from "./errors.js";

export const JWKS_TTL_MS = 10 * 60 * 1000;
export const JWKS_REFETCH_MIN_MS = 60 * 1000;
const MAX_TOKEN_LENGTH = 8192;

function b64urlToBytes(s) {
  if (!/^[A-Za-z0-9_-]+$/.test(s)) throw unauthenticated("jwt_malformed");
  const pad = "=".repeat((4 - (s.length % 4)) % 4);
  const bin = atob((s + pad).replace(/-/g, "+").replace(/_/g, "/"));
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function decodeJsonPart(part) {
  try {
    const v = JSON.parse(new TextDecoder().decode(b64urlToBytes(part)));
    if (v && typeof v === "object" && !Array.isArray(v)) return v;
  } catch {
    // 下で分類する。
  }
  throw unauthenticated("jwt_malformed");
}

/**
 * isolate 内の JWKS キャッシュ。
 * Workers では別リクエストの Promise を共有できないため、解決済みの鍵だけを持つ。
 */
export function createJwksCache({ fetchImpl, now, timeoutMs }) {
  let entry = null; // { url, keys: Map, fetchedAt }
  let lastAttempt = -Infinity;
  let lastFailed = false;

  async function load(url, apikey) {
    lastAttempt = now();
    try {
      let res;
      try {
        res = await fetchImpl(url, { headers: { apikey }, signal: AbortSignal.timeout(timeoutMs) });
      } catch (err) {
        throw upstreamError("jwks", fetchErrorKind(err));
      }
      if (!res.ok) throw upstreamError("jwks", "upstream_status", res.status);
      let body;
      try {
        body = await res.json();
      } catch {
        throw upstreamError("jwks", "upstream_invalid", res.status);
      }
      if (!body || !Array.isArray(body.keys)) throw upstreamError("jwks", "upstream_invalid", res.status);
      const keys = new Map();
      for (const jwk of body.keys) {
        if (!jwk || typeof jwk.kid !== "string" || jwk.kty !== "EC" || jwk.crv !== "P-256") continue;
        try {
          const key = await crypto.subtle.importKey(
            "jwk", { kty: jwk.kty, crv: jwk.crv, x: jwk.x, y: jwk.y },
            { name: "ECDSA", namedCurve: "P-256" }, false, ["verify"],
          );
          keys.set(jwk.kid, key);
        } catch {
          // 使えない鍵は採用しない。
        }
      }
      entry = { url, keys, fetchedAt: now() };
      lastFailed = false;
    } catch (err) {
      lastFailed = true;
      throw err;
    }
  }

  return {
    async get(url, apikey, kid) {
      const fresh = entry && entry.url === url && now() - entry.fetchedAt < JWKS_TTL_MS;
      if (!fresh) {
        await load(url, apikey);
        return entry.keys.get(kid) || null;
      }
      const hit = entry.keys.get(kid);
      if (hit) return hit;
      if (now() - lastAttempt < JWKS_REFETCH_MIN_MS) {
        if (lastFailed) throw upstreamError("jwks", "upstream_unavailable");
        return null;
      }
      await load(url, apikey);
      return entry.keys.get(kid) || null;
    },
  };
}

export async function verifyAccessToken(token, env, { jwks, now }) {
  const raw = String(token || "").trim();
  if (!raw) throw unauthenticated("jwt_missing");
  if (raw.length > MAX_TOKEN_LENGTH) throw unauthenticated("jwt_malformed");
  const parts = raw.split(".");
  if (parts.length !== 3) throw unauthenticated("jwt_malformed");
  const header = decodeJsonPart(parts[0]);
  const payload = decodeJsonPart(parts[1]);
  if (header.alg !== "ES256") throw unauthenticated("jwt_alg");
  if (typeof header.kid !== "string" || !header.kid) throw unauthenticated("jwt_kid_missing");
  const iss = String(env.SUPABASE_URL || "").replace(/\/$/, "") + "/auth/v1";
  if (payload.iss !== iss) throw unauthenticated("jwt_iss");
  const aud = payload.aud;
  if (!(aud === "authenticated" || aud === env.SUPABASE_URL || (Array.isArray(aud) && aud.includes("authenticated")))) {
    throw unauthenticated("jwt_aud");
  }
  const sec = Math.floor(now() / 1000);
  if (typeof payload.exp !== "number" || payload.exp < sec) throw unauthenticated("jwt_expired");
  if (typeof payload.nbf === "number" && payload.nbf > sec) throw unauthenticated("jwt_nbf");
  if (!isUuid(payload.sub)) throw unauthenticated("jwt_sub");
  const sig = b64urlToBytes(parts[2]);
  const key = await jwks.get(iss + "/.well-known/jwks.json", env.SUPABASE_PUBLISHABLE_KEY || "", header.kid);
  if (!key) throw unauthenticated("jwt_kid_unknown");
  const data = new TextEncoder().encode(`${parts[0]}.${parts[1]}`);
  let ok = false;
  try {
    ok = await crypto.subtle.verify({ name: "ECDSA", hash: "SHA-256" }, key, sig, data);
  } catch {
    ok = false;
  }
  if (!ok) throw unauthenticated("jwt_signature");
  return payload;
}
