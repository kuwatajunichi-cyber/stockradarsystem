// 静的 UI Worker。公開設定、版情報、CSP 違反報告を扱う。
import { COPY } from "../../shared/protocol.js";

const MAX_REPORT_BYTES = 8192;

/** クエリとフラグメントを落とし、長さを制限する。 */
function stripUrl(v) {
  if (typeof v !== "string" || !v) return null;
  if (/^[a-z-]{1,30}$/i.test(v)) return v; // inline, eval, self など
  try {
    const u = new URL(v);
    if (u.protocol !== "https:" && u.protocol !== "http:") return u.protocol.slice(0, 20);
    return (u.origin + u.pathname).slice(0, 200);
  } catch {
    return null;
  }
}

const word = (v) => (typeof v === "string" && /^[a-z-]{1,40}$/.test(v) ? v : null);

export function sanitizeCspReport(body) {
  const list = Array.isArray(body) ? body.slice(0, 5).map((r) => r && r.body) : [body && body["csp-report"]];
  return list.filter((r) => r && typeof r === "object").map((r) => ({
    event: "csp_violation",
    directive: word(r["effective-directive"] || r.effectiveDirective || String(r["violated-directive"] || "").split(" ")[0]),
    blocked: stripUrl(r["blocked-uri"] || r.blockedURL),
    document: stripUrl(r["document-uri"] || r.documentURL),
    source: stripUrl(r["source-file"] || r.sourceFile),
    line: Number.isInteger(r["line-number"] ?? r.lineNumber) ? (r["line-number"] ?? r.lineNumber) : null,
    disposition: word(r.disposition),
  }));
}

async function readLimited(request) {
  if (Number(request.headers.get("content-length") || 0) > MAX_REPORT_BYTES) return null;
  if (!request.body) return "";
  const reader = request.body.getReader();
  const chunks = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_REPORT_BYTES) {
      await reader.cancel();
      return null;
    }
    chunks.push(value);
  }
  return new Blob(chunks).text();
}

export function createStaticHandler({ log = (line) => console.log(line), allowLocal = false } = {}) {
  let cached = null;

  // ビルドが _headers と同時に書いた定義を読む。
  async function securityHeaders(env, url) {
    if (cached) return cached;
    const res = await env.ASSETS.fetch(new Request(new URL("/security-headers.json", url)));
    if (!res.ok) throw new Error("security headers missing");
    cached = await res.json();
    return cached;
  }

  const okOrigin = (v) => v.startsWith("https://") || (allowLocal && v.startsWith("http://127.0.0.1:"));

  return {
    async fetch(request, env) {
      const url = new URL(request.url);
      const path = url.pathname;
      if (!["/config.json", "/version.json", "/csp-report"].includes(path)) return env.ASSETS.fetch(request);

      let sec;
      try {
        sec = await securityHeaders(env, url);
      } catch {
        log(JSON.stringify({ event: "static_error", error: "security_headers_missing" }));
        return new Response(JSON.stringify({ ok: false, copy: "temporary", message: COPY.temporary }), {
          status: 503,
          headers: { "content-type": "application/json; charset=utf-8", "content-security-policy": "default-src 'none'" },
        });
      }
      const respond = (data, status = 200) => new Response(data === null ? null : JSON.stringify(data), {
        status,
        headers: { ...sec, "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
      });

      if (path === "/csp-report") {
        if (request.method !== "POST") return respond({ ok: false }, 405);
        const text = await readLimited(request);
        if (text === null) return respond(null, 413);
        try {
          for (const r of sanitizeCspReport(JSON.parse(text))) log(JSON.stringify(r));
        } catch {
          return respond(null, 400);
        }
        return respond(null, 204);
      }
      if (path === "/version.json") {
        const meta = env.CF_VERSION_METADATA || {};
        return respond({
          ok: true, worker: "web-ui-static", version_id: meta.id || null, commit: meta.tag || null,
          timestamp: meta.timestamp || null,
        });
      }
      const supabaseUrl = String(env.SUPABASE_URL || "").trim();
      const publishable = String(env.SUPABASE_PUBLISHABLE_KEY || "").trim();
      const bffOrigin = String(env.BFF_ORIGIN || "").replace(/\/$/, "");
      if (!okOrigin(supabaseUrl) || !publishable || !okOrigin(bffOrigin)) {
        log(JSON.stringify({ event: "static_error", error: "config_invalid" }));
        return respond({ ok: false, copy: "temporary", message: COPY.temporary }, 503);
      }
      return respond({
        ok: true,
        supabaseUrl,
        supabasePublishableKey: publishable,
        emailRedirectTo: url.origin + "/",
        bffOrigin,
      });
    },
  };
}
