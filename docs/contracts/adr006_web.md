# ADR-006 Web とセキュリティ

内部向け Web（静的 UI と BFF）の入出力、失敗時の挙動、配備手順（K8）の契約。
実装は `workers/web-ui-static/`、`workers/web-ui-bff/`、`workers/shared/`、`supabase/migrations/045`〜`047`、`.github/workflows/deploy_web.yml`。
`docs/contracts/web_ui_v1.md` と `docs/contracts/signed_url_capability.md` のうち、本書と食い違う部分は本書を優先する。

## 1. 構成

| 場所 | 役割 |
|---|---|
| `workers/shared/protocol.js` | プロトコル版、共通文言、上限、形式検査 |
| `workers/shared/prefs-ops.js` | 利用者設定の操作を適用する純粋関数。UI と BFF が共用 |
| `workers/web-ui-bff/src/` | 認証、日付一覧、署名 URL 発行、設定 API |
| `workers/web-ui-static/ui/` | 画面のソース。Vite が `dist/` に出力する。`dist/` はコミットしない |
| `workers/web-ui-static/src/` | `/config.json`、`/version.json`、`/csp-report` |
| `workers/web-ui-static/deploy/` | 配備、確認、切戻し |
| `workers/web-ui-static/dev/`、`workers/web-ui-bff/dev/` | 開発・試験用。配備物に含めない |

`prototypes/web-ui-webawesome/` は凍結し、本番ソースとの同期は行わない。

## 2. BFF

### 2.1 共通

- `/version.json` と OPTIONS 以外は `Authorization: Bearer <JWT>` が必須。JWT は ES256 のみ受け付け、`iss`、`aud`、`exp`、`nbf`、`sub` を検査する。
- `entitlements` が `proven` かつ `operator` または `internal_beta` の利用者だけを通す。
- CORS は `STATIC_ORIGIN` と完全一致する origin だけを許可する。
- 本文は JSON オブジェクトで 128 KiB まで。
- 成功は `{ok: true, ..., request_id}`、失敗は `{ok: false, copy, message?, reason_code?, request_id}`。`request_id` はサーバーが毎回発行する。
- 設定が不正なら `/version.json` を含めて 503 を返す。

| 状態 | copy | 意味 | 画面の扱い |
|---|---|---|---|
| 400 | temporary | 入力不正 | 設定の操作は破棄して通知 |
| 401 | login | 未認証、JWT 不正 | トークンを 1 回更新し、だめならログインへ |
| 403 | unavailable | 権限なし、座標不正 | 利用不可 |
| 404 | temporary | 経路なし、未確定の日付 | 一時エラー |
| 409 | temporary | 発行拒否、設定の競合が解消しない | 一時エラー |
| 413 | temporary | 本文または設定が大きすぎる | 設定の操作は破棄して通知 |
| 428 | upgrade | `client_upgrade_required` | 再読み込みを促す |
| 429 | temporary | `rate_limited`、`quota_exceeded`。`retry_after_seconds` 付き | 一時エラー |
| 503 | temporary | 依存先の障害、設定不正、想定外の例外 | 一時エラー |

### 2.2 経路

| 経路 | 入力 | 出力 |
|---|---|---|
| `POST /v1/session` | なし | `uid`, `role`, `status`, `min_client_protocol` |
| `GET /v1/dates` | `?before=YYYY-MM-DD&include=YYYY-MM-DD`（任意） | `dates`, `default`, `commits[{trade_date, benchmark, committed_at_utc, version}]`, `next_before`, `min_client_protocol` |
| `POST /v1/mint` | `{as_of, benchmark, protocol}` | `grant_id`, `expires_at_utc`, `signed_url`, `committed_at_utc`, `version`, `sha256`, `size_bytes` |
| `GET /v1/preferences` | なし | `schema_version`, `revision`, `bag`, `legacy_notice` |
| `POST /v1/preferences/ops` | `{op_batch_id, base_revision, ops, protocol}` | `schema_version`, `revision`, `bag`, `dropped[{index, op, reason}]`, `replayed` |
| `PATCH /v1/preferences` | `{bag}`（旧方式） | 同上 |
| `POST /v1/preferences/ack` | `{id}` | `acknowledged` |
| `GET /version.json` | なし（認証不要） | `worker`, `version_id`, `commit`, `timestamp` |

### 2.3 プロトコル版

- 現行は `CLIENT_PROTOCOL = 2`。`protocol` を送らない要求は 1 とみなす。
- `MIN_CLIENT_PROTOCOL`（2 以上）未満の `POST /v1/mint` と `POST /v1/preferences/ops` は 428。
- 画面は `min_client_protocol` が自分より大きいとき、または未知のバンドル形式を受け取ったとき、再読み込みを促す。
- 非互換の変更では、先に新しい画面を配り、その後 `MIN_CLIENT_PROTOCOL` を上げる。

