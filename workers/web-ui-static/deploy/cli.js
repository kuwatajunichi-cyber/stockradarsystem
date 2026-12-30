// node deploy/cli.js <deploy|drill|rollback|dry-run> --commit <sha> --report <file> [--bff-version id] [--static-version id]
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { EXIT, manualRollback, release } from "./release.js";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const workersDir = path.dirname(root);
const wranglerBin = path.join(root, "node_modules", "wrangler", "bin", "wrangler.js");
const ORDER = ["web-ui-bff", "web-ui-static"];
const configPath = (w) => path.join(workersDir, w, "wrangler.jsonc");
const config = (w) => JSON.parse(fs.readFileSync(configPath(w), "utf8"));

function wrangler(worker, args, { quiet = false, env = {} } = {}) {
  const r = spawnSync(process.execPath, [wranglerBin, ...args, "--config", configPath(worker)], {
    cwd: path.join(workersDir, worker),
    encoding: "utf8",
    env: { ...process.env, CI: "true", WRANGLER_SEND_METRICS: "false", ...env },
    stdio: ["ignore", quiet ? "pipe" : "inherit", "inherit"],
    timeout: 10 * 60 * 1000,
  });
  if (r.status !== 0) throw new Error(`${worker}: wrangler ${args[0]} failed (${r.status ?? r.error?.code})`);
  return r.stdout || "";
}

const stable = (d) => (d && Array.isArray(d.versions) ? (d.versions.find((v) => v.percentage === 100) || {}).version_id : null);

function withTemp(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "web-deploy-"));
  try { return fn(dir); } finally { fs.rmSync(dir, { recursive: true, force: true }); }
}

export const platform = {
  secrets: (w) => JSON.parse(wrangler(w, ["secret", "list", "--format", "json"], { quiet: true })).map((s) => s.name),
  current(w) {
    const id = stable(JSON.parse(wrangler(w, ["deployments", "status", "--json"], { quiet: true })));
    if (!id) throw new Error(`${w}: no single active version`);
    return id;
  },
  history: (w) => JSON.parse(wrangler(w, ["deployments", "list", "--json"], { quiet: true }))
    .sort((a, b) => String(b.created_on).localeCompare(String(a.created_on))).map(stable).filter(Boolean),
  dryRun: (w) => withTemp((dir) => { wrangler(w, ["deploy", "--dry-run", "--outdir", dir]); }),
  deploy: (w, { tag, message }) => withTemp((dir) => {
    const out = path.join(dir, "out.ndjson");
    wrangler(w, ["deploy", "--strict", "--tag", tag, "--message", message], { env: { WRANGLER_OUTPUT_FILE_PATH: out } });
    const lines = fs.existsSync(out) ? fs.readFileSync(out, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : [];
    const hit = lines.find((l) => l.type === "deploy");
    return (hit && hit.version_id) || null;
  }),
  rollback: (w, id, message) => { wrangler(w, ["rollback", id, "--message", message, "--yes"]); },
};

async function http(url, init = {}) {
  const res = await fetch(url, {
    ...init, redirect: "manual", signal: AbortSignal.timeout(15000),
    headers: { "user-agent": "StockRadarDeployCheck", "cache-control": "no-cache", ...(init.headers || {}) },
  });
  return { status: res.status, headers: Object.fromEntries(res.headers), text: await res.text() };
}

async function main() {
  const { positionals, values } = parseArgs({
    allowPositionals: true,
    options: { commit: { type: "string" }, report: { type: "string" }, "run-url": { type: "string" },
      "bff-version": { type: "string" }, "static-version": { type: "string" } },
  });
  const action = positionals[0];
  if (!["deploy", "drill", "rollback", "dry-run"].includes(action)) {
    console.error("usage: cli.js <deploy|drill|rollback|dry-run>");
    return EXIT.preflight;
  }
  const manifest = path.join(root, "dist", "security-headers.json");
  if (action !== "rollback" && !fs.existsSync(manifest)) {
    console.error("dist/ is missing. Run `npm run build` first.");
    return EXIT.preflight;
  }
  if (action === "dry-run") {
    for (const w of ORDER) platform.dryRun(w);
    return EXIT.ok;
  }
  const missing = ["CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"].filter((k) => !process.env[k]);
  if (missing.length) {
    console.error("missing: " + missing.join(", "));
    return EXIT.preflight;
  }
  const workers = ORDER.map((name) => ({ name, secrets: config(name).secrets.required }));
  const runUrl = values["run-url"] || null;
  const opts = { log: (m) => console.log(m) };
  let out;
  if (action === "rollback") {
    const targets = {};
    if (values["bff-version"]) targets["web-ui-bff"] = values["bff-version"];
    if (values["static-version"]) targets["web-ui-static"] = values["static-version"];
    out = await manualRollback({ platform, workers, targets, runUrl }, opts);
  } else {
    const origins = { "web-ui-bff": config("web-ui-static").vars.BFF_ORIGIN, "web-ui-static": config("web-ui-bff").vars.STATIC_ORIGIN };
    out = await release({
      platform, http, origins, workers, commit: values.commit, runUrl,
      headers: JSON.parse(fs.readFileSync(manifest, "utf8")), drill: action === "drill",
    }, opts);
  }
  const text = JSON.stringify(out.report, null, 2) + "\n";
  if (values.report) fs.writeFileSync(values.report, text);
  console.log(text);
  return out.code;
}

process.exitCode = await main();
