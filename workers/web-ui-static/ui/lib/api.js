// BFF と署名 URL への通信。
import { CLIENT_PROTOCOL, MAX_BUNDLE_BYTES, isSha256 } from "../../../shared/protocol.js";
import { decodeBundle } from "./bundle-codec.js";

export class ApiError extends Error {
  /** kind: login | unavailable | temporary | upgrade | rejected */
  constructor(kind, { status = 0, reason = null, requestId = null, retryAfter = null } = {}) {
    super(reason || kind);
    this.name = "ApiError";
    this.kind = kind;
    this.status = status;
    this.reason = reason;
    this.requestId = requestId;
    this.retryAfter = retryAfter;
  }
}

export function errorKind(err) {
  return err instanceof ApiError ? err.kind : "temporary";
}

function kindOf(status) {
  if (status === 401) return "login";
  if (status === 403) return "unavailable";
  if (status === 428) return "upgrade";
  if (status === 400 || status === 413) return "rejected";
  return "temporary";
}

const isAbort = (err, signal) => (signal && signal.aborted) || (err && err.name === "AbortError");

export function createApi({ origin, getToken, fetchImpl = (...a) => fetch(...a), timeoutMs = 20000 }) {
  const base = String(origin).replace(/\/$/, "");

  async function send(path, { method, body, signal }, token) {
    const ctl = new AbortController();
    const abort = () => ctl.abort();
    const timer = setTimeout(abort, timeoutMs);
    if (signal) {
      if (signal.aborted) abort();
      else signal.addEventListener("abort", abort, { once: true });
    }
    try {
      const res = await fetchImpl(base + path, {
        method,
        headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: ctl.signal,
      });
      const text = await res.text();
      return { status: res.status, ok: res.ok, text };
    } catch (err) {
      if (signal && signal.aborted) throw err;
      throw new ApiError("temporary", { reason: "network" });
    } finally {
      clearTimeout(timer);
      if (signal) signal.removeEventListener("abort", abort);
    }
  }

  async function request(path, { method = "GET", body, signal } = {}) {
    const init = { method, body, signal };
    const token = await getToken(false);
    if (!token) throw new ApiError("login");
    let res = await send(path, init, token);
    if (res.status === 401) {
      const fresh = await getToken(true);
      if (fresh && fresh !== token) res = await send(path, init, fresh);
    }
    let data = null;
    try {
      data = JSON.parse(res.text);
    } catch {
      data = null;
    }
    if (!res.ok) {
      throw new ApiError(kindOf(res.status), {
        status: res.status,
        reason: (data && data.reason_code) || null,
        requestId: (data && data.request_id) || null,
        retryAfter: (data && data.retry_after_seconds) || null,
      });
    }
    if (!data || data.ok !== true) throw new ApiError("temporary", { status: res.status, reason: "bad_response" });
    return data;
  }

  return {
    request,
    session: () => request("/v1/session", { method: "POST" }),
    dates: ({ before, include } = {}) => {
      const q = new URLSearchParams();
      if (before) q.set("before", before);
      if (include) q.set("include", include);
      const s = q.toString();
      return request("/v1/dates" + (s ? "?" + s : ""));
    },
    mint: (asOf, bench, signal) =>
      request("/v1/mint", { method: "POST", signal, body: { as_of: asOf, benchmark: bench, protocol: CLIENT_PROTOCOL } }),
    getPrefs: () => request("/v1/preferences"),
    postOps: (batch) => request("/v1/preferences/ops", { method: "POST", body: { ...batch, protocol: CLIENT_PROTOCOL } }),
    ackNotice: (id) => request("/v1/preferences/ack", { method: "POST", body: { id } }),
  };
}

export function needsUpgrade(payload) {
  return !!payload && Number.isInteger(payload.min_client_protocol) && payload.min_client_protocol > CLIENT_PROTOCOL;
}

