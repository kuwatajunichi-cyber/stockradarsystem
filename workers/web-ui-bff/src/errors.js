// 応答とログに使う分類済みエラー。メッセージに秘密や URL を入れない。

export class BffError extends Error {
  constructor(status, kind, { reason = null, copy = null, dep = null, depStatus = null, extra = null } = {}) {
    super(kind);
    this.name = "BffError";
    this.status = status;
    this.kind = kind;
    this.reason = reason;
    this.copy = copy || (status === 401 ? "login" : status === 403 ? "unavailable" : "temporary");
    this.dep = dep;
    this.depStatus = depStatus;
    this.extra = extra;
  }
}

export const unauthenticated = (kind = "unauthenticated") => new BffError(401, kind);
export const badRequest = (reason) => new BffError(400, "bad_request", { reason });
export const configError = (kind) => new BffError(503, kind, { dep: "config" });

export function upstreamError(dep, kind, depStatus = null) {
  return new BffError(503, kind, { dep, depStatus });
}

export function fetchErrorKind(err) {
  return err && (err.name === "TimeoutError" || err.name === "AbortError") ? "upstream_timeout" : "upstream_unreachable";
}
