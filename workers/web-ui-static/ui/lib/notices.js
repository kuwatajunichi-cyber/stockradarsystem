// 画面上部の通知欄。種類ごとに 1 行だけ持つ。

const ORDER = ["upgrade", "prefs-error", "load-error", "prefs-dropped", "legacy", "stale", "coverage", "market"];

export function createNotices(host, makeButton) {
  const items = new Map();

  function clear(id) {
    const el = items.get(id);
    if (el) el.remove();
    items.delete(id);
  }

  /** actions: [{ label, onClick }] */
  function show(id, text, { actions = [], tone = "info", detail = null } = {}) {
    clear(id);
    const el = document.createElement("div");
    el.className = `bundle-notice app-notice app-notice-${tone}`;
    el.dataset.notice = id;
    el.setAttribute("role", tone === "error" ? "alert" : "status");
    const body = document.createElement("div");
    body.className = "app-notice-body";
    const p = document.createElement("p");
    p.textContent = text;
    body.append(p);
    if (detail) body.append(detail);
    el.append(body);
    for (const a of actions) {
      const b = makeButton(a.label);
      b.addEventListener("click", () => a.onClick(b));
      el.append(b);
    }
    items.set(id, el);
    const after = ORDER.slice(ORDER.indexOf(id) + 1).map((k) => items.get(k)).find(Boolean);
    host.insertBefore(el, after || null);
  }

  return { show, clear, clearAll: () => [...items.keys()].forEach(clear), has: (id) => items.has(id) };
}