/** 続きのページをすべて読む。 */
export async function fetchAllDates(api, maxPages = 40) {
  const first = await api.dates();
  if (needsUpgrade(first)) throw new ApiError("upgrade", { reason: "client_upgrade_required" });
  const dates = [...(first.dates || [])];
  const commits = [...(first.commits || [])];
  let before = first.next_before;
  for (let i = 1; before && i < maxPages; i++) {
    const page = await api.dates({ before });
    dates.push(...(page.dates || []));
    commits.push(...(page.commits || []));
    if (page.next_before && page.next_before >= before) throw new ApiError("temporary", { reason: "bad_cursor" });
    before = page.next_before;
  }
  return { dates, commits, default: first.default || dates[0] || null, truncated: !!before };
}

export async function sha256Hex(buf) {
  const d = new Uint8Array(await crypto.subtle.digest("SHA-256", buf));
  return Array.from(d, (b) => b.toString(16).padStart(2, "0")).join("");
}

async function readBody(res, onBytes) {
  const total = Number(res.headers.get("content-length") || 0);
  if (total > MAX_BUNDLE_BYTES) throw new ApiError("temporary", { reason: "bundle_too_large" });
  if (!res.body) return res.arrayBuffer();
  const reader = res.body.getReader();
  const chunks = [];
  let got = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    got += value.byteLength;
    if (got > MAX_BUNDLE_BYTES) {
      await reader.cancel();
      throw new ApiError("temporary", { reason: "bundle_too_large" });
    }
    if (onBytes) onBytes(got, total);
  }
  const out = new Uint8Array(got);
  let at = 0;
  for (const c of chunks) {
    out.set(c, at);
    at += c.byteLength;
  }
  return out.buffer;
}

/** 受信バイト列の SHA-256 を照合してから復号する。 */
export async function parseBundle(buf, expectedSha) {
  if (!isSha256(expectedSha) || (await sha256Hex(buf)) !== expectedSha) {
    throw new ApiError("temporary", { reason: "checksum_mismatch" });
  }
  try {
    const stream = new Blob([buf]).stream().pipeThrough(new DecompressionStream("gzip"));
    const raw = JSON.parse(await new Response(stream).text());
    let bundle;
    try {
      bundle = decodeBundle(raw);
    } catch (err) {
      if (raw && raw.encoding !== undefined && String(err && err.message).startsWith("unsupported")) {
        throw new ApiError("upgrade", { reason: "unsupported_encoding" });
      }
      throw err;
    }
    if (!bundle || !Array.isArray(bundle.rows) || !bundle.series || typeof bundle.series !== "object") {
      throw new Error("shape");
    }
    return bundle;
  } catch (err) {
    if (err instanceof ApiError) throw err;
    throw new ApiError("temporary", { reason: "bundle_invalid" });
  }
}

export async function fetchSnapshot(api, { asOf, bench }, { signal, progress = () => {}, fetchImpl = (...a) => fetch(...a) } = {}) {
  progress("署名付きURLを発行しています", 0.62);
  const minted = await api.mint(asOf, bench, signal);
  if (!minted.signed_url || !minted.version || !isSha256(minted.sha256)) {
    throw new ApiError("temporary", { reason: "bad_response" });
  }
  progress("束をダウンロードしています", 0.68);
  let buf;
  try {
    const res = await fetchImpl(minted.signed_url, { cache: "no-store", signal });
    if (!res.ok) throw new ApiError("temporary", { status: res.status, reason: "download_failed" });
    buf = await readBody(res, (got, total) =>
      progress("束をダウンロードしています", total > 0 ? 0.68 + 0.22 * Math.min(1, got / total) : 0.78));
  } catch (err) {
    if (err instanceof ApiError || isAbort(err, signal)) throw err;
    throw new ApiError("temporary", { reason: "download_failed" });
  }
  progress("束を展開しています", 0.92);
  const bundle = await parseBundle(buf, minted.sha256);
  return { bundle, version: minted.version, committedAt: minted.committed_at_utc || null };
}
