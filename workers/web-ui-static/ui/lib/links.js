// 外部リンクの検査と代入の唯一の窓口。判定は src/stockradar/core/links.py と揃える。
import policy from "../../../../config/link_policy.json" with { type: "json" };

export const LINK_HOSTS = Object.freeze(policy.hosts);
export const EMBED_SANDBOX =
  "allow-scripts allow-same-origin allow-forms allow-popups allow-popups-to-escape-sandbox";

function hostOf(url) {
  if (typeof url !== "string") return null;
  const text = url.trim();
  if (!text || /[\\\s\u0000-\u001f\u007f]/.test(text)) return null;
  // URL パーサが正規化する前の文字列で、スキームとホスト部を確かめる。
  const m = /^https:\/\/([^/?#]*)/i.exec(text);
  if (!m) return null;
  const host = m[1].toLowerCase();
  if (!Object.hasOwn(LINK_HOSTS, host)) return null;
  try {
    const u = new URL(text);
    if (u.protocol !== "https:" || u.hostname !== host || u.port || u.username || u.password) return null;
  } catch {
    return null;
  }
  return { text, host };
}

/** 許可された URL だけを返す。 */
export function safeUrl(url) {
  const hit = hostOf(url);
  return hit ? hit.text : null;
}

/** { url, host, mode, sandbox } または null。 */
export function linkTarget(url) {
  const hit = hostOf(url);
  if (!hit) return null;
  const rule = LINK_HOSTS[hit.host];
  const pdf = /\.pdf$/i.test(new URL(hit.text).pathname);
  const embed = rule.mode === "embed" && !pdf;
  return { url: hit.text, host: hit.host, mode: embed ? "embed" : "new_tab", sandbox: rule.sandbox !== false };
}

export function embedOrigins() {
  return Object.entries(LINK_HOSTS).filter(([, r]) => r.mode === "embed").map(([h]) => "https://" + h);
}

const esc = (s) => String(s).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
  .replaceAll('"', "&quot;").replaceAll("'", "&#39;");

/** 別タブで開くリンクの HTML。innerHtml は呼び出し側でエスケープ済みであること。 */
export function externalLinkHtml(url, innerHtml, className = "") {
  const safe = safeUrl(url);
  if (!safe) return "";
  const cls = className ? ` class="${esc(className)}"` : "";
  return `<a${cls} href="${esc(safe)}" target="_blank" rel="noopener">${innerHtml}</a>`;
}

export function setExternalHref(el, url) {
  const safe = safeUrl(url);
  el.href = safe || "#";
  el.target = "_blank";
  el.rel = "noopener";
  return safe;
}

export function setEmbedSrc(frame, url) {
  const t = linkTarget(url);
  if (!t || t.mode !== "embed") return false;
  if (t.sandbox) frame.setAttribute("sandbox", EMBED_SANDBOX);
  else frame.removeAttribute("sandbox");
  frame.src = t.url;
  return true;
}
