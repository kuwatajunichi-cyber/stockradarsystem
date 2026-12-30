import { isObject } from "../../shared/prefs-ops.js";
import {
  BENCHMARKS, CLIENT_PROTOCOL, COPY, DATES_PAGE_SIZE, LEGACY_PROTOCOL, REASON_UPGRADE, isIsoDate, isUuid,
} from "../../shared/protocol.js";
import { corsHeaders, handlePreflight } from "./cors.js";
import { BffError, badRequest, configError, unauthenticated, upstreamError } from "./errors.js";
import { createJwksCache, verifyAccessToken } from "./jwt.js";
import { TTL_DEFAULT_SECONDS, mintGet } from "./mint.js";
import { ackNotice, commitLegacy, commitOps, publicPrefs, readPrefs } from "./prefs.js";
import { deliveryBucketIsPublic, headObject, presignGetObject, r2Config, sha256Hex } from "./r2.js";
import { createSupabase } from "./supabase.js";

const MAX_BODY_BYTES = 128 * 1024;
const INDEX_COLUMNS = "id,trade_date,benchmark,committed_at_utc,byte_sha256";

function json(body, status, extra) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
      "x-content-type-options": "nosniff",
      ...(extra || {}),
    },
  });
}

function intVar(env, name, fallback, min, max) {
  const raw = env[name];
  if (raw === undefined || raw === "") return fallback;
  const n = Number(raw);
  if (!Number.isInteger(n) || n < min || n > max) throw configError("config_" + name.toLowerCase());
  return n;
}

function checkConfig(env) {
  if (!String(env.SUPABASE_URL || "").startsWith("https://")) throw configError("config_supabase_url");
  if (!String(env.SUPABASE_SECRET_KEY || "").trim()) throw configError("config_supabase_key");
  for (const name of ["API_RATE_LIMITER", "MINT_RATE_LIMITER"]) {
    if (!env[name] || typeof env[name].limit !== "function") throw configError("config_rate_limiter");
  }
  r2Config(env);
  return {
    minProtocol: intVar(env, "MIN_CLIENT_PROTOCOL", CLIENT_PROTOCOL, CLIENT_PROTOCOL, 1000),
    dailyLimit: intVar(env, "MINT_DAILY_LIMIT", 500, 1, 10000),
  };
}

async function readBody(request) {
  const declared = Number(request.headers.get("content-length") || 0);
  const tooLarge = () => new BffError(413, "body_too_large", { reason: "body_too_large" });
  if (declared > MAX_BODY_BYTES) throw tooLarge();
  const buf = await request.arrayBuffer();
  if (buf.byteLength > MAX_BODY_BYTES) throw tooLarge();
  if (buf.byteLength === 0) return {};
  let body;
  try {
    body = JSON.parse(new TextDecoder().decode(buf));
  } catch {
    throw badRequest("body_invalid");
  }
  if (!isObject(body)) throw badRequest("body_invalid");
  return body;
}

function requireProtocol(protocol, cfg) {
  const p = protocol === undefined ? LEGACY_PROTOCOL : protocol;
  if (!Number.isInteger(p)) throw badRequest("protocol_invalid");
  if (p < cfg.minProtocol) {
    throw new BffError(428, REASON_UPGRADE, {
      reason: REASON_UPGRADE, copy: "upgrade", extra: { min_client_protocol: cfg.minProtocol },
    });
  }
}

async function limit(binding, key) {
  let out;
  try {
    out = await binding.limit({ key });
  } catch {
    throw upstreamError("rate_limit", "upstream_unreachable");
  }
  if (!out || out.success !== true) {
    throw new BffError(429, "rate_limited", { reason: "rate_limited", extra: { retry_after_seconds: 60 } });
  }
}

function proofFromEntitlement(row) {
  if (!row) return "unproven";
  if (row.status === "revoked") return "denied";
  if (row.status === "proven" && (row.role === "operator" || row.role === "internal_beta")) return "proven";
  return "unproven";
}

/** 内容と確定時刻から作る不透明な版。 */
async function versionOf(row) {
  return (await sha256Hex(`${row.id}|${row.byte_sha256}|${row.committed_at_utc}`)).slice(0, 20);
}

async function activeMetricSetId(sb) {
  const rows = await sb.select("active_metric_set", "active_metric_set",
    "pointer_key=eq.default&select=metric_set_version_id&limit=1");
  const id = rows[0] ? String(rows[0].metric_set_version_id || "") : "";
  if (!isUuid(id)) throw upstreamError("active_metric_set", "upstream_invalid", 200);
  return id;
}

const committedBundles = (setId) =>
  `object_kind=eq.web_asof_bundle&status=eq.committed&metric_set_version_id=eq.${setId}`;

