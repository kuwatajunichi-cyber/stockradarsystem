# ADR-006 切替手順

[ADR-006](../adr/adr-006-pipeline-rebuild.md) の新構成へ一度で切り替える手順。進み具合は [adr006_gate_status.yaml](adr006_gate_status.yaml) に記録する。切替後の運用は [adr006_runbook.md](adr006_runbook.md) を見る。

## 前提

- migration 031〜038 を適用すると旧構成の書込みは止まる。逆 migration はないので、以後の問題は修正して前へ進む。
- 休場日か、営業日の 16:00 JST 以降で旧日次ジョブが終わった後に始める。
- 手元のコマンドはリポジトリ直下で実行する。先に `uv sync --locked` を済ませる。`.env` は自動で読み込まれる。
- 以下の `sr` は `uv run python scripts/stockradar.py`、`cleanup` は `uv run python -m stockradar.store.cleanup` を指す。
- 本番へ書き込むジョブは GitHub Actions から実行する。手元の `sr run` は `--mode replay` だけを受け付ける。
- 退避物、削除一覧、取り出したデータはリポジトリの外に置く。

## 1. 切替前の準備

1. GitHub の Repository secrets を登録する（一覧は `config/secrets_registry.yaml`）。
   - `GDRIVE_FOLDER_ID_WORK`、`GDRIVE_FOLDER_ID_PAID`（必須）。旧構成は `scripts/gdrive/drive_client.py` の `_DEFAULT_FOLDER_ID_WORK` と `_DEFAULT_FOLDER_ID_PAID` を既定値にしていた。`git show b2a4af3:scripts/gdrive/drive_client.py` で確かめ、同じ値を登録する。手元の `.env` にも入れる。
   - `HEALTHCHECKS_PING_KEY`。月次、保守、復旧、縮退、予備起動の通知に使う。
   - `HEALTHCHECKS_API_KEY`（読取専用）。保守ジョブが監視設定のずれを検査する。
   - `R2_BASE_PREFIX` を設定している場合は、`config/storage_lifecycle.yaml` の `environments` と一致させる。
2. 切替日が 2027-01-01 より後なら、`config/schedule.yaml` の `enabled_from` と `config/feature_flags.yaml` の `recover_enabled_from`、`quality_gate_enforce_from` を合わせ、`uv run python -m stockradar.ops.schedule generate` を実行する。
3. Healthchecks の check を作る。手元の `.env` に書込可能な `HEALTHCHECKS_API_KEY` と既存の ping URL 2 つを入れて実行する。

   ```bash
   uv run python -m stockradar.ops.healthchecks sync
   uv run python -m stockradar.ops.healthchecks sync --apply
   ```

   作成された check に通知先が付いていることを確かめる。
4. ディスパッチャ用の GitHub App を作る。権限は Actions の読み書きだけで、このリポジトリにだけインストールする。
5. Web の配備を準備する（[Web 契約](../contracts/adr006_web.md) 第 7 節）。
   - GitHub environment `web-production` を作り、`CLOUDFLARE_API_TOKEN` と `CLOUDFLARE_ACCOUNT_ID` を登録する。
   - 読取専用の R2 トークンを発行し、GET と HEAD が通り PUT と DELETE が拒否されることを確かめて、Worker `web-ui-bff` の secret `R2_READONLY_ACCESS_KEY_ID` と `R2_READONLY_SECRET_ACCESS_KEY` に登録する。
   - Supabase Auth の新規登録を無効にする。
6. Google Drive を整理する。旧サービスアカウントが所有する 2026-02 フォルダは、中身を退避して親フォルダから外す。残すと `mirror_cleanup` が失敗する。`0012_paid` 直下のファイルも確認する。
7. 作業ブランチの PR を作り、`test.yml` が通ることを確認する。

## 2. 旧構成の停止

1. `test.yml` 以外の旧 workflow をすべて無効にする。

   ```bash
   gh workflow list --all
   gh workflow disable <name>.yml
   ```