### 2.4 日付一覧

- 有効な指標セットの `committed` なバンドルを新しい順に 250 日ずつ返す。続きは `next_before` を `before` に渡す。
- `include` の日付がページ外なら、その日の `commits` を加える。
- `version` は行 ID、ハッシュ、確定時刻から作る不透明な値。同じ日付の再生成でも変わる。
- 画面は起動時に最大 40 ページを読み、超えた分は省いたことを表示する。

### 2.5 署名 URL の発行

- 対象は要求された日付と比較指数の `committed` 行だけ。要求に含まれるキー、操作、有効期間は無視する。有効期間は 300 秒。
- 期待キー `derived-web-asof/metric-set=<id>/benchmark=<b>/as-of=<d>/generation=<g>/bundle-sha256=<h>.json.gz` と完全一致しなければ `prefix_rejected`。
- 台帳の `byte_sha256` と `size_bytes`、R2 のメタデータ `byte_sha256` と長さは必須。欠落・不一致は `checksum_mismatch`。
- R2 には HEAD と GET の署名だけを行う。資格情報は専用の読取専用 `R2_READONLY_ACCESS_KEY_ID` / `R2_READONLY_SECRET_ACCESS_KEY` のみを読む。
- `WEB_R2_PREFIX` は `stock-radar-system` 固定。`R2_PUBLIC_BUCKET` が偽でなければ拒否する。
- 発行と拒否は `record_download_grant` で `download_grants` に記録する。記録できなければ URL を返さない。
- 同じ要求を繰り返すと、そのたびに新しい URL と記録ができる。

### 2.6 回数制限と鍵キャッシュ

| 制限 | 単位 | 上限 |
|---|---|---|
| `API_RATE_LIMITER` | 利用者 | 240 回/分 |
| `MINT_RATE_LIMITER` | 利用者 | 30 回/分 |
| `MINT_DAILY_LIMIT` | 利用者 | 直近 24 時間で 500 件（拒否記録を含む）。超過時は行を増やさない |

JWKS は 10 分保持する。未知の `kid` による再取得は 1 分に 1 回まで。取得失敗は 503。

### 2.7 ログ

1 要求につき JSON 1 行。項目は `event`（`bff_request`）、`request_id`、`route`、`status`、`duration_ms`、`dep`、`dep_status`、`error`、`reason`、`version_id`、`commit`。
トークン、URL、利用者 ID、メールアドレス、本文は出さない。

## 3. 利用者設定

### 3.1 操作

| op | 引数 | 再適用時 |
|---|---|---|
| `fav.add` / `fav.remove` | `list_id`, `code` | 変化なし |
| `list.create` | `list_id`, `name`, `hue`, `codes?` | 同じ ID があれば変化なし |
| `list.rename` | `list_id`, `name` | 後勝ち |
| `list.delete` | `list_id` | 無ければ変化なし。最後の 1 つは消せない |
| `list.reorder` | `ids` | 指定外のリストは末尾に残す |
| `set` | `key`, `value` | 後勝ち。`bench`, `excludeAllRsNeg`, `sort`, `columns`, `favFilter`, `colFilters`, `tabSettings` |

- 形式不正は 400（`ops_invalid` / `op_invalid`）で、全体を適用しない。
- 状態の都合で適用できない操作は `dropped` に理由（`list_missing`, `too_many_codes`, `too_many_memberships`, `too_many_lists`, `last_list`）を入れ、残りを適用する。
- 上限: リスト 12、名前 20 文字、1 リスト 500 銘柄、合計 1500、全体 64 KiB、1 回 100 操作。
- `favorites.codes` は DB が各リストの和集合から作る。未知のキーは保持する。

### 3.2 確定

1. BFF が `get_user_preferences(p_user_id, p_op_batch_id)` を読む。同じ `op_batch_id` が確定済みなら当時の結果を `replayed: true` で返す。
2. 最新の内容に操作を適用し、`commit_user_preferences(p_user_id, p_expected_revision, p_op_batch_id, p_new_bag, p_writer, p_dropped)` で確定する。
3. `conflict` なら読み直して最大 3 回やり直す。解消しなければ 409 `prefs_conflict`。

RPC の結果は `applied` / `conflict` / `client_upgrade_required` / `too_large` / `invalid`。引数自体の不正は例外（22023）。
`base_revision` は形式だけを検査する。操作は常に最新の内容へ適用する。

- `user_preferences` への書込みはこの RPC だけ。`service_role` の直接書込み権限は外す。
- `user_preferences_history` に変更前（`prev_bag`）と変更後（`result_bag`）を利用者ごとに 200 件残す。冪等性はこの範囲で保証する。
- 復元は管理者が履歴の `prev_bag` を `commit_user_preferences` に渡して行う。

