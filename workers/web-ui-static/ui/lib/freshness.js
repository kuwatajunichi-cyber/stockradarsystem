// 表示中データの鮮度確認。自動では切り替えない。

export const MIN_GAP_MS = 60 * 1000;
export const BUSY_INTERVAL_MS = 5 * 60 * 1000;
export const IDLE_INTERVAL_MS = 30 * 60 * 1000;
export const FAILURES_BEFORE_NOTICE = 2;

/** 平日 16〜22 時 JST は 5 分、それ以外は 30 分。 */
export function pollInterval(nowMs) {
  const jst = new Date(nowMs + 9 * 3600 * 1000);
  const day = jst.getUTCDay();
  const hour = jst.getUTCHours();
  return day >= 1 && day <= 5 && hour >= 16 && hour < 22 ? BUSY_INTERVAL_MS : IDLE_INTERVAL_MS;
}

function latestFor(commits, bench) {
  let best = null;
  for (const c of commits) if (c.benchmark === bench && (!best || c.trade_date > best.trade_date)) best = c;
  return best;
}

/**
 * 通知すべき更新を返す。
 * knownLatest: 利用者が把握している最新日。これより新しい日付だけを「新しい日付」とする。
 */
export function findUpdates(snapshot, commits, knownLatest) {
  const out = [];
  const cur = commits.find((c) => c.trade_date === snapshot.asOf && c.benchmark === snapshot.bench);
  if (cur && cur.version !== snapshot.version) out.push({ kind: "updated", date: cur.trade_date, version: cur.version });
  const latest = latestFor(commits, snapshot.bench);
  if (latest && latest.trade_date > snapshot.asOf && latest.trade_date > (knownLatest || "")) {
    out.push({ kind: "newer", date: latest.trade_date, version: latest.version });
  }
  return out;
}

export function createFreshness({
  fetchIndex, getSnapshot, initialCommits = [], now = () => Date.now(),
  onIndex = () => {}, onUpdates = () => {}, onStale = () => {}, onError = () => {},
}) {
  let lastAttempt = now();
  let lastOk = now();
  let failures = 0;
  let busy = false;
  let stopped = false;
  const known = {};
  const dismissed = new Set();
  const keyOf = (u) => `${u.kind}|${u.date}|${u.version}`;

  const remember = (commits) => {
    for (const c of commits) if (!known[c.benchmark] || c.trade_date > known[c.benchmark]) known[c.benchmark] = c.trade_date;
  };
  remember(initialCommits);

  async function check() {
    const snap = getSnapshot();
    if (stopped || busy || !snap) return false;
    busy = true;
    lastAttempt = now();
    try {
      const payload = await fetchIndex(snap.asOf);
      if (stopped) return false;
      failures = 0;
      lastOk = now();
      onStale(null);
      onIndex(payload);
      const current = getSnapshot();
      if (current) {
        const updates = findUpdates(current, payload.commits || [], known[current.bench]).filter((u) => !dismissed.has(keyOf(u)));
        onUpdates(updates);
      }
      return true;
    } catch (err) {
      if (stopped) return false;
      failures++;
      onError(err);
      if (failures >= FAILURES_BEFORE_NOTICE) onStale(lastOk);
      return false;
    } finally {
      busy = false;
    }
  }

  return {
    /** タブ復帰・pageshow・オンライン復帰。時間帯を問わない。 */
    onResume: () => (now() - lastAttempt >= MIN_GAP_MS ? check() : Promise.resolve(false)),
    /** 定期確認。呼び出し側は 1 分ごとに呼ぶ。 */
    tick: () => (now() - lastAttempt >= pollInterval(now()) ? check() : Promise.resolve(false)),
    dismiss(updates) {
      for (const u of updates) {
        dismissed.add(keyOf(u));
        const snap = getSnapshot();
        if (u.kind === "newer" && snap && u.date > (known[snap.bench] || "")) known[snap.bench] = u.date;
      }
    },
    /** 表示を切り替えたとき、その日付までは把握済みとする。 */
    seen(snap) {
      if (snap.asOf > (known[snap.bench] || "")) known[snap.bench] = snap.asOf;
    },
    stop() { stopped = true; },
  };
}
