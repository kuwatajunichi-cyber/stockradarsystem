// 枠ごとの起動判定（純関数）。
import { MINUTE } from "./schedule.js";

export const isActive = (r) => r.status !== "completed";
export const isSuccess = (r) => !isActive(r) && r.conclusion === "success";
export const isCancelled = (r) => !isActive(r) && r.conclusion === "cancelled";

/** 開始前の取消かを調べる対象（先頭から続く取消）。 */
export function cancelCandidates(runs) {
  if (runs.some((r) => isActive(r) || isSuccess(r))) return [];
  const ordered = [...runs].sort((a, b) => a.created - b.created);
  const i = ordered.findIndex((r) => !isCancelled(r));
  return i < 0 ? ordered : ordered.slice(0, i);
}

/**
 * 判定表を上から順に適用する。
 * runs: {status, conclusion, created, updated, started?} started=false は開始前の取消。
 * 戻り値: {action: "none"|"dispatch"|"wait"|"exhausted", reason, at?}
 */
export function decide(cfg, slot, runs, now) {
  const r = cfg.retry;
  if (runs.some(isActive)) return { action: "none", reason: "active" };
  if (runs.some(isSuccess)) return { action: "none", reason: "succeeded" };
  if (runs.length === 0) return { action: "dispatch", reason: "first" };
  if (runs.every((x) => isCancelled(x) && x.started === false)) {
    return runs.length <= r.max_cancel_restarts
      ? { action: "dispatch", reason: "cancelled_before_start" }
      : { action: "exhausted", reason: "cancel_limit" };
  }

  const last = Math.max(...runs.map((x) => x.updated));
  // 取消だけの後に始まった実行は 1 回目と数える。
  const ordered = [...runs].sort((a, b) => a.created - b.created);
  const firstReal = ordered.findIndex((x) => !(isCancelled(x) && x.started === false));
  const attempts = ordered.length - Math.max(firstReal, 0);

  let at;
  if (slot.exRights) {
    if (attempts === 1) at = last + r.ex_rights_delay_minutes * MINUTE;
    else if (attempts === 2) at = Math.max(slot.morning, last + r.delay_minutes * MINUTE);
    else return { action: "exhausted", reason: "retry_limit" };
  } else {
    if (attempts > r.max_retries) return { action: "exhausted", reason: "retry_limit" };
    at = last + r.delay_minutes * MINUTE;
  }
  if (at >= slot.deadline) return { action: "exhausted", reason: "retry_after_deadline" };
  return now >= at ? { action: "dispatch", reason: "retry" } : { action: "wait", reason: "retry_wait", at };
}

/**
 * 先行ジョブを待つか。待ちの起点は自分の開始時刻と先行の最初の実行の遅い方。
 * depDecision は先行枠の判定。
 */
export function mustWait(slot, dep, depRuns, depDecision, now) {
  if (depRuns.some(isSuccess)) return false;
  if (depDecision.action === "exhausted") return false;
  const first = depRuns.length ? Math.min(...depRuns.map((x) => x.created)) : slot.start;
  const anchor = Math.max(slot.start, first);
  return now < anchor + dep.wait_minutes * MINUTE;
}