function toCommit(row) {
  return versionOf(row).then((version) => ({
    trade_date: row.trade_date,
    benchmark: row.benchmark,
    committed_at_utc: row.committed_at_utc || null,
    version,
  }));
}

async function listDates({ sb, url, cfg }) {
  const before = url.searchParams.get("before");
  const include = url.searchParams.get("include");
  if (before !== null && !isIsoDate(before)) throw badRequest("before_invalid");
  if (include !== null && !isIsoDate(include)) throw badRequest("include_invalid");
  const base = committedBundles(await activeMetricSetId(sb));
  // 1 日あたり最大 2 行（一意索引）。1 行多く取って次ページの有無を判定する。
  const maxRows = DATES_PAGE_SIZE * BENCHMARKS.length;
  const rows = await sb.select("dates", "derived_object_index",
    `${base}${before ? `&trade_date=lt.${before}` : ""}&select=${INDEX_COLUMNS}` +
    `&order=trade_date.desc,benchmark.asc&limit=${maxRows + 1}`);
  const all = [...new Set(rows.map((r) => r.trade_date).filter(isIsoDate))];
  let dates = all.slice(0, DATES_PAGE_SIZE);
  let more = all.length > DATES_PAGE_SIZE;
  if (!more && rows.length > maxRows) {
    dates = dates.slice(0, -1);
    more = true;
  }
  const inPage = new Set(dates);
  const picked = rows.filter((r) => inPage.has(r.trade_date) && BENCHMARKS.includes(r.benchmark));
  if (include && !inPage.has(include)) {
    picked.push(...await sb.select("dates", "derived_object_index",
      `${base}&trade_date=eq.${include}&select=${INDEX_COLUMNS}&limit=2`));
  }
  return {
    dates,
    default: dates[0] || null,
    commits: await Promise.all(picked.map(toCommit)),
    next_before: more && dates.length ? dates[dates.length - 1] : null,
    min_client_protocol: cfg.minProtocol,
  };
}

async function mint({ sb, env, uid, body, cfg, requestId, deps }) {
  requireProtocol(body.protocol, cfg);
  await limit(env.MINT_RATE_LIMITER, uid);
  const asOf = body.as_of;
  const bench = typeof body.benchmark === "string" ? body.benchmark.trim().toLowerCase() : "";
  if (!isIsoDate(asOf) || !BENCHMARKS.includes(bench)) {
    throw new BffError(403, "identity_mismatch", { reason: "identity_mismatch" });
  }
  const setId = await activeMetricSetId(sb);
  const rows = await sb.select("resolve", "derived_object_index",
    `${committedBundles(setId)}&benchmark=eq.${bench}&trade_date=eq.${asOf}` +
    "&select=id,object_key,byte_sha256,size_bytes,status,committed_at_utc,metric_set_version_id,benchmark,trade_date,generation_id" +
    "&order=committed_at_utc.desc&limit=1");
  const row = rows[0];
  if (!row) throw new BffError(404, "not_committed", { reason: "not_committed" });
  const ref = {
    object_key: row.object_key,
    source_table: "derived_object_index",
    source_id: row.id,
    status: row.status,
    sha256: row.byte_sha256,
    size_bytes: row.size_bytes,
    // 期待キーは要求と有効な指標セットから組み立てる。
    metric_set_version_id: setId,
    benchmark: bench,
    trade_date: asOf,
    generation_id: row.generation_id,
  };
  const out = await mintGet(
    {
      request_id: requestId,
      actor_ref: uid,
      operation: "GetObject",
      object_key: row.object_key,
      source_table: ref.source_table,
      source_id: ref.source_id,
      ttl_seconds: TTL_DEFAULT_SECONDS,
    },
    {
      now: () => new Date(deps.now()),
      entitlement: { prove: () => "proven" },
      resolver: { resolve: () => ref },
      audit: {
        // 要求 ID はサーバーが毎回発行するので既存行はない。一意索引が最終的に守る。
        getByRequestId: () => [],
        async insert(grant) {
          const r = await sb.rpc("grants", "record_download_grant", { p_grant: grant, p_daily_limit: cfg.dailyLimit });
          if (r.status === "quota_exceeded") {
            throw new BffError(429, "quota_exceeded", { reason: "quota_exceeded", extra: { retry_after_seconds: 3600 } });
          }
          if (r.status !== "recorded" || !r.grant || !r.grant.id) throw upstreamError("grants", "upstream_invalid", 200);
          return r.grant;
        },
      },
      r2: {
        deliveryBucketIsPublic: () => deliveryBucketIsPublic(env),
        headObject: (key) => headObject(env, key, { fetchImpl: deps.fetchImpl, timeoutMs: deps.timeoutMs }),
        presignGetObject: (key, ttl) => presignGetObject(env, key, ttl),
      },
    },
  );
  if (out.exit_code !== 0) {
    const unavailable = ["entitlement_unproven", "entitlement_denied", "identity_mismatch"].includes(out.reason_code);
    throw new BffError(unavailable ? 403 : 409, "mint_denied", { reason: out.reason_code });
  }
  return {
    grant_id: out.grant_id,
    expires_at_utc: out.expires_at_utc,
    signed_url: deps.rewriteSignedUrl ? deps.rewriteSignedUrl(out.signed_url) : out.signed_url,
    committed_at_utc: row.committed_at_utc || null,
    version: await versionOf(row),
    sha256: out.sha256,
    size_bytes: out.size_bytes,
  };
}

