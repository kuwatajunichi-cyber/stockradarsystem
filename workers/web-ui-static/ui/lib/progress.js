const $ = (id) => document.getElementById(id);

export function showBootProgress(label, ratio) {
  const root = $("boot-progress");
  const bar = $("boot-progress-bar");
  const lab = $("boot-progress-label");
  if (!root) return;
  root.hidden = false;
  root.setAttribute("aria-busy", "true");
  if (lab && label) lab.textContent = label;
  if (!bar) return;
  if (typeof ratio === "number" && Number.isFinite(ratio)) {
    const pct = Math.max(4, Math.min(100, Math.round(ratio * 100)));
    bar.indeterminate = false;
    bar.value = pct;
    bar.setAttribute("aria-valuenow", String(pct));
  } else {
    bar.indeterminate = true;
    bar.removeAttribute("aria-valuenow");
  }
}

export function hideBootProgress() {
  const root = $("boot-progress");
  if (!root) return;
  root.hidden = true;
  root.setAttribute("aria-busy", "false");
}
