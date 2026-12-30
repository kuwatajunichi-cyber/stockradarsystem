// 認証の状態機械。
// booting → signed_out ⇄ sending → sent | rate_limited
// booting → checking → loading → ready
// 失敗: temporary（再試行）| unavailable（ログアウト）| upgrade（再読み込み）
import { COPY } from "../../../shared/protocol.js";
import { ApiError, errorKind, needsUpgrade } from "./api.js";

export const INBOX_COPY = "メールを確認してください";
export const DEFAULT_WAIT_SECONDS = 60;

export const TRANSITIONS = {
  booting: ["signed_out", "checking", "temporary"],
  signed_out: ["sending", "checking"],
  sending: ["sent", "signed_out", "rate_limited", "checking"],
  sent: ["sending", "checking"],
  rate_limited: ["signed_out", "checking"],
  checking: ["loading", "signed_out", "temporary", "unavailable", "upgrade"],
  loading: ["ready", "signed_out", "temporary", "unavailable", "upgrade"],
  ready: ["signed_out", "unavailable", "upgrade", "temporary"],
  temporary: ["booting", "checking", "signed_out"],
  unavailable: ["signed_out"],
  upgrade: ["signed_out"],
};

/** signInWithOtp のエラー分類。未登録は登録の有無を明かさない。 */
export function classifyOtpError(error) {
  if (!error) return { outcome: "sent" };
  const code = String(error.code || "");
  const msg = String(error.message || "");
  if (code === "otp_disabled" || code === "signup_disabled" || /signups? not allowed/i.test(msg)) return { outcome: "sent" };
  if (error.status === 429 || code.startsWith("over_")) {
    const m = /after (\d+) seconds?/i.exec(msg);
    return { outcome: "rate_limited", wait: m ? Math.max(1, Number(m[1])) : DEFAULT_WAIT_SECONDS };
  }
  if (code === "validation_failed" || code === "email_address_invalid") return { outcome: "invalid" };
  return { outcome: "temporary" };
}

/**
 * ports: {
 *   loadConfig() -> cfg, createAuth(cfg) -> { getSession, signInWithOtp, signOut },
 *   checkSession(cfg) -> session body, startApp(cfg, body) -> void, stopApp(),
 *   render(state)
 * }
 */
export function createAuthMachine(ports, { setTimer = (f, ms) => setTimeout(f, ms), clearTimer = (t) => clearTimeout(t) } = {}) {
  let state = { name: "booting", message: "", form: false };
  let cfg = null;
  let auth = null;
  let waitTimer = null;
  let gen = 0;

  function go(name, extra = {}) {
    if (name !== state.name && !TRANSITIONS[state.name].includes(name)) {
      throw new Error(`invalid auth transition ${state.name} -> ${name}`);
    }
    if (waitTimer) { clearTimer(waitTimer); waitTimer = null; }
    state = { name, message: "", form: ["signed_out", "sending", "sent"].includes(name), ...extra };
    ports.render(state);
  }

  function fail(err) {
    const kind = errorKind(err);
    const requestId = (err && err.requestId) || null;
    ports.stopApp();
    if (kind === "login") return go("signed_out", { message: COPY.login });
    if (kind === "unavailable") return go("unavailable", { message: COPY.unavailable });
    if (kind === "upgrade") return go("upgrade", { message: "画面が新しくなりました。再読み込みしてください。" });
    const wait = err && err.status === 429 ? Math.min(err.retryAfter || DEFAULT_WAIT_SECONDS, 300) : 0;
    go("temporary", { message: COPY.temporary, requestId, wait });
    if (wait) waitTimer = setTimer(() => go("temporary", { message: COPY.temporary, requestId, wait: 0 }), wait * 1000);
  }

  async function enter() {
    const mine = ++gen;
    go("checking");
    try {
      const body = await ports.checkSession(cfg);
      if (mine !== gen) return;
      if (needsUpgrade(body)) return fail(new ApiError("upgrade"));
      go("loading");
      await ports.startApp(cfg, body);
      if (mine !== gen) return;
      go("ready");
    } catch (err) {
      if (mine === gen) fail(err);
    }
  }

  async function start() {
    const mine = ++gen;
    go("booting");
    let session;
    try {
      if (!cfg) cfg = await ports.loadConfig();
      if (!auth) auth = ports.createAuth(cfg);
      session = await auth.getSession();
    } catch (err) {
      if (mine === gen) fail(err);
      return;
    }
    if (mine !== gen) return;
    if (session) await enter();
    else go("signed_out");
  }

  return {
    start,
    async submit(email) {
      if (!email || !["signed_out", "sent"].includes(state.name)) return;
      const mine = gen;
      go("sending");
      let error = null;
      try {
        ({ error } = await auth.signInWithOtp({
          email,
          options: { emailRedirectTo: cfg.emailRedirectTo, shouldCreateUser: false },
        }));
      } catch (err) {
        error = err || {};
      }
      if (mine !== gen) return;
      const r = classifyOtpError(error);
      if (r.outcome === "sent") go("sent", { message: INBOX_COPY });
      else if (r.outcome === "invalid") go("signed_out", { message: "メールアドレスを確認してください" });
      else if (r.outcome === "rate_limited") {
        go("rate_limited", { form: true, wait: r.wait, message: `送信が続いています。${r.wait}秒ほど待ってからもう一度お試しください。` });
        waitTimer = setTimer(() => go("signed_out"), r.wait * 1000);
      } else go("signed_out", { message: COPY.temporary });
    },
    async retry() {
      if (state.name !== "temporary" || state.wait) return;
      if (!auth) return start();
      let session = null;
      try {
        session = await auth.getSession();
      } catch (err) {
        return fail(err);
      }
      if (state.name !== "temporary") return;
      if (session) await enter();
      else go("signed_out");
    },
    async logout() {
      gen++;
      ports.stopApp();
      try {
        if (auth) await auth.signOut();
      } catch {
        // 通信に失敗しても画面はログインに戻す。
      }
      go("signed_out");
    },
    /** 別タブでのログイン。 */
    signedIn() {
      if (["signed_out", "sending", "sent", "rate_limited"].includes(state.name)) return enter();
    },
    signedOut() {
      if (["checking", "loading", "ready", "temporary", "unavailable", "upgrade"].includes(state.name)) {
        gen++;
        ports.stopApp();
        go("signed_out");
      }
    },
    /** 利用中に起きた回復できないエラー。 */
    fatal(err) {
      if (state.name === "ready") {
        gen++;
        fail(err);
      }
    },
    get state() { return state; },
  };
}