2. 旧ディスパッチャ `github-cron-dispatcher` の cron を Cloudflare の画面で外す。
3. 実行中と待機中の run がないことを `gh run list` で確認する。

## 3. migration、マージ、Web 配備

1. `supabase/migrations/` の 031〜038、040、045〜047 を番号順に適用する。各ファイルは `BEGIN`/`COMMIT` を含む。047 は COMMIT の後に制約を検証するので、検証が失敗したら該当行を調べて `VALIDATE CONSTRAINT` だけをやり直す。
2. 045 の適用後は旧 BFF から設定を保存できない。続けて次へ進む。
3. PR を `main` にマージし、`test.yml` が通ることを確認する。
4. Web を配備する。列指向のバンドルを作る前に必ず終える。

   ```bash
   gh workflow run deploy_web.yml -f action=deploy
   ```

   ログインと表示を確認し、続けて切戻しの訓練を行う。訓練は直前の版へ戻して終わるので、終わったらもう一度配備する。

   ```bash
   gh workflow run deploy_web.yml -f action=drill
   gh workflow run deploy_web.yml -f action=deploy
   ```

   問題がなければリポジトリ変数 `WEB_DEPLOY_ENABLED=true` を設定する。開いたままの旧画面は再読み込みが必要。
5. 名前を引き継ぐ workflow を有効に戻す。

   ```bash
   for w in daily daily_universe_patch monthly derived_backfill; do gh workflow enable "$w.yml"; done
   ```

## 4. 移行

`regenerate.yml` を使う。既定は試行で、`apply=true` のときだけ書き込む。各段は途中から再実行できる。

1. 旧入力を取り込む（2026-07-02 以降）。release 資産は workflow が取得する。

   ```bash
   gh workflow run regenerate.yml -f action=migrate-import
   gh workflow run regenerate.yml -f action=migrate-import -f apply=true
   ```

2. 価格ストアを作る。試行は取り込みの適用後に行う。試行も適用も、最初に 2026-07-02 以降の上場廃止一覧を JPX から取得する。取得できなければ `preflight_failed` で止まるので、JPX の復旧を待って再実行する。取り込むのは確定済みの最後の営業日（営業日の 15:45 JST より前なら前営業日）までで、結果の `through` に出る。試行は対象の銘柄数、`through`、一覧の識別子、旧キャッシュを返す。

   ```bash
   gh workflow run regenerate.yml -f action=migrate-build
   gh workflow run regenerate.yml -f action=migrate-build -f apply=true
   ```

   `price_store_unreviewed` で止まったら、出力の `unreviewed_sample` と、`report` が示す報告を確認する。

   ```bash
   sr fetch run_artifact <report> price-build.json.gz
   ```

   異常ごとに `config/price_overrides.yaml` へ補正か受容（`accept`）を登録し、マージしてから適用をやり直す。書式は [価格契約](../contracts/adr006_prices.md) 第 7 節。

   `price_build_incomplete` は、上場廃止を確認できない銘柄の履歴を取得できなかったことを示す。何も保存されていない。`incomplete_sample` か報告の `incomplete` を見て、まず時間をおいて再実行する。解消しなければ銘柄ごとに判断を登録する。`evidence` は必須。

   - `accept_short_history`（`max_missing` に許す欠けの本数）: `reason` が `truncated` のとき、提供元の短い履歴を通常の銘柄として採る。
   - `defer_build`: 構築を見送り、日次の新規取込に任せる。過去分の再生成ではその行が欠け、10 行の上限に数えられる。

   作り直すときは、`sr status` の `stores.price_store` を指定する。移行の確定前で、日次入力がまだない間だけ使える。

   ```bash
   gh workflow run regenerate.yml -f action=migrate-rebuild -f expected=<sha256>
   gh workflow run regenerate.yml -f action=migrate-rebuild -f expected=<sha256> -f apply=true
   ```
