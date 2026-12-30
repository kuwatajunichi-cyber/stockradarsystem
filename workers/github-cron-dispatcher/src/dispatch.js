// 1 tick 分の処理。状態は持たず、GitHub 上の実行だけを見て判断する。
import { authMode, getToken, tokenDaysLeft } from "./auth.js";
import { cancelCandidates, decide, mustWait } from "./decide.js";
import { BudgetError, createGitHub, createHttp, GitHubError } from "./github.js";
import { dependencySlot, dispatchInputs, makeCalendar, openSlots, shouldInspect } from "./schedule.js";

export function logEvent(level, event, fields = {}) {
  const line = JSON.stringify({ level, event, ...fields });
  if (level === "error") console.error(line);
  else if (level === "warn") console.warn(line);
  else console.log(line);
}

const message = (err) => (err instanceof Error ? err.message : String(err)).replace(/https?:\/\/\S+/g, "<url>");
const fatal = (err) => err instanceof BudgetError || (err instanceof GitHubError && err.auth);

/** 監視への通知。未設定や失敗では止めない。 */
export async function ping(cfg, env, fetchImpl, ok, body) {
  const key = (env.HEALTHCHECKS_PING_KEY || "").trim();
  if (!key) {
    logEvent("warn", "monitor_not_configured", { check: cfg.monitor.slug });
    return false;
  }
  const url = `${cfg.monitor.ping_base}/${key}/${cfg.monitor.slug}${ok ? "" : "/fail"}`;
  for (let i = 0; i < 2; i++) {
    try {
      const res = await fetchImpl(url, { method: "POST", body: body.slice(0, 2000), signal: AbortSignal.timeout(5000) });
      const text = await res.text();
      if (res.ok && !/not found/i.test(text)) return true;
      logEvent("warn", "monitor_ping_failed", { status: res.status });
      if (res.status < 500 && res.status !== 429) return false;
    } catch (err) {
      logEvent("warn", "monitor_ping_failed", { error: err?.name || "error" });
    }
  }
  return false;
}

async function inspect(cfg, cal, slots, now, gh, dryRun, result) {
  const since = Math.min(...slots.map((s) => s.start));
  const listed = new Map();
  const decided = new Map(); // slot id -> {runs, decision}
  const blocked = new Set(); // 先行する枠が片付いていない排他グループ

  const runsOf = (workflow) => {
    if (!listed.has(workflow)) listed.set(workflow, gh.listRuns(workflow, since));
    return listed.get(workflow);
  };

  async function evaluate(slot) {
    if (decided.has(slot.id)) return decided.get(slot.id);
    const runs = (await runsOf(slot.job.workflow)).filter((r) => r.slotId === slot.id);
    for (const r of cancelCandidates(runs)) {
      r.started = await gh.hasStarted(r.id);
      if (r.started) break;
    }
    const entry = { runs, decision: decide(cfg, slot, runs, now) };
    decided.set(slot.id, entry);
    return entry;
  }

  async function waitingFor(slot) {
    for (const dep of slot.job.depends_on) {
      const ds = dependencySlot(cfg, cal, slot, dep);
      if (!ds || now >= ds.deadline) continue;
      const { runs, decision } = await evaluate(ds);
      if (mustWait(slot, dep, runs, decision, now)) return ds.id;
    }
    return null;
  }

  for (const slot of slots) {
    const group = slot.job.concurrency_group;
    const note = (action, reason, extra = {}) => result.slots.push({ slot: slot.id, action, reason, ...extra });
    try {
      const entry = await evaluate(slot);
      const { action, reason } = entry.decision;
      if (action === "none" || action === "exhausted") {
        if (reason === "active") blocked.add(group);
        note(action, reason);
        continue;
      }
      if (blocked.has(group)) {
        note("wait", "older_slot_pending");
        continue;
      }
      blocked.add(group);
      if (action === "wait") {
        note(action, reason, { at: new Date(entry.decision.at).toISOString() });
        continue;
      }
      const dep = await waitingFor(slot);
      if (dep) {
        note("wait", "dependency", { dependency: dep });
        continue;
      }
      const inputs = dispatchInputs(cfg, slot, now);
      const known = new Set(entry.runs.map((r) => r.id));
      const runId = dryRun ? null : await gh.dispatch(slot.job.workflow, inputs, known, Math.max(since, now - 3_600_000));
      entry.runs = [...entry.runs, { id: runId, slotId: slot.id, status: "queued", conclusion: null, created: now, updated: now }];
      entry.decision = { action: "none", reason: "active" };
      note(dryRun ? "would_dispatch" : "dispatched", reason, { run_id: runId, mode: inputs.mode });
    } catch (err) {
      if (fatal(err)) throw err;
      blocked.add(group);
      result.errors.push(`${slot.id}: ${message(err)}`);
      note("error", message(err));
    }
  }
}

export async function runTick({ cfg, env, now, fetchImpl = (u, i) => fetch(u, i),
  sleep = (ms) => new Promise((r) => setTimeout(r, ms)) }) {
  const cal = makeCalendar(cfg.calendar);
  const slots = openSlots(cfg, cal, now);
  const result = { inspected: false, auth: null, slots: [], errors: [], warnings: [], subrequests: 0 };
  const http = createHttp({ fetchImpl, sleep, cfg });
  const dryRun = String(env.DISPATCH_DRY_RUN || "").trim() === "true";

  if (now >= cal.end + 86_400_000) result.warnings.push(`calendar expired on ${cfg.calendar.end}`);

  try {
    result.auth = authMode(env);
    if (shouldInspect(cfg, slots, now)) {
      result.inspected = true;
      logEvent(result.auth === "github_app" ? "info" : "warn", "auth_mode", { mode: result.auth });
      const token = await getToken(env, http, cfg, now);
      let expiry = null;
      const gh = createGitHub(http, cfg, token, (h) => {
        expiry ??= tokenDaysLeft(h.get("github-authentication-token-expiration"), now);
      });
      await inspect(cfg, cal, slots, now, gh, dryRun, result);
      if (expiry !== null && expiry < cfg.dispatch.token_expiry_warn_days) {
        result.warnings.push(`GH_DISPATCH_TOKEN expires in ${Math.floor(expiry)} days`);
      }
    }
  } catch (err) {
    result.errors.push(message(err));
  }
  result.subrequests = http.state.used;

  for (const w of result.warnings) logEvent("warn", "warning", { message: w });
  const problems = [...result.errors, ...result.warnings];
  logEvent(result.errors.length ? "error" : "info", "tick", { now: new Date(now).toISOString(), dry_run: dryRun, ...result });

  if (problems.length) await ping(cfg, env, fetchImpl, false, problems.join("\n"));
  else if (result.inspected || slots.length === 0) await ping(cfg, env, fetchImpl, true, "ok");
  // 確認しない tick では成功を送らない。直前の失敗を隠さないため。
  return result;
}