### 3.3 旧方式（PATCH）

- `favorites.lists` が空または欠落した `favorites` は 400 `favorites_lists_empty`。
- 新方式の書込みがまだない利用者は、名前空間単位で併合して同じ RPC で確定する。
- 新方式の書込み後は 428 を返し、内容を `legacy_rejected` として履歴に残す（直前と同じ内容は重ねない）。
- 新画面は `legacy_notice` を表示し、確認後に `POST /v1/preferences/ack` を送る。
- ログで `PATCH /v1/preferences` が 30 日間観測されなくなったら、この経路を削除する。

### 3.4 画面側

- 状態は `unloaded → loading → ready | error`。`ready` 以外では操作を受け付けない。
- 表示は確定済みの内容に送信中と未送信の操作を重ねたもの。送信は 1 件ずつ。
- 一時的な失敗は 1、3、10、30 秒（以後 30 秒）間隔で同じ `op_batch_id` のまま再送し、失敗を表示する。
- 400 / 413 は破棄して元に戻し、通知する。
- タブ復帰時と定期確認時に版を確かめ、他のタブの変更を取り込む。
- 未送信の操作はブラウザに保存しない。残ったまま閉じようとすると確認を出す。

## 4. 画面の状態

### 4.1 認証

`workers/web-ui-static/ui/lib/auth-machine.js` の `TRANSITIONS` にない遷移は例外にする。

`booting → signed_out ⇄ sending → sent | rate_limited`、`booting → checking → loading → ready`。
失敗時は `temporary`（再試行）、`unavailable`（ログアウト）、`upgrade`（再読み込み）。

- `signInWithOtp` は常に `shouldCreateUser: false`。未登録のアドレスにも登録済みと同じ案内を出す。
- 送信制限時は待ち時間の間、再送を止める。
- Supabase 側の新規登録無効化（`disable_signup`）は運用作業で行い、保守確認（`stockradar.ops.checks`）が監視する。

### 4.2 読み込み

`idle → loading → ready | error`。

- 新しい要求は前の要求を中断し、最新の要求の結果だけを採用する。
- 受信したバイト列の SHA-256 を `sha256` と照合してから復号する。8 MiB を超えるものは拒否する。
- バンドル内の `as_of` と `benchmark` が要求と違えば失敗にする。
- 選択と表示は成功時に同時に確定する。失敗時は元の表示を保ち、再試行を出す。
- 従来形式と `columnar_v1` の両方を読む。

### 4.3 鮮度

- タブ復帰、`pageshow`、オンライン復帰で確認する（最短間隔 1 分）。
- 定期確認は平日 16〜22 時 JST が 5 分、それ以外が 30 分。非表示のタブでは行わない。
- 表示中の日付の `version` の変化と、より新しい日付を通知する。利用者が操作するまで切り替えない。
- 2 回続けて失敗したら最終確認時刻を表示する。

### 4.4 バンドルの追加項目

| 項目 | 表示 |
|---|---|
| 行 `event_status` | `found` は候補、`none` は材料不明、`unavailable` は取得失敗、`not_collected` は対象行だけ未収集、`not_target` は空。無い旧バンドルは文言で判定 |
| `market_context` | `surge` が真のとき `note`（無ければ既定文）を表示 |
| `event_coverage` | `partial` / `truncated` / `blocked` / `failed` と未知の値を欠けとして表示。全提供元が `disabled` なら未収集と表示 |

## 5. 外部リンクと CSP

- ホスト方針の正本は `config/link_policy.json`。Python は `stockradar.core.links.safe_url`、JS は `ui/lib/links.js` が同じファイルを読み、`tests/fixtures/adr006/web/link_cases.json` で判定を揃える。
- `https`、登録済みホストとの完全一致、認証情報とポートなしのものだけを通す。拒否した URL は文字列として表示し、件数をコンソールと `#app-root` の `data-rejected-links` に残す。
- `href` と `src` の代入は `links.js` だけが行う。PDF と `new_tab` のホストは `rel="noopener"` の別タブで開く。
- supabase-js と Web Awesome は版を固定して同梱する。外部 CDN は使わない。
- CSP は既定で強制する。`security.config.js` の `cspMode`、またはビルド時の `WEB_CSP_MODE` で `report-only` に切り替えられる。
- `script-src 'self'`。`connect-src` は Supabase、BFF、R2 と `data:`（アイコン取得）。`frame-src` は `embed` のホストだけ。属性のスタイルに限り `style-src-attr 'unsafe-inline'` を許す。
- ビルドが `_headers` と `security-headers.json` を生成し、Worker の応答にも同じヘッダーを付ける。定義が無ければ 503。
- `POST /csp-report` は 8 KiB まで受け付け、クエリを除いた URL を `csp_violation` として記録する。成功 204、不正 400、超過 413。

