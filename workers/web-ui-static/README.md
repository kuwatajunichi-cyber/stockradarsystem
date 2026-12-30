# web-ui-static

内部向けの静的 UI（Workers Static Assets）。契約は `docs/contracts/adr006_web.md`。

```
npm ci
npm test        # 単体テスト
npm run build   # ui/ から dist/ を生成（dist/ はコミットしない）
npm run dev     # 本物の BFF ハンドラと偽の Supabase / R2 で起動
npm run test:e2e
```

- 配備は `.github/workflows/deploy_web.yml` から行う。手元から直接配備しない。
- `workers_dev` は true のままにする。
- `SUPABASE_PUBLISHABLE_KEY` は Worker の secret。コミットしない。
- CSP の切替は `security.config.js` の `cspMode`、またはビルド時の `WEB_CSP_MODE`。
- E2E は Playwright の Chromium が無ければ導入済みの Edge / Chrome を使う。`PW_CHANNEL` で指定できる。
