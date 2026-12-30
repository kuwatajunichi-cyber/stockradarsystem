# Issue #93 ロードマップ（正本）

GitHub Issue: [#93](https://github.com/kuwatajunichi-cyber/stockradarsystem/issues/93)

**改訂日:** 2026-12-31
**SSOT:** 詳細正本。Issue #93 本文は要約 + リンク。

設計根拠: [ADR-003](../adr/adr-003-r2-supabase-control-blob-split.md)、[ADR-004](../adr/adr-004-derived-indicators-warm-cache.md)。隣接 Adopted（live_gate closed）: [ADR-005](../adr/adr-005-monthly-new-core-backfill.md)

## フェーズ状態

| Phase | テーマ | 状態 |
|-------|--------|------|
| 0-2c | 契約 / Cron / R2 artifact bus | 完了 |
| 3c | warm cache + Supabase | **gate CLOSED** (2026-07-10) |
| 4 | 月次 + publish + runs + Cron | **gate CLOSED** (2026-07-22) |
| 4.5 | 派生指標時系列基盤 | **PR-45-1..4 merged・rollout 4.5c・Path B active・live_gate closed (user-authorized waiver 2026-08-29)・capacity_gate closed** |
| 5 | entitlements + observability | **in_progress（A/B live closed。020/022-024 本番 apply 済。v1.1 CAS 済。Web 束 2026-10-02 を新 UUID で再 commit。writer ゲートオン。web-ui-static 74731125 / web-ui-bff 38f19b12 deploy。U-6 人確認待ち。pr-5c/pr-5d pending。C/D/E pending）** |

Phase 3c gate CLOSED（runbook 記録済）。Issue #93 は Phase 5 が残るため **OPEN** 維持。Phase 4.5 gate は CLOSED（soak は waiver。連続 3 営業日達成とは書かない）。ADR-005 `live_gate_005` は CLOSED（2026-09-01）。

## Phase 4 後監査と是正順序（2026-07-15）

詳細: [issue_93_post_phase4_audit.md](issue_93_post_phase4_audit.md)

| 優先度 | タイミング | 内容 |
|--------|------------|------|
| **P0** | **即時・Phase 4.5 前** | **gate CLOSED** (2026-07-16): Supabase 6表の RLS / table privilege、`SECURITY DEFINER` RPC の匿名実行権限を hardening |
| **P1** | **Phase 4.5 着手ゲート** |**gate CLOSED** (2026-07-17): terminal semantics、GHA/Supabase 結論一致、stale `running`、publish mismatch fail-fast|
| **P2** | Phase 4.5 と同時 | bus CLI Fake test、daily publish/finalize 契約、storage mypy、migration baseline（**形式ゲートなし・残債。Phase 5 着手ブロッカーではない**） |
| **P3** | Phase 5 | Auth/entitlement に基づく細粒度 RLS、API、heartbeat、distribution |

P0 は現在の匿名変更可能性を遮断する防御であり、Phase 5 の利用者別認可とは分離する。P0 gate CLOSED（2026-07-16）。P1 gate CLOSED（2026-07-17）。preflight 5/5 closed。rollout 4.5c。Path B 13209d23 は 2026-08-22 に CAS で active。placeholder 11111111 は retired。live_gate_45c は 2026-08-29 の user-authorized waiver で closed（連続 soak 達成とは書かない。8/26 Cron miss）。capacity_gate は Path B v2 safety 1.20 で closed。Phase 4.5 gate CLOSED。

## Phase 4（2026-07-08 決定: 単体フェーズ）

In: monthly_snapshots, daily/patch 月次解決切替, publish_status, runs lifecycle, monthly Cron, cache-jpx-url。  
Out: 派生 cache(4.5), auth(5), published/統一(5), cleanup Cron(5+)。  
詳細: [phase4_cutover.md](phase4_cutover.md)  
ゲート証拠: [phase4_gate_status.yaml](phase4_gate_status.yaml)

## Phase 4.5（派生指標時系列基盤）

詳細:

- 設計判断: [ADR-004](../adr/adr-004-derived-indicators-warm-cache.md)
- 推進判定・リスク: 本節および [Phase 4 post-audit](issue_93_post_phase4_audit.md)

採用方針:

- R2 に immutable daily Parquet と銘柄×年 JSON gzip を保持する。
- Supabase Free には metric definition / version / active set / object metadata / 最新断面だけを保持する。
- 指標追加・変更・削除は immutable metric version と metric set lifecycle で扱う。
- 無料段階は内部・少数利用に限定し、容量・MAU・SLO gate で有料構成へ移行する。
- normal / replay / backfill / reconcile を分離し、active 切替は CAS とする。

現時点の preflight blocker（**5/5 closed**, PR #134 + #135）:

1. ~~Layer 1 5年保持・backfill 実現性~~ → closed（PoC eligible + layer1_r2 見積）
2. ~~put-fixed 誤 cache key~~ → closed
3. ~~metric registry DDL 契約~~ → closed（本番 004/005 apply 2026-08-12）
4. ~~Supabase / R2 budget fixture~~ → closed（CI + Postgres 実測；full-scale R2 extrapolation は warn 超過 → 有料移行 gate 要検討）
5. ~~Phase 4.5 gate SSOT~~ → closed

**次ゲート:** Phase 5。ADR-005 **live_gate_005 CLOSED**（9/1 drain + capacity remeasure PASS。証拠 `adr005_live_gate_sept1_drain_20260901.json` / `adr005_capacity_remeasure_20260901.json`）。Phase 4.5 live_gate_45c は waiver closed。詳細: [adr005_gate_status.yaml](adr005_gate_status.yaml)。

推奨 rollout:

1. **4.5-0 contract / feasibility:** gate SSOT、budget contract、`put-fixed` defect、5年 backfill PoC。Secrets-free、本番 I/O なし。
2. **4.5-1 pure metrics:** metric canonicalization、RS75 / Perfect Order 等を small PR 化、serial / parallel equivalence。
3. **4.5-2 snapshot shadow:** R2 shadow prefix、manifest / logical digest。active pointer なし。
4. **4.5-3 registry / series shadow:** DDL、RLS、service-role-only RPC、active CAS、series / latest projection。
5. **4.5-4 required / cutover:** backfill 比較、active CAS、budget monitoring、normal / replay / reconcile live 証拠、3営業日 soak。

Phase 4.5 gate は CLOSED（user-authorized waiver 2026-08-29）。連続 3 営業日 Path B soak 達成とは書かない（8/26 Cron miss）。Path B は active。

## ADR-005（Monthly new-Core backfill、Adopted / live_gate closed）

[ADR-005](../adr/adr-005-monthly-new-core-backfill.md) は、月次で Core に昇格した銘柄の OHLCV と active Web series を非同期補完する設計契約である。**Adopted（2026-08-29）。** Phase 4.5 gate は closed。実装ゲート SSOT は [adr005_gate_status.yaml](adr005_gate_status.yaml)（`overall_status: closed`、`pr_gates` merged via [PR #159](https://github.com/kuwatajunichi-cyber/stockradarsystem/pull/159)、`live_gate_005` closed）。

## ADR-006（パイプラインの再構築）

[ADR-006](../adr/adr-006-pipeline-rebuild.md) は、2026 年 12 月の調査で見つかった問題に対し、価格保存、計算、保存管理、起動、外部取得、銘柄選定、検証、Web を作り直す。ADR-005 の月次補完は廃止する。状態: **マージ済み・切替中（live gate 未達）**。正本は [adr006_gate_status.yaml](adr006_gate_status.yaml)、手順は [adr006_cutover.md](adr006_cutover.md)。残作業の日程は同手順の「作業日程」（大発会 2027-01-04 に合わせて 2026-12-30 に改訂）による。Phase 5 の各ゲートの状態は変えない。

## Phase 5（entitlements / Web API / observability）

ゲート正本: [phase5_gate_status.yaml](phase5_gate_status.yaml)（`overall_status: in_progress`）。5.5a live close だけでは overall を closed にしない。Issue #93 は **OPEN**。Web UI 完了とは書かない。

Web UI 仕様の前に終わる工事（A / B）と、仕様後の製品工事（C / D / E）に分ける。

| トラック | 現行番号 | 中身 | Web UI 仕様 |
|----------|----------|------|-------------|
| **トラック A** 運用観測 | 5.5a / 5.5b | Healthchecks.io（Patch + Daily）、`runs` 集計ビュー（ops SQL。画面ではない。契約: [ops_runs_views.md](../contracts/ops_runs_views.md)。DDL マージ済。live_gate_55b closed） | 不要 |
| **トラック B** 配信 capability | 5.4 の一部 | private R2、committed のみ、短命署名、監査。製品ロールなし。P0 継承（RLS ON、anon/authenticated REVOKE、公開 mint＝未認証の署名発行は禁止。認証済み BFF は Track C/D）。契約正本: [signed_url_capability.md](../contracts/signed_url_capability.md)（契約 docs マージ済。mint/DDL マージ済。live_gate_5b closed。公開 mint なし） | 不要 |
| **トラック C** 認可製品 | 5.1–5.3 | 初回: Supabase Auth、allowlist（operator / internal_beta）、preferences、policy ゼロ、認証済み BFF。課金 webhook と利用者 RLS は後続 | 要る |
| **トラック D** Web UI | ロードマップ外（ADR-004 の消費者） | ファーストバージョン画面仕様: [web_ui_v1.md](../contracts/web_ui_v1.md)（docs 採用。T-1 案 C / T-2 案 C / T-5 含む。本番 Workers 投入済・v1.1 CAS 済・**未マージ**・`live_gate_5d` open。Web UI 完了とは書かない）。要件整理: [phase5_product_spec_requirements.md](phase5_product_spec_requirements.md) | これ自体が仕様 |
| **トラック E** 配布切替 | 5.6 | `published/` 統一。live TARGETS（R2 / Dropbox、任意 Drive）を壊さない | 要る |

**Observability 採用（2026-07-08）:** 方針 C。[phase5_observability_cutover.md](phase5_observability_cutover.md)  
カレンダー契約（実装より先に改訂）: `closed_day_expected_ping`。Period 1d × 閉場日非 ping のまま 5.5a を実装しない。  
**監視対象外:** `is_replay=true`, `skip_publish=true`（ping 送信しない）。閉場日 ping とは別契約。  
**Watchdog**（[cron_dispatch_watchdog.md](../contracts/cron_dispatch_watchdog.md)）は Healthchecks の代替ではない。Watchdog = Cloudflare 欠走の当日検知。Healthchecks = GHA 成功の長めネット。両方残す。

P2 は形式ゲートなしの残債。5.5a の blocker にしない。Auth/API 本実装と Issue #93 close は UI 仕様後（トラック C–E）。画面ファーストバージョン正本は [web_ui_v1.md](../contracts/web_ui_v1.md)。本番投入済でも **未マージ・live_gate_5d open**。Web UI 完了とは書かない。[phase5_product_spec_requirements.md](phase5_product_spec_requirements.md) は棚卸し（採用節が正。2026-09-10 作業中は打ち消し）。本ファイルだけでは `live_gate_5c` / `5d` / `5e` を閉じない。

## 受け入れ条件

AC-1,5,6,7,10 完了。AC-9→Phase5。AC-2,3,4,8 部分。Phase 4 後監査の P0 gate CLOSED（2026-07-16）。P1 gate CLOSED（2026-07-17）。

## Ops Hardening

Worker deploy gate, migration 記録, artifact_index.created_at_utc, contract stage dict。

## 改訂履歴
2026-12-31 JPX の公表で大発会が 2027-01-04 であることを確かめ、残作業の日程を adr006_cutover.md に記した。ADR-006 切替手順 第 7 節の 122 日分の再生成を実施（最終 run 52787077142）し、配布先 3 か所の置換を照合。live_gate_006_regeneration closed。live_gate_006_cutover と live_gate_006_retirement は open、ADR-006 と Phase 5 は in_progress。
2026-12-30 PR #195 を merge（f3a15f75）。ADR-006 の移行を確定（run 52764888615）し、旧キャッシュ 162 件を削除（R2 6.425GB）、索引にない旧系列を退避、取消の訓練（run 52765065692）、ディスパッチャの配備、fallback_dispatch.yml の再開を実施。最初の定時実行と第 7 節以降は未実施。live_gate_006_* は open、ADR-006 と Phase 5 は in_progress。
2026-12-30 ADR-006 切替手順 第 4 節の旧入力の取り込みを実施（run 52753836023）。価格ストアの構築は price_store_unreviewed で停止（run 52755566123）。極端な株式併合を含む応答を採らない修正を追加。構築は再実行待ち。live_gate_006_* は open、ADR-006 と Phase 5 は in_progress。
2026-12-30 ADR-006 の PR #191 を main へ merge（9bfc6d02）。main の Test は Pass（run 52747419727）。切替手順の第 1〜3 節（準備、旧構成の停止、migration 12 本、Web 配備と切戻し訓練）を実施。第 4 節以降は未実施で、fallback_dispatch.yml は移行まで停止。pr-006-rebuild merged_and_verified、live_gate_006_* は open、ADR-006 と Phase 5 は in_progress。Issue #93 は OPEN。
2026-12-30 ADR-006 を採用し、作業ブランチ fix/root-cause-remediation でローカル実装。未マージ、CI 未実行、本番未適用。Phase 5 は in_progress のまま。Issue #93 は OPEN。
2026-12-30 web-ui-static を再 deploy（基準日と比較指数のラベルを選択欄の左へ。調査用まとめをコピーボタンへ。グラフ凡例チップで系列の表示切替。短縮済みツールチップは維持）。Version 74731125。index.html / app.js / styles.css / chrome.css。PR #188 を main へ merge（af3fa1bc）。main の Test は Pass（run 52558081080）。BFF 38f19b12 と dispatcher は未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-12-29 web-ui-static を再 deploy（解説ツールチップを採用文案へ短縮。対象銘柄は指定の78字）。Version 403b0a64。app.js のみ。BFF 38f19b12 と dispatcher は未変更。未マージ。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-30 web-ui-static を再 deploy（株探埋め込みの初期位置を #container に戻し、見出しとパンくずの下から表示する。同じパスと銘柄コードへの再遷移はしない）。Version 08ccbe23。secret put 後の現行デプロイは d2fddd06。app.js のみ。BFF 38f19b12 と dispatcher は未変更。未マージ。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-30 web-ui-static を再 deploy（株探の枠は sandbox せず、同じパスと銘柄コードへは一度だけ遷移する。確認の再表示を別タブで終わらせない）。Version 7febb367。secret put 後の現行デプロイは c678eba9。index.html と app.js。BFF 38f19b12 と dispatcher は未変更。未マージ。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-20 web-ui-static を deploy（dialog、長い表の分割、ホバー更新の限定、省略文字の箱内スクロール、text-scale、説明のカーソル追従、配信データの切り替えバナー）。Version c8d79237。secret put 後の現行デプロイは b9a3ec35。index.html / app.js / styles.css。BFF 38f19b12 と dispatcher は未変更。未マージ。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-17 web-ui-static を deploy（説明ツールチップをカーソルに追従）。Version af833e17。secret put 後の現行デプロイは 87ec3d7e。app.js のみ。BFF 38f19b12 と dispatcher は未変更。未マージ。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-17 web-ui-static を deploy（dialog、長い表の分割、ホバー更新の限定、省略文字の箱内スクロール、text-scale）。Version 2e15aa94。secret put 後の現行デプロイは d15b1b36。index.html / app.js / styles.css。BFF 38f19b12 と dispatcher は未変更。未マージ。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-15 web-asof 窓トークン入れ替えの replay CLI と単体テストを追加（未スケジュール。日次 SMA75 ゲートは既定オン）。87 基準日の live rewrite は実施済み。BFF / static 未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-14 配信済み web-asof 87 基準日の GAP_UP/GAP_DOWN を入れ替えて再 commit。パイロット 2026-08-18 generation e5e9fa4b。最新 2026-11-13 generation 0ca85092。cutoff 以降の束は対象外。BFF / static 未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-14 web-ui-static を deploy（GAP_UP を上窓＋、GAP_DOWN を下窓＋と表示）。Version ac35aa92。price-text.js のみ。PR #184 を main へ merge（62c5e702）。BFF 38f19b12 と dispatcher は未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-12 web-ui-static を deploy（株探埋め込みの初期位置をバナーとパンくずの下にする）。Version c81b8171。secret put 後の現行デプロイは 0fc7b2ff。BFF 38f19b12 と dispatcher は未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-11 web-ui-static を deploy（ポーリングがアクセストークン更新後も平日 16:00-22:00 JST を 5 分間隔で続ける）。Version 0272425c。live.js と app.js のみ。BFF 38f19b12 と dispatcher は未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-11 web-ui-static を deploy（保存済み GAP_DOWN を上窓＋、GAP_UP を下窓＋と表示）。Version a87fe3a9。price-text.js のみ。BFF 38f19b12 と dispatcher は未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-11 web-ui-static を deploy（142px超の銘柄名を区切りで改行）。Version b4303c02。app.js と styles.css のみ。BFF 38f19b12 と dispatcher は未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-11 web-ui-static を deploy（S高タッチ疑いなどの全文をセル中央へ）。Version 537f5f79。styles.css のみ。BFF 38f19b12 と dispatcher は未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-11 web-ui-static を deploy（共通ラベル、理想案の表示名、ソート・フィルタの下線、数値 14px、値動きセル）。Version 22d7652f。BFF 38f19b12 と dispatcher は未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-11-09 web-ui-static を deploy（丸める前の色、束 commit の最終更新・基準日・バナー、平日 16:00-22:00 JST を 5 分間隔）。Version a7f27f2d。web-ui-bff を deploy（dates の commits）。Version 38f19b12。dispatcher 未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-10-25 web-ui-static を deploy（ニュース記事の別タブボタンが束の URL を見る）。Version 3c165a6e。BFF / dispatcher 未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-10-25 web-ui-static を deploy（銘柄名の末尾半角カナを改行）。Version 28bd444b。BFF / dispatcher 未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-10-25 web-ui-static を deploy（表示名、解説ツールチップ、見出し二行、未選択案内）。Version 1c77aa0d。BFF / dispatcher 未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-10-24 web-ui-static を deploy（CF 最大 alpha 1.5倍、RS緑 Y0.75 / 赤 Y0.25）。Version 3cbaba83。BFF / dispatcher 未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-10-24 web-ui-static を deploy（最終更新・CF色・検索ミス統一・グラフお気に入り・半角入力）。Version 826b4997。web-ui-bff を deploy（mint committed_at_utc）。Version 58b3aeb1。dispatcher 未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-10-23 web-ui-static を deploy（favorites 空白のみフィルタ）。Version 0800710d。BFF / dispatcher 未変更。pr-5c/5d pending。live_gate_5d open。Issue #93 は OPEN。
2026-10-10 web-ui-static を deploy（client price_text / 酒田窓 / chart hover）。Version 8a2c6405。BFF / dispatcher 未変更。pr-5c/5d pending。live_gate_5d open。Issue #93 は OPEN。
2026-10-09 web-ui-static を deploy（favorites 複数リスト UI）。Version 307ad29e。BFF / dispatcher 未変更。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-10-03 v1.1 ops CAS（a2a12909 active、13209d23 retired）。2026-10-02 束を新 UUID で再 commit（generation e31b9be8）。daily YAML bind はローカル未マージ。60 as-of backfill 開始。pr-5c/5d pending。live_gate_5c/5d open。Issue #93 は OPEN。
2026-10-03 計画/gate 整合監査: v1.1 CAS 未（プラン slice-3 completed は虚偽だったので pending に戻した）。60 as-of backfill・browser 20 回計測・pr-5c/5d merge 未。束 generation 17050a14。Issue #93 は OPEN。
2026-10-03 U-6 手前: 2026-10-02 topix/nikkei 束 commit、BFF dates/mint 200、writer オン、CAS 未。人の画面確認待ち。Issue #93 は OPEN。
2026-10-03 U-5 検証済（agent）: 静的/BFF origin、R2 OPTIONS CORS GET/HEAD、operator session、dates 空、mint not_committed。writer / CAS 未。Issue #93 は OPEN。
2026-10-03 U-5 wait: web-ui-bff と画面本体を deploy。R2 CORS は静的 origin の GET/HEAD。writer / CAS 未。Issue #93 は OPEN。

2026-10-03 U-4b: operator は既に参加済（Invite は email_exists）。021_entitlements_preferences を本番 apply。BFF / CAS 未。Issue #93 は OPEN。
2026-10-02 U-4a: web-ui-static login shell を deploy (https://web-ui-static.stockradarsystem.workers.dev)。Site URL はユーザー作業。invite / BFF / CAS 未。Issue #93 は OPEN。
2026-10-02 U-3 GO: 本番に 020_web_asof_object_kind を apply。writer flag は false のまま。v1.1 CAS していない。Issue #93 は OPEN。
2026-10-02 Web 束 writer（Fake generation / mapping-gated daily）はローカル（未マージ・CAS 未）。Issue #93 は OPEN。
2026-10-02 Web 束 schema / Track C 初回範囲（webhook・利用者 RLS は後続）/ SMA75 計算はローカル（未マージ）。CAS していない。Issue #93 は OPEN。
2026-07-08 初版。
2026-07-15 Phase 4 gate CLOSED および post-gate 監査・是正順序を追記。
2026-07-22 Phase 4 gate 監査是正（PR-4-2 merge CI 失敗記録・corrective evidence 追加）および P1 closed 反映。
2026-07-22 Phase 4.5 を Free-first R2 / Supabase split に改訂。条件付き GO、実装未着手、preflight blocker を明記。
2026-08-28 ADR-005 を隣接 Proposed として追記。Phase 4.5 テーブル行は不変。
2026-08-29 Phase 4.5 live_gate_45c user-authorized waiver close。ADR-005 Adopted。Issue #93 は Phase 5 / ADR-005 実装のため OPEN。
2026-09-01 ADR-005 live_gate_005 CLOSED（Sept drain + capacity remeasure PASS）。
2026-09-04 SSOT ドリフト是正。Issue #93 の残は Phase 5 のみ。P2 は形式ゲートなしの残債と明記。連続 soak 達成とは書かない。
2026-09-04 Phase 5 をトラック A–E に分割。gate SSOT `phase5_gate_status.yaml`。cutover 休場日を `closed_day_expected_ping` に改訂。5.5a ping は未実装。
2026-09-05 U-55a-1/2 完了。5.5a ping を PR #174 で main マージ（live gate 未達）。
2026-09-05 Track B `signed_url_capability` 契約 docs を追加（未マージ。mint/DDL 未実装。live_gate_5b は open）。
2026-09-07 `live_gate_55a` closed（定時 ping・閉場日 ping・skip_publish/replay 非 ping・Issue #93 コメント）。Phase 5 overall は in_progress。
2026-09-07 Track B 契約 docs を PR #175 で main マージ（mint/DDL 未実装。`live_gate_5b` は open）。
2026-09-07 Track B mint/DDL/内部 CLI と Track A 5.5b ops views を実装（未マージ。`live_gate_5b` / `live_gate_55b` は open）。
2026-09-08 Track B mint/DDL と 5.5b views を PR #177 で main マージ。本番 017/018 apply。`live_gate_55b` closed（operator SELECT）。`live_gate_5b` は open。Phase 5 overall は in_progress。
2026-09-09 `live_gate_5b` closed（内部 CLI issued + unproven/orphan/PutObject 拒否。Issue #93 comment 5587796941。公開 mint なし）。Phase 5 overall は in_progress。Issue #93 は OPEN。
2026-09-22 監査是正（docs）: 公開 mint＝未認証。derived-web-asof ベンチ別。R2 CORS。SMA75 空列禁止。MVP の UI 禁止撤回。実装・live 未。Issue #93 は OPEN。
2026-09-22 T-1 案 C / T-2 案 C / T-5 を docs 採用。実装・live 未。Issue #93 は OPEN。
2026-09-22 T-1 を案 A–H、T-2 を案 A–G まで比較拡充（未決）。T-6 はアカウント設定袋のまま。実装・live 未。Issue #93 は OPEN。
2026-09-22 T-3/T-4/T-6（設定袋）/T-7/T-8/T-9/T-10 を docs 採用。T-1/T-2 は未決のまま案を拡充。実装・live 未。Issue #93 は OPEN。
2026-09-22 画面仕様ファーストバージョンを `web_ui_v1.md` として採用（docs。実装・live 未）。`rs_sma75_*` を `metric_set_v1_1` draft に追加採用（active v1 は未切替）。残りは暫定案。C/D/E ゲートは pending/open。Issue #93 は OPEN。
2026-09-22 製品・UI 要件整理に localhost プロト検証を追記（D-2/D-8/D-9 改、D-10〜D-14。未採用。Track D 正本ではない）。C/D/E は pending。Issue #93 は OPEN。
2026-09-10 SSOT 是正。tracks A/B を live close に合わせて closed。製品・UI 要件整理 `phase5_product_spec_requirements.md` を追加（未採用。Track D 正本ではない）。C/D/E は pending。Issue #93 は OPEN。

## 決定事項（2026-07-08 追記）

| 項目 | 決定 |
|------|------|
| Phase 4 契約 PR | **Phase 3c gate CLOSED 後**に着手（soak 中は待つ） |
| runs lifecycle 更新 | **workflow 最終 job**（`render_and_upload` 想定）が 1 回 PATCH で success/failed/cancelled を確定 |
