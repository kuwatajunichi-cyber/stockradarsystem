import { fetchErrorKind, upstreamError } from "./errors.js";

/** PostgREST の薄い窓口。失敗は依存先名つきの 503 にする。 */
export function createSupabase(env, { fetchImpl, timeoutMs }) {
  const base = String(env.SUPABASE_URL).replace(/\/$/, "");
  const key = String(env.SUPABASE_SECRET_KEY).trim();

  async function call(dep, path, init = {}) {
    let res;
    try {
      res = await fetchImpl(base + path, {
        ...init,
        headers: {
          apikey: key,
          Authorization: `Bearer ${key}`,
          "Content-Type": "application/json",
          ...(init.headers || {}),
        },
        signal: AbortSignal.timeout(timeoutMs),
      });
    } catch (err) {
      throw upstreamError(dep, fetchErrorKind(err));
    }
    if (!res.ok) {
      if (res.body) await res.body.cancel().catch(() => undefined);
      throw upstreamError(dep, "upstream_status", res.status);
    }
    try {
      return await res.json();
    } catch (err) {
      throw upstreamError(dep, err && err.name === "SyntaxError" ? "upstream_invalid" : fetchErrorKind(err), res.status);
    }
  }

  return {
    async select(dep, table, query) {
      const rows = await call(dep, `/rest/v1/${table}?${query}`);
      if (!Array.isArray(rows)) throw upstreamError(dep, "upstream_invalid", 200);
      return rows;
    },
    async rpc(dep, name, args) {
      const out = await call(dep, `/rest/v1/rpc/${name}`, { method: "POST", body: JSON.stringify(args) });
      if (!out || typeof out !== "object" || Array.isArray(out)) throw upstreamError(dep, "upstream_invalid", 200);
      return out;
    },
  };
}
