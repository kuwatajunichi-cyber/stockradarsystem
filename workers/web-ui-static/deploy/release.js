// BFF と静的 UI の配備・確認・切戻し。外部とのやり取りは ports に閉じる。
// ports.platform: { secrets(w), current(w), history(w), dryRun(w), deploy(w, {tag, message}), rollback(w, id, message) }
// ports.http(url, init) -> { status, headers: {lowercase}, text }

export const EXIT = Object.freeze({ ok: 0, preflight: 2, rolledBack: 3, rollbackFailed: 4 });
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

class CheckError extends Error {}
const ensure = (cond, what) => { if (!cond) throw new CheckError(what); };
const reason = (err) => String((err && err.message) || err).slice(0, 300);

function parse(res) {
  try { return JSON.parse(res.text) || {}; } catch { return {}; }
}

/** 配備後の確認。戻り値は実測値。 */
export async function smoke(worker, { http, origins, expect }) {
  const origin = origins[worker];
  const v = await http(origin + "/version.json");
  const body = parse(v);
  ensure(v.status === 200 && body.ok === true, `${worker}: /version.json status ${v.status}`);
  ensure(body.worker === worker, `${worker}: unexpected worker`);
  ensure(body.commit === expect.commit, `${worker}: commit mismatch`);
  ensure(body.version_id === expect.versionId, `${worker}: version mismatch`);
  const out = { version_id: body.version_id, commit: body.commit };
  if (worker === "web-ui-bff") {
    const s = await http(origin + "/v1/session", { method: "POST", headers: { "content-type": "application/json" } });
    ensure(s.status === 401, `${worker}: unauthenticated session status ${s.status}`);
    const pre = await http(origin + "/v1/session", {
      method: "OPTIONS",
      headers: { origin: origins["web-ui-static"], "access-control-request-method": "POST" },
    });
    ensure(pre.status === 204 && pre.headers["access-control-allow-origin"] === origins["web-ui-static"], `${worker}: CORS preflight`);
    return { ...out, unauthenticated_status: s.status, preflight_status: pre.status };
  }
  const page = await http(origin + "/");
  ensure(page.status === 200 && page.text.includes('id="login-shell"'), `${worker}: page status ${page.status}`);
  for (const [k, val] of Object.entries(expect.headers)) {
    ensure(page.headers[k.toLowerCase()] === val, `${worker}: header ${k} mismatch`);
  }
  const asset = /src="(\/assets\/[^"]+\.js)"/.exec(page.text);
  ensure(asset, `${worker}: script asset missing`);
  const js = await http(origin + asset[1]);
  ensure(js.status === 200 && /javascript/.test(js.headers["content-type"] || ""), `${worker}: asset status ${js.status}`);
  const cfg = await http(origin + "/config.json");
  const c = parse(cfg);
  ensure(cfg.status === 200 && c.ok === true && c.bffOrigin === origins["web-ui-bff"], `${worker}: /config.json status ${cfg.status}`);
  return { ...out, page_status: page.status, asset_status: js.status, config_status: cfg.status };
}

async function retry(fn, { attempts, sleep, delayMs }) {
  let last;
  for (let i = 0; i < attempts; i++) {
    if (i) await sleep(delayMs);
    try { return await fn(); } catch (err) { last = err; }
  }
  throw last;
}

async function rollbackOne(platform, worker, target, message, opts) {
  if ((await platform.current(worker)) !== target) await platform.rollback(worker, target, message.slice(0, 120));
  await retry(async () => ensure((await platform.current(worker)) === target, `${worker}: rollback not active`), opts);
}

function options(o = {}) {
  return { attempts: 12, delayMs: 5000, sleep: (ms) => new Promise((r) => setTimeout(r, ms)), now: () => new Date(), log: () => {}, ...o };
}

/**
 * workers: [{ name, secrets }] 配備順。
 * drill: 確認が通った後にわざと失敗させ、切戻しを確かめる。
 */
