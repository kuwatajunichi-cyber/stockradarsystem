// 画面と BFF が共有するプロトコル定数。

// 1: 全量 PATCH の旧画面。2: 操作単位の設定更新と columnar_v1 バンドル。
export const CLIENT_PROTOCOL = 2;
export const LEGACY_PROTOCOL = 1;

export const COPY = Object.freeze({
  login: "ログインしてください",
  unavailable: "利用できません",
  temporary: "一時的に利用できません",
});

export const REASON_UPGRADE = "client_upgrade_required";

export const BENCHMARKS = Object.freeze(["topix", "nikkei"]);
export const DATES_PAGE_SIZE = 250;
export const MAX_BUNDLE_BYTES = 8 * 1024 * 1024;

export function isIsoDate(value) {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const d = new Date(value + "T00:00:00Z");
  return !Number.isNaN(d.getTime()) && d.toISOString().slice(0, 10) === value;
}

export function isUuid(value) {
  return typeof value === "string" && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(value);
}

export function isSha256(value) {
  return typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
}
