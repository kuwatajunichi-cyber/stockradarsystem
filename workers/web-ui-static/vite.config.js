import fs from "node:fs";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import { HEADERS_MANIFEST, buildSecurityHeaders, renderHeadersFile } from "./build/security.js";
import security from "./security.config.js";

const here = (p) => fileURLToPath(new URL(p, import.meta.url));

function securityPlugin() {
  return {
    name: "security-headers",
    apply: "build",
    generateBundle() {
      const { vars } = JSON.parse(fs.readFileSync(here("./wrangler.jsonc"), "utf8"));
      const headers = buildSecurityHeaders({
        cspMode: process.env.WEB_CSP_MODE || security.cspMode,
        supabaseUrl: vars.SUPABASE_URL,
        bffOrigin: vars.BFF_ORIGIN,
        r2Origin: security.r2Origin,
      });
      this.emitFile({ type: "asset", fileName: "_headers", source: renderHeadersFile(headers) });
      this.emitFile({ type: "asset", fileName: HEADERS_MANIFEST.slice(1), source: JSON.stringify(headers) });
    },
  };
}

export default defineConfig({
  root: here("./ui"),
  publicDir: false,
  plugins: [securityPlugin()],
  build: {
    outDir: here("./dist"),
    emptyOutDir: true,
    // data: 埋め込みは font-src 'self' に反するため行わない。
    assetsInlineLimit: 0,
    modulePreload: { polyfill: false },
    chunkSizeWarningLimit: 1500,
    sourcemap: false,
  },
});