const ROUTES = {
  "POST /v1/session": ({ uid, ent, cfg }) => ({
    uid, role: ent.role, status: ent.status, min_client_protocol: cfg.minProtocol,
  }),
  "GET /v1/dates": listDates,
  "POST /v1/mint": mint,
  "GET /v1/preferences": async ({ sb, uid }) => publicPrefs(await readPrefs(sb, uid)),
  "PATCH /v1/preferences": ({ sb, uid, body, requestId }) => commitLegacy(sb, uid, body, requestId),
  "POST /v1/preferences/ops": ({ sb, uid, body, cfg }) => {
    requireProtocol(body.protocol, cfg);
    return commitOps(sb, uid, body);
  },
  "POST /v1/preferences/ack": ({ sb, uid, body }) => ackNotice(sb, uid, body),
};

function versionInfo(env) {
  const meta = env.CF_VERSION_METADATA || {};
  return { worker: "web-ui-bff", version_id: meta.id || null, commit: meta.tag || null, timestamp: meta.timestamp || null };
}

/**
 * BFF ハンドラを作る。deps はテストと開発用ハーネスのための差し替え口。
 * rewriteSignedUrl は本番では渡さない。
 */
export function createHandler({
  fetchImpl = (input, init) => fetch(input, init),
  now = () => Date.now(),
  log = (line) => console.log(line),
  timeoutMs = 8000,
  rewriteSignedUrl = null,
} = {}) {
  const deps = { fetchImpl, now, timeoutMs, rewriteSignedUrl };
  const jwks = createJwksCache(deps);

  async function dispatch(request, env, url, route, requestId) {
    const cfg = checkConfig(env);
    if (route === "GET /version.json") return versionInfo(env);
    const handler = ROUTES[route];
    if (!handler) throw new BffError(404, "route_not_found");
    const m = /^Bearer\s+(.+)$/i.exec(request.headers.get("Authorization") || "");
    if (!m) throw unauthenticated("jwt_missing");
    const claims = await verifyAccessToken(m[1], env, { jwks, now });
    const uid = claims.sub;
    await limit(env.API_RATE_LIMITER, uid);
    const sb = createSupabase(env, deps);
    const ent = (await sb.select("entitlements", "entitlements",
      `user_id=eq.${uid}&select=user_id,role,status&limit=1`))[0] || null;
    if (proofFromEntitlement(ent) !== "proven") throw new BffError(403, "entitlement_" + proofFromEntitlement(ent));
    const body = request.method === "GET" ? {} : await readBody(request);
    return handler({ sb, env, uid, ent, body, url, cfg, requestId, deps });
  }

  return {
    async fetch(request, env) {
      const started = now();
      const requestId = crypto.randomUUID();
      const cors = corsHeaders(env.STATIC_ORIGIN, request.headers.get("Origin") || "");
      const url = new URL(request.url);
      const route = `${request.method} ${url.pathname}`;
      const known = route in ROUTES || route === "GET /version.json";
      let res;
      let failure = null;
      if (request.method === "OPTIONS") {
        res = handlePreflight(cors);
      } else {
        try {
          const out = await dispatch(request, env, url, route, requestId);
          res = json({ ok: true, ...out, request_id: requestId }, 200, cors);
        } catch (err) {
          failure = err instanceof BffError ? err : new BffError(503, "internal");
          const body = { ok: false, copy: failure.copy, request_id: requestId };
          if (failure.copy !== "login") body.message = COPY[failure.copy] || COPY.temporary;
          if (failure.reason) body.reason_code = failure.reason;
          res = json({ ...body, ...(failure.extra || {}) }, failure.status, cors);
        }
      }
      // 1 リクエスト 1 行。トークン、URL、利用者 ID、本文は出さない。
      const v = versionInfo(env);
      log(JSON.stringify({
        event: "bff_request",
        request_id: requestId,
        route: known ? route : request.method === "OPTIONS" ? "OPTIONS" : "unmatched",
        status: res.status,
        duration_ms: Math.max(0, now() - started),
        dep: failure ? failure.dep : null,
        dep_status: failure ? failure.depStatus : null,
        error: failure ? failure.kind : null,
        reason: failure ? failure.reason : null,
        version_id: v.version_id,
        commit: v.commit,
      }));
      return res;
    },
  };
}
