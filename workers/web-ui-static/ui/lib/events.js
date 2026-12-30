// 行のイベント状態と、バンドル全体の注記。
import { safeUrl } from "./links.js";

export const UNKNOWN_MATERIAL_TEXT = "材料不明・需給起因疑い";
export const EVENT_UNAVAILABLE_TEXT = "ニュース・開示情報を取得できませんでした";
export const EVENT_NOT_COLLECTED_TEXT = "ニュース・開示情報は未収集です";
const STATUSES = new Set(["not_target", "found", "none", "unavailable", "not_collected"]);

function rawItems(row) {
  if (!row) return [];
  const out = [];
  const bundled = row.event_news_bundle;
  if (Array.isArray(bundled)) {
    for (const it of bundled.slice(0, 3)) {
      if (!it || it.title == null || String(it.title).trim() === "") continue;
      out.push({ n: out.length + 1, title: String(it.title), url: it.url || null });
    }
    if (out.length) return out;
  }
  for (let i = 1; i <= 3; i++) {
    const title = row[`event_news_${i}_title`];
    if (title == null || String(title).trim() === "") continue;
    out.push({ n: i, title: String(title), url: row[`event_news_${i}_url`] || null });
  }
  return out;
}

/** event_status を優先し、無い旧バンドルだけ文言で判定する。 */
export function eventStatus(row) {
  if (row && STATUSES.has(row.event_status)) return row.event_status;
  const items = rawItems(row);
  if (!items.length) return "not_target";
  return items.length === 1 && items[0].title.trim() === UNKNOWN_MATERIAL_TEXT ? "none" : "found";
}

/** 候補の代わりに出す注記。候補がある行と対象外の行は ""。 */
export function eventNote(row) {
  switch (eventStatus(row)) {
    case "none": {
      const items = rawItems(row);
      return items.length ? items[0].title.trim() : UNKNOWN_MATERIAL_TEXT;
    }
    case "unavailable":
      return EVENT_UNAVAILABLE_TEXT;
    case "not_collected":
      // 旧 CSV から作ったバンドルは全行が not_collected になる。対象行だけに出す。
      return row.research_prompt_block || rawItems(row).length ? EVENT_NOT_COLLECTED_TEXT : "";
    default:
      return "";
  }
}

/** 表示用の項目。URL はここで一括検査する。 */
export function eventNewsItems(row) {
  const status = eventStatus(row);
  if (status === "not_target") return [];
  if (status !== "found") {
    const note = eventNote(row);
    return note ? [{ n: 1, title: note, url: null }] : [];
  }
  return rawItems(row).map((it) => ({ ...it, url: safeUrl(it.url) }));
}

export function countRejectedLinks(rows) {
  let n = 0;
  for (const row of rows) {
    for (const it of rawItems(row)) if (it.url && !safeUrl(it.url)) n++;
    for (const k of Object.keys(row)) if (k.startsWith("link_") && row[k] && !safeUrl(row[k])) n++;
  }
  return n;
}

export function marketNote(ctx) {
  if (!ctx || ctx.surge !== true) return "";
  if (typeof ctx.note === "string" && ctx.note.trim()) return ctx.note.trim();
  const pct = typeof ctx.ratio === "number" && Number.isFinite(ctx.ratio) ? `全体の${Math.round(ctx.ratio * 100)}%の銘柄で` : "多くの銘柄で";
  return `この日は${pct}売買代金が急増しています。市場全体の要因が影響している可能性があります。`;
}

const SOURCE_NAMES = { tdnet: "TDnet", kabutan: "株探" };
const SOURCE_PROBLEMS = {
  partial: "一部を取得できませんでした",
  truncated: "上限に達したため一部のみです",
  blocked: "取得できませんでした",
  failed: "取得できませんでした",
};

export function coverageNote(coverage, rows = []) {
  const sources = coverage && coverage.sources && typeof coverage.sources === "object" ? Object.entries(coverage.sources) : [];
  const statusOf = (v) => (v && typeof v === "object" ? v.status : v);
  const problems = [];
  for (const [name, v] of sources) {
    const s = statusOf(v);
    if (s === "complete" || s === "disabled") continue;
    const label = Object.hasOwn(SOURCE_NAMES, name) ? SOURCE_NAMES[name] : name;
    problems.push(`${label}: ${Object.hasOwn(SOURCE_PROBLEMS, s) ? SOURCE_PROBLEMS[s] : "取得状況を確認できません"}`);
  }
  if (problems.length) {
    return `ニュース・開示情報に欠けがある可能性があります（${problems.join("、")}）。`;
  }
  if (rows.some((r) => r.event_status === "unavailable")) {
    return "一部の銘柄でニュース・開示情報を取得できませんでした。";
  }
  if ((sources.length && sources.every(([, v]) => statusOf(v) === "disabled")) ||
      rows.some((r) => r.event_status === "not_collected")) {
    // 再生成では、元の内容を引き継いだ行と未収集の行が混ざる。
    if (rows.some((r) => r.event_status === "found" || r.event_status === "none")) {
      return "一部の銘柄でニュース・開示情報が収集されていません。";
    }
    return "この基準日のニュース・開示情報は収集されていません。";
  }
  return "";
}