## 6. DB

| migration | 内容 |
|---|---|
| `045_user_preferences_cas.sql` | `revision`、`ops_protocol_since`、履歴表、設定 RPC |
| `046_download_grants_quota.sql` | `record_download_grant(p_grant, p_daily_limit)` → `recorded` / `quota_exceeded` |
| `047_web_asof_key_check.sql` | `derived_object_web_asof_key_check`。形式は常に、ハッシュ一致は値があるとき、ハッシュ必須は `committed` のとき |

関数は `SECURITY DEFINER` で `service_role` だけが実行できる。RLS を有効にし、利用者向けポリシーは置かない。
`derived_object_index.status` の値域は変更しない。

## 7. 配備

`.github/workflows/deploy_web.yml` から行う。Actions はコミット SHA、wrangler は lockfile で固定する。

- 起動: `workflow_dispatch`、または main への push（リポジトリ変数 `WEB_DEPLOY_ENABLED` が `true` のときだけ）。main 以外では動かない。
- `verify` ジョブが単体テスト、ビルド、E2E、dry-run を行う。資格情報は `deploy` ジョブ（environment `web-production`）だけが持つ。
- 順序は BFF → 静的 UI。コミット SHA を Worker の版タグに付け、`/version.json` で照合する。
- 配備後の確認: 版とコミットの一致、BFF の未認証 401 と CORS、画面・スクリプト・ヘッダー・`/config.json`。
- 失敗したら触れた Worker を逆順に直前の版へ戻す。
- `action=drill` は確認成功後に切戻しまで行う。`action=rollback` は指定した版、未指定なら直前の別の版へ戻す。

| 終了コード | status | 意味 |
|---|---|---|
| 0 | `deployed` / `drill_passed` / `rolled_back`（手動） | 成功 |
| 2 | `preflight_failed` | 事前検査で停止。配備していない |
| 3 | `rolled_back` | 配備または確認に失敗し、元に戻した |
| 4 | `rollback_failed` | 切戻しに失敗。手動対応が必要 |

結果は `deploy-report.json` として 90 日保持する。同じコミットの再実行は新しい Worker 版を作る。

### 7.1 必要な設定

| 置き場 | 名前 |
|---|---|
| GitHub（`web-production`） | `CLOUDFLARE_API_TOKEN`、`CLOUDFLARE_ACCOUNT_ID` |
| GitHub リポジトリ変数 | `WEB_DEPLOY_ENABLED` |
| Worker `web-ui-bff` の secret | `SUPABASE_SECRET_KEY`、`SUPABASE_PUBLISHABLE_KEY`、`R2_READONLY_ACCESS_KEY_ID`、`R2_READONLY_SECRET_ACCESS_KEY`、`R2_BUCKET` |
| Worker `web-ui-static` の secret | `SUPABASE_PUBLISHABLE_KEY` |

### 7.2 初回の切替

1. 読取専用の R2 トークンを発行し、GET と HEAD が通り PUT と DELETE が拒否されることを確かめて、BFF の secret に登録する。
2. migration 045〜047 を適用する。この時点から旧 BFF の設定保存は失敗するため、続けて次へ進む。
3. `workflow_dispatch` で配備する。開いたままの旧画面は、データ取得が 428 になるので再読み込みが必要。
4. `columnar_v1` のバンドル（`config/feature_flags.yaml` の `bundle_columnar_encoding`）は配備後に書き始める。旧画面は読めないため、パイプラインを先に動かす場合はこのフラグを偽にしておく。
5. 動作を確認してから `WEB_DEPLOY_ENABLED=true` にする。

切替前の版へ戻す場合は、`GRANT INSERT, UPDATE ON public.user_preferences TO service_role` を実行し、バンドルを従来形式に戻す。追加した列、表、関数は残してよい。

## 8. 検証

| 対象 | コマンド |
|---|---|
| BFF 単体 | `npm test --prefix workers/web-ui-bff` |
| UI 単体 | `npm test --prefix workers/web-ui-static` |
| ビルド | `npm run build --prefix workers/web-ui-static` |
| E2E | `npm run test:e2e --prefix workers/web-ui-static` |
| 契約 | `python -m pytest tests/adr006/test_web_contract.py tests/adr006/test_web_deploy.py` |
| DB | `STOCKRADAR_TEST_PG_DSN` を設定して `python -m pytest tests/postgres/test_web_prefs.py` |

UI の試験には Node 24 を使う。E2E は全件で外部通信を遮断し、CSP 違反と未捕捉例外が 0 件であることを確かめる。
DB の RPC は `tests/fixtures/adr006/web/prefs_rpc_cases.json` を実 Postgres と Fake の両方で実行する。
