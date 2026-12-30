// 予定枠の計算（純関数）。src/stockradar/ops/schedule.py と同じ規則。

export const MINUTE = 60_000;
export const HOUR = 60 * MINUTE;
export const DAY = 24 * HOUR;
// 期限内の枠を探す範囲。2 営業日の期限は大型連休でも 3 週間に収まる。
const LOOKBACK_DAYS = 21;

export const dayString = (ms) => new Date(ms).toISOString().slice(0, 10);
export const dayMs = (s) => Date.parse(`${s}T00:00:00Z`);

export function makeCalendar(cal) {
  const sessions = new Set(cal.sessions);
  const exRights = new Set(cal.ex_rights);
  const start = dayMs(cal.start);
  const end = dayMs(cal.end);
  return {
    end,
    isSession(d) {
      if (d >= start && d <= end) return sessions.has(dayString(d));
      const wd = new Date(d).getUTCDay(); // 収録範囲外は平日で代用する
      return wd >= 1 && wd <= 5;
    },
    isExRights: (d) => exRights.has(dayString(d)),
  };
}

function addSessions(cal, d, n) {
  let cur = d;
  while (!cal.isSession(cur)) cur -= DAY;
  for (let i = 0; i < n; i++) {
    cur += DAY;
    while (!cal.isSession(cur)) cur += DAY;
  }
  return cur;
}

const firesOn = (job, d) => job.day_of_month == null || new Date(d).getUTCDate() === job.day_of_month;

export function makeSlot(cfg, cal, job, d) {
  const offset = job.hour * HOUR + job.minute * MINUTE;
  const start = d + offset;
  const deadline = job.deadline_sessions != null
    ? addSessions(cal, d, job.deadline_sessions) + offset
    : start + job.deadline_hours * HOUR;
  const date = dayString(d);
  const exRights = Boolean(job.ex_rights_retry) && cal.isExRights(d);
  return {
    id: `${job.id}:${date}`, job, day: d, date, start, deadline, exRights,
    isSession: cal.isSession(d),
    morning: d + cfg.retry.ex_rights_morning_offset_minutes * MINUTE,
  };
}

const enabled = (job, d) => dayString(d) >= job.enabled_from;

/** 期限内の枠を開始時刻順（同時刻は定義順）に返す。 */
export function openSlots(cfg, cal, now) {
  const today = Math.floor(now / DAY) * DAY;
  const out = [];
  cfg.jobs.forEach((job, order) => {
    for (let i = LOOKBACK_DAYS; i >= 0; i--) {
      const d = today - i * DAY;
      if (!firesOn(job, d) || !enabled(job, d)) continue;
      const s = makeSlot(cfg, cal, job, d);
      if (s.start <= now && now < s.deadline) out.push({ s, order });
    }
  });
  out.sort((a, b) => a.s.start - b.s.start || a.order - b.order);
  return out.map((x) => x.s);
}

export function dependencySlot(cfg, cal, slot, dep) {
  const job = cfg.jobs.find((j) => j.id === dep.job);
  if (!job) return null;
  let d = slot.day;
  while (!firesOn(job, d)) d -= DAY;
  if (!enabled(job, d)) return null;
  const s = makeSlot(cfg, cal, job, d);
  return s.start <= slot.start && slot.start < s.deadline ? s : null;
}

/** この tick で GitHub を確認するか。 */
export function shouldInspect(cfg, slots, now) {
  if (slots.length === 0) return false;
  const tick = cfg.dispatch.tick_minutes * MINUTE;
  const aligned = Math.floor(now / tick) * tick;
  if (Math.round(aligned / MINUTE) % cfg.dispatch.idle_check_minutes === 0) return true;
  return slots.some((s) => {
    const window = s.job.active_window_minutes * MINUTE;
    if (now - s.start < window) return true;
    return s.exRights && now >= s.morning && now - s.morning < window;
  });
}

export function dispatchInputs(cfg, slot, now) {
  const mode = now - slot.start < cfg.dispatch.normal_window_hours * HOUR ? "normal" : "recover";
  return { slot_id: slot.id, run_date: slot.date, mode };
}

/** run-name から枠 ID を取り出す。 */
export function slotIdFromTitle(title) {
  if (!title || title.includes("(replay)")) return null;
  const m = /\[([a-z][a-z0-9_]*:\d{4}-\d{2}-\d{2})\]/.exec(title);
  return m ? m[1] : null;
}