3. 移行を確定する。この印は外せない。旧データ扱いの銘柄に廃止の根拠がない（`legacy_basis:`、`delisted_list:coverage`）か、最初のパッチ後の対象銘柄に残る（`legacy_in_universe:`）と止まる。上場廃止一覧と最新の月次を確かめ、必要なら作り直す。

   ```bash
   gh workflow run regenerate.yml -f action=migrate-complete
   gh workflow run regenerate.yml -f action=migrate-complete -f apply=true
   ```

4. 事前検査と状態確認を行う。`--live` は配布先の資格情報も確かめるので、手元の `.env` に揃えておく。

   ```bash
   sr preflight --live
   sr status
   ```

## 5. 容量の確保

調査時点の R2 使用量は 8.72GB だった。再生成は 1 日あたり 12MB の余裕を要するため、先に旧キャッシュを消す。

```bash
cleanup plan old_caches --out caches.json
cleanup apply caches.json
cleanup apply caches.json --approve <manifest_sha256>
gh workflow run maintenance.yml -f only=audit,capacity
```

固定キー、現行、各月末のキャッシュは残る。余裕の上限は `old_caches` の整理が済むまで 9GB、済んだ後は 8GB。詳細は [保存契約](../contracts/adr006_storage.md) 第 10 節。

索引にない旧系列は、退避から 7 日待つ必要があるのでここで始める。退避先は互いに独立した 2 か所にする。

```bash
cleanup plan unindexed_series --out unindexed.json
cleanup backup unindexed.json --dest <A> --dest <B> --out unindexed.approved.json
# 7 日後
cleanup apply unindexed.approved.json --dest <A> --dest <B> --approve <manifest_sha256>
```

## 6. 定時実行の開始

### 取消の訓練

ディスパッチャが定時実行を始める前に、取消で処理が止まることを確かめる。

1. 直近の営業日を対象に `replay` を起動する。

   ```bash
   gh workflow run daily.yml -f run_date=<day> -f mode=replay
   gh run list -w daily.yml -L 1
   ```

2. Actions 画面で `Run daily` ステップのログに `stage prepare` か `stage events` が出たのを見て、`stage finalize` より前に取り消す。

   ```bash
   gh run cancel <run id>
   ```

3. 終了後に次を確かめる。
   - ログに `run interrupted: cancelled` があり、`stage finalize` がない。`Close unfinished run` ステップが成功している。
   - `sql/recent_runs.sql` で、その `github_run_id` の行が `status=failed`、`reason_codes` が `cancelled` になっている。
   - 後段の成果物がない。次のコマンドがどちらも `does not exist` で終わる。

     ```bash
     sr fetch run_artifact daily-<run id>-1/input x
     sr fetch run_artifact daily-<run id>-1/xlsx x
     ```

4. その run の URL を `adr006_gate_status.yaml` の `cancellation_drill` に記録する。取り消す前に `finalize` へ進んでいたら、別の run でやり直す。

### 起動の開始

1. ディスパッチャに secret を登録して配備する。`workers/web-ui-static` の wrangler を使う。

   ```bash
   npm ci --prefix workers/web-ui-static
   cd workers/github-cron-dispatcher
   W=../web-ui-static/node_modules/.bin/wrangler
   $W secret put GH_APP_ID
   $W secret put GH_APP_INSTALLATION_ID
   $W secret put GH_APP_PRIVATE_KEY < <key.pem>
   $W secret put HEALTHCHECKS_PING_KEY
   $W deploy --var DISPATCH_DRY_RUN:true
   $W tail
   ```

   ログの `auth_mode` が `github_app` で、判定が想定どおりなら `$W deploy` で本番にする。`pat_fallback` なら GitHub App の設定を直す。
2. `gh workflow run fallback_dispatch.yml` で予備起動を試行する（手動実行の既定は試行）。
3. 切替の間に過ぎた枠は `mode=recover` で実行する。対象は `recover_enabled_from` 以降（月次はその日を含む月以降）に限る。

   ```bash
   gh workflow run monthly.yml -f slot_id=monthly:2027-01-01 -f run_date=2027-01-01 -f mode=recover
   ```

