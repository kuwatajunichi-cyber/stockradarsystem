// CSP と付随ヘッダーの組み立て。
import { embedOrigins } from "../ui/lib/links.js";

export const CSP_REPORT_PATH = "/csp-report";
export const HEADERS_MANIFEST = "/security-headers.json";

const HEADER_BY_MODE = {
  enforce: "Content-Security-Policy",
  "report-only": "Content-Security-Policy-Report-Only",
};

function origin(value, allowLocal) {
  const u = new URL(value);
  const local = allowLocal && u.protocol === "http:" && u.hostname === "127.0.0.1";
  if ((u.protocol !== "https:" && !local) || u.origin !== String(value).replace(/\/$/, "")) {
    throw new Error(`invalid CSP origin: ${value}`);
  }
  return u.origin;
}

export function buildCsp({ supabaseUrl, bffOrigin, r2Origin, allowLocal = false }) {
  const connect = [...new Set([supabaseUrl, bffOrigin, r2Origin].map((o) => origin(o, allowLocal)))];
  const frames = embedOrigins();
  return [
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self'",
    "style-src-attr 'unsafe-inline'",
    "img-src 'self' data:",
    "font-src 'self'",
    // data: は Web Awesome のアイコン取得に必要。
    `connect-src 'self' data: ${connect.join(" ")}`,
    `frame-src ${frames.length ? frames.join(" ") : "'none'"}`,
    "manifest-src 'self'",
    "worker-src 'none'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'none'",
    "frame-ancestors 'none'",
    `report-uri ${CSP_REPORT_PATH}`,
  ].join("; ");
}

export function buildSecurityHeaders(opts) {
  const name = HEADER_BY_MODE[opts.cspMode];
  if (!name) throw new Error(`invalid cspMode: ${opts.cspMode}`);
  return {
    [name]: buildCsp(opts),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
  };
}

/** Workers Static Assets の _headers 形式。 */
export function renderHeadersFile(headers) {
  const lines = ["/*"];
  for (const [k, v] of Object.entries(headers)) {
    const line = `  ${k}: ${v}`;
    if (line.length > 2000) throw new Error(`_headers line too long: ${k}`);
    lines.push(line);
  }
  lines.push("/assets/*", "  Cache-Control: public, max-age=31536000, immutable");
  return lines.join("\n") + "\n";
}