export async function release({ platform, http, origins, workers, commit, runUrl, headers, drill = false }, o) {
  const opts = options(o);
  const report = {
    kind: drill ? "web_drill" : "web_deploy", commit, run_url: runUrl, recorded_at_utc: opts.now().toISOString(),
    status: null, summary: null, deployments: {},
  };
  const done = (result, code, error = null) => {
    Object.assign(report, { status: result, summary: error });
    opts.log(`${report.kind}: ${result}${error ? " (" + error + ")" : ""}`);
    return { code, report };
  };

  try {
    ensure(/^[0-9a-f]{40}$/.test(commit || ""), "commit must be a 40-char SHA");
    for (const w of workers) {
      const have = new Set(await platform.secrets(w.name));
      const missing = w.secrets.filter((s) => !have.has(s));
      ensure(!missing.length, `${w.name}: missing secrets ${missing.join(",")}`);
      await platform.dryRun(w.name);
      report.deployments[w.name] = { previous: await platform.current(w.name), deployed: null, checks: null, rolled_back: null };
    }
  } catch (err) {
    return done("preflight_failed", EXIT.preflight, reason(err));
  }

  const touched = [];
  let failure = null;
  try {
    for (const { name } of workers) {
      const rec = report.deployments[name];
      touched.push(name);
      opts.log(`deploy ${name}`);
      rec.deployed = await platform.deploy(name, { tag: commit, message: `${commit} ${runUrl || ""}`.trim() });
      ensure(rec.deployed, `${name}: deployed version unknown`);
      rec.checks = await retry(() => smoke(name, { http, origins, expect: { commit, versionId: rec.deployed, headers } }), opts);
    }
  } catch (err) {
    failure = reason(err);
  }
  if (!failure && !drill) return done("deployed", EXIT.ok);

  const errors = [];
  for (const name of touched.reverse()) {
    const rec = report.deployments[name];
    try {
      await rollbackOne(platform, name, rec.previous, `${drill ? "drill" : "auto rollback"} ${commit}`, opts);
      rec.rolled_back = true;
    } catch (err) {
      rec.rolled_back = false;
      errors.push(reason(err));
    }
  }
  if (errors.length) return done("rollback_failed", EXIT.rollbackFailed, [failure, ...errors].filter(Boolean).join("; "));
  return failure ? done("rolled_back", EXIT.rolledBack, failure) : done("drill_passed", EXIT.ok);
}

/** 手動の切戻し。targets に無い Worker は直前の別の版へ戻す。 */
export async function manualRollback({ platform, workers, targets = {}, runUrl }, o) {
  const opts = options(o);
  const report = { kind: "web_rollback", run_url: runUrl, recorded_at_utc: opts.now().toISOString(), status: null, summary: null, deployments: {} };
  const done = (result, code, error = null) => {
    Object.assign(report, { status: result, summary: error });
    opts.log(`rollback: ${result}${error ? " (" + error + ")" : ""}`);
    return { code, report };
  };
  try {
    for (const [name, id] of Object.entries(targets)) {
      ensure(workers.some((w) => w.name === name), `unknown worker ${name}`);
      ensure(UUID.test(id), `${name}: invalid version id`);
    }
    for (const { name } of workers) {
      const cur = await platform.current(name);
      const target = targets[name] || (await platform.history(name)).find((id) => id !== cur);
      ensure(target, `${name}: no previous version`);
      report.deployments[name] = { from: cur, to: target, rolled_back: null };
    }
  } catch (err) {
    return done("preflight_failed", EXIT.preflight, reason(err));
  }
  for (const { name } of [...workers].reverse()) {
    const rec = report.deployments[name];
    try {
      await rollbackOne(platform, name, rec.to, `manual rollback ${runUrl || ""}`.trim(), opts);
      rec.rolled_back = true;
    } catch (err) {
      rec.rolled_back = false;
      return done("rollback_failed", EXIT.rollbackFailed, reason(err));
    }
  }
  return done("rolled_back", EXIT.ok);
}