4. 最初の月次、パッチ、日次、保守の結果を `sql/recent_runs.sql` で確認する。

## 7. 過去分の再生成

古い日から 1 回 10 日ずつ処理し、最初の失敗で止まる。適用は営業日の 11:30〜18:30 JST を避ける。配布先のファイルも同じパスで上書きする。

```bash
gh workflow run regenerate.yml -f action=regenerate
gh workflow run regenerate.yml -f action=regenerate -f apply=true
sr status   # pending_regeneration が空になるまで繰り返す
```

- 10 日より前の日に新しいイベント対象行が出ると `events_unavailable` になる。想定どおりの縮退。
- 旧構成がイベントなしで配った `indicators_YYYYMMDD.csv` が配布先に残っていれば、手で消す。

## 8. 旧データの撤去

安定稼働を確認してから行う。scope ごとに別の退避先を使う。

1. 旧リリースを手元から消す。`gh` にログインしておく。中身は `archive/releases/<tag>` に 365 日残る。

   ```bash
   sr prune-releases
   sr prune-releases --apply
   ```

2. `unindexed_series` の削除を終える。
3. `legacy_rows` を表ごとに整理する。

   ```bash
   cleanup plan legacy_rows --table artifact_index --table cache_index --table cache_pointers --table publish_status --out rows.json
   ```

   残しておきたい旧キャッシュがあれば `--keep <key>` で外す。
4. `legacy_objects` で索引のない旧実体を整理する。対象は `cache/ohlc-store-zip-v2/`、`cache/index-store-zip-v1/`、`cache/jpx-url/`、`cache/universe-patched/`、`monthly/monthly-`、`derived-inputs/snapshots/trade-date=`、`derived-series/`。
5. `retirement` を 2 か所に退避して適用し、所有者権限で `supabase/retirement/retire_legacy.sql` を実行する。待ち期間はない。
6. 月次補完から参照されていた `monthly_snapshots` を `cleanup plan legacy_rows --table monthly_snapshots --out monthly.json` で整理する。
7. 監査を再実行する。旧領域の整理が終わるまでは `audit_unowned` が出ることがある。

   ```bash
   gh workflow run maintenance.yml -f only=audit,capacity
   ```

8. `config/secrets_registry.yaml` の `retired` にある secret と変数、Repository secret の `GH_DISPATCH_TOKEN` を消す。予備 PAT を残さない場合は Worker の `GH_DISPATCH_TOKEN` も消して失効させる。旧サービスアカウントの共有を外し、鍵を削除する。
9. 退避物は 90 日保管してから処分する。中身は `cleanup restore --dest <A> --out <DIR>` で取り出せる。

## 9. 後始末

- Issue #1 と #2 を閉じ、#93 を更新する。
- 品質判定は `quality_gate_enforce_from` から有効になる。それまでに `quality/<day>` の記録を確認する。
- `config/feature_flags.yaml` の各フラグは `remove_after` までに外す。

## 作業日程（2026-12-30 改訂）

