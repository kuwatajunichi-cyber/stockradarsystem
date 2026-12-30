// 認証の状態機械を Supabase Auth と画面につなぐ。
import { createClient } from "@supabase/supabase-js";
import { startApp, stopApp } from "./app.js";
import { ApiError, createApi } from "./lib/api.js";
import { createAuthMachine } from "./lib/auth-machine.js";
import { hideBootProgress, showBootProgress } from "./lib/progress.js";

const $ = (id) => document.getElementById(id);
const ACCESS_TOKEN_REFRESH_MS = 330000;

let supabaseClient = null;
let api = null;

function accessTokenExpiresSoon(session, withinMs) {
  if (!session || !session.access_token || !session.expires_at) return true;
  return session.expires_at * 1000 - Date.now() <= withinMs;
}

const isTransient = (error) =>
  !!error && (error.name === "AuthRetryableFetchError" || error.status === 0 || error.status >= 500 || error.status === 429);

async function readSession() {
  const out = await supabaseClient.auth.getSession();
  const session = out && out.data ? out.data.session : null;
  if (!session && out && isTransient(out.error)) throw new ApiError("temporary", { reason: "auth_unreachable" });
  return session;
}

async function freshAccessToken(force) {
  if (!supabaseClient) return null;
  let session = await readSession();
  if (session && (force || accessTokenExpiresSoon(session, ACCESS_TOKEN_REFRESH_MS))) {
    const refreshed = await supabaseClient.auth.refreshSession();
    const next = refreshed && refreshed.data ? refreshed.data.session : null;
    if (next && next.access_token) session = next;
    else if (accessTokenExpiresSoon(session, 0) || force) {
      if (isTransient(refreshed && refreshed.error)) throw new ApiError("temporary", { reason: "auth_unreachable" });
    }
  }
  if (!session || !session.access_token || accessTokenExpiresSoon(session, 0)) return null;
  return session.access_token;
}

let loginCredentialGeneration = 0;

function setLoginCredentialArmed(armed) {
  const email = $("email");
  if (!email) return;
  const generation = ++loginCredentialGeneration;
  email.disabled = !armed;
  email.autocomplete = armed ? "username" : "off";
  email.name = armed ? "email" : "";
  if (armed) email.setAttribute("name", "email");
  else email.removeAttribute("name");
  const sync = () => {
    if (generation !== loginCredentialGeneration) return;
    const inner = email.shadowRoot && email.shadowRoot.querySelector("input");
    if (!inner) return;
    inner.disabled = !armed;
    inner.autocomplete = armed ? "username" : "off";
    inner.setAttribute("autocomplete", armed ? "username" : "off");
    if (armed) inner.setAttribute("name", "email");
    else inner.removeAttribute("name");
  };
  sync();
  const ready = email.updateComplete;
  if (ready && typeof ready.then === "function") ready.then(sync);
}

function render(s) {
  const shell = $("login-shell");
  shell.dataset.authState = s.name;
  if (s.name === "booting" || s.name === "checking" || s.name === "loading" || s.name === "ready") {
    shell.hidden = true;
    setLoginCredentialArmed(false);
    $("app-root").hidden = s.name !== "ready";
    if (s.name === "ready") hideBootProgress();
    else if (s.name === "booting") showBootProgress("設定を読み込んでいます", 0.08);
    else if (s.name === "checking") showBootProgress("ログインを確認しています", 0.28);
    return;
  }
  hideBootProgress();
  setLoginCredentialArmed(s.form);
  shell.hidden = false;
  $("app-root").hidden = true;
  $("form").hidden = !s.form;
  $("send").disabled = s.name === "sending" || s.name === "rate_limited";
  $("t5-login").hidden = !s.form;
  $("t5-unavailable").hidden = s.name !== "unavailable";
  $("t5-temporary").hidden = s.name !== "temporary";
  $("msg").textContent = s.wait && s.name === "temporary"
    ? `${s.message}。${s.wait}秒ほど待ってから再試行してください。`
    : s.message;
  const ref = $("auth-ref");
  ref.hidden = !s.requestId;
  ref.textContent = s.requestId ? `問い合わせ番号: ${s.requestId}` : "";
  $("auth-retry").hidden = s.name !== "temporary";
  $("auth-retry").disabled = !!s.wait;
  $("auth-reload").hidden = s.name !== "upgrade";
  $("auth-logout").hidden = !(s.name === "unavailable" || (s.name === "temporary" && api));
  $("auth-actions").hidden = s.form;
}

const machine = createAuthMachine({
  render,
  async loadConfig() {
    const res = await fetch("/config.json", { cache: "no-store" });
    const cfg = await res.json();
    if (!res.ok || !cfg.ok || !cfg.bffOrigin) throw new ApiError("temporary", { reason: "config" });
    return { ...cfg, emailRedirectTo: cfg.emailRedirectTo || window.location.origin + "/" };
  },
  createAuth(cfg) {
    showBootProgress("セッションを確認しています", 0.16);
    supabaseClient = createClient(cfg.supabaseUrl, cfg.supabasePublishableKey);
    supabaseClient.auth.onAuthStateChange((event) => {
      // コールバック内で Auth を呼ばないよう次のタスクに回す。
      if (event === "SIGNED_OUT") setTimeout(() => machine.signedOut(), 0);
      if (event === "SIGNED_IN") setTimeout(() => machine.signedIn(), 0);
    });
    return {
      getSession: readSession,
      signInWithOtp: (args) => supabaseClient.auth.signInWithOtp(args),
      async signOut() {
        api = null;
        const out = await supabaseClient.auth.signOut();
        if (out && out.error) await supabaseClient.auth.signOut({ scope: "local" });
      },
    };
  },
  checkSession(cfg) {
    api = createApi({ origin: cfg.bffOrigin, getToken: freshAccessToken });
    return api.session();
  },
  startApp: (cfg, body) => startApp({
    api, uid: body.uid, logout: () => machine.logout(), fatal: (err) => machine.fatal(err),
  }),
  stopApp,
});

$("form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const emailEl = $("email");
  machine.submit(String(emailEl && emailEl.value ? emailEl.value : "").trim());
});
$("auth-retry").addEventListener("click", () => machine.retry());
$("auth-reload").addEventListener("click", () => window.location.reload());
$("auth-logout").addEventListener("click", () => machine.logout());

export function boot() {
  return machine.start();
}
