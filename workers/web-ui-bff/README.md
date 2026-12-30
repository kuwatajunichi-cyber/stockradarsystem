# web-ui-bff

認証付きの BFF。契約は `docs/contracts/adr006_web.md`。

- テスト: `npm test`（依存の導入は不要）
- 配備は `.github/workflows/deploy_web.yml` から行う。`workers_dev` は true のままにする。
- CORS は `STATIC_ORIGIN` だけを許可する。
- secret: `SUPABASE_SECRET_KEY`、`SUPABASE_PUBLISHABLE_KEY`、`R2_READONLY_ACCESS_KEY_ID`、`R2_READONLY_SECRET_ACCESS_KEY`、`R2_BUCKET`。
- R2 の資格情報は BFF 専用の読み取り専用トークンにする。共用の `R2_ACCESS_KEY_ID` は読まない。
- `dev/fakes.js` はテストと開発用で、配備物には含まれない。