JPX の公表（[2026年大納会・2027年大発会](https://www.jpx.co.jp/corporate/learning/seminar-events/d13/20261230-01.html)、[営業時間・休業日一覧](https://www.jpx.co.jp/corporate/about-jpx/calendar/)）に合わせた残作業の日程。時刻はすべて JST。

- 大納会は 2026-12-30（水）、大発会は 2027-01-04（月）。両日とも通常の立会時間（9:00〜11:30、12:30〜15:30）。
- 2026-12-31〜2027-01-03 と 2027-01-11（成人の日）は休場。
- システムの営業日カレンダーとディスパッチャに埋め込んだカレンダーは、JPX の 2027 年の休業日一覧と一致する。`recover_enabled_from` は大発会の 2027-01-04。`config/schedule.yaml` と `config/feature_flags.yaml` は変更しない。

| 日時 | 市場 | 作業 | 確認すること |
|---|---|---|---|
| 12-30 夜〜12-31 | 大納会の後〜休場 | 第 7 節の再生成（12-31 01:10 頃までに実施） | `pending_regeneration` が空になり、配布先に `indicators_YYYYMMDD.csv` が残っていないこと。[証跡](evidence/adr006_cutover_regeneration_2026-12-30.json) |
| 12-31 13:00 頃、18:45 頃 | 休場 | 監視通知の扱い | 自動起動は 01-01 からなので、`stockradar-patch-daily` と `stockradar-daily-indicators` の未実行通知が届く。対応は不要で、01-01 の実行で戻る |
| 01-01（金）11:00 | 休場 | 初回の月次（枠 `monthly:2027-01-01`） | GitHub App による起動（`dispatcher_github_app`）と `first_monthly`。月次は休場日でも 1 日に動く。自動復旧の期限は 01-05 11:00 |
| 01-01〜01-03 12:00、15:45 | 休場 | 休場日のパッチと日次 | `market_closed` で成功し、監視が戻ること。成果物は作らないので `first_patch`、`first_daily` の証跡には使わない |
| 01-02（土）02:30 | 休場 | 初回の保守（枠 `maintenance:2027-01-01`） | `first_maintenance`。削除処理が `apply` で動き、配布先の 2026-09 以前の月フォルダが保持期間外として消えること |
| 01-04（月）12:00 | 大発会 | 初回の営業日パッチ | `first_patch`。1 月の月次を使い、年またぎの上場廃止一覧を取得できていること |
| 01-04（月）15:45 | 大発会 | 初回の営業日の日次 | `first_daily`。2026-12-30 の次の営業日として計算され、配布と Web 表示が揃うこと |
| 01-05（火）02:30 | 営業日 | 週次の保守（枠 `maintenance:2027-01-04`） | 監査と新規登録の無効化。`audit_unowned` は第 8 節まで想定内 |
| 01-06（水）02:30 | 営業日 | 月次確認の保守（枠 `maintenance:2027-01-05`） | 手動 workflow の読取確認。Issue #1、#2 が残っていれば `issues_stale` が出る |
| 01-06（水）22:46 以降 | 営業日 | 旧系列の削除が可能になる | 退避から 7 日が経過 |
| 01-07（木）以降 | 営業日 | 第 8・9 節 | 01-04〜01-06 の 3 営業日が安定して動いたことを目安に始める。旧系列の削除を含む |
| 01-18（月）の日次の後〜01-19 15:45 より前 | 営業日 | 品質記録の確認 | 01-04〜01-18 の 10 営業日分の `quality/<day>` |
| 01-19（火）15:45 | 営業日 | 品質判定の有効化 | `quality_gate_enforce_from`。有効化後の最初の日次の結果 |

- 01-04 以降に再生成を行う場合、適用は営業日の 11:30〜18:30 を避ける。`daily.yml` と排他グループを共有するので、11:30 までに終わるように始める。
- 01-01〜01-03 のパッチと日次の枠は、期限（パッチは 01-05 12:00、日次は 01-05 15:45）を過ぎると `recover` できない。失敗した枠は期限内に同じ `slot_id` で起動し直す。

## 中止と復旧

| 時点 | 対応 |
|---|---|
| migration 適用前 | 旧 workflow と旧ディスパッチャを有効に戻す |
| migration 適用後 | 原因を直して同じ手順を再実行する |
| Web を先に配備できない | `bundle_columnar_encoding: false` にしてからパイプラインを動かす |
| 定時実行を止めたい | `wrangler deploy --var DISPATCH_DRY_RUN:true` で配備し、`fallback_dispatch.yml` を無効にする |
| 削除を止めたい | `gc_mode: dry_run` にする |
| Web の不具合 | `gh workflow run deploy_web.yml -f action=rollback`。切替前の版へ戻すなら `sql/web_rollback_grants.sql` を実行し、バンドルを従来形式に戻す。再び新版にするときは `sql/web_restore_grants.sql` |
| 特定の日の誤り | [runbook](adr006_runbook.md) の訂正と復元 |
