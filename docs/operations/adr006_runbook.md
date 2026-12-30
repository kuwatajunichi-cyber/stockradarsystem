# ADR-006 運用手順

新構成の日常運用と障害対応。切替は [adr006_cutover.md](adr006_cutover.md)、時刻と期限は [schedule.md](schedule.md)、仕様は [実行経路の契約](../contracts/adr006_pipeline.md) を見る。

`sr` は `uv run python scripts/stockradar.py` を指す。手元では `.env` が自動で読み込まれる。取り出したデータはリポジトリの外に置く。SQL は `docs/operations/sql/` にあり、Supabase の SQL Editor で実行する。

## 1. 状態を調べる

| 知りたいこと | 手段 |
|---|---|
| 直近の実行結果と詳細 | `sql/recent_runs.sql`、Actions の実行サマリー |
| 未完了・縮退の予定枠 | `sql/problem_slots.sql` |
| 30 日の成功率 | `sql/success_rate.sql` |
| 欠損、未再生成の日、現行ストアの sha256 | `sr status` |
| 1 日分の成果物と digest | `sr status --date <day>`、`sql/day_status.sql` |
| 配布の失敗 | `sql/failed_mirrors.sql` |
| 確定できなかった書込み | `sql/write_failures.sql` |
| 容量と削除の履歴 | `sql/storage_usage.sql`、`sql/storage_history.sql` |
| 設定と資格情報 | `sr preflight [workflow.yml] --live` |

終了コードは 0 が成功か縮退、1 が入力不正か事前検査の失敗、2 がその他の失敗。縮退は Actions 上では成功に見え、`stockradar-<job>-degraded` に通知される。

### 保存物を取り出す

`sr fetch <kind> <slot> <out>` は保存されたバイト列をそのまま書く。gzip のものは展開して読む。

| kind | slot | 内容 |
|---|---|---|
| `daily_input`、`legacy_input` | `YYYY-MM-DD` | 日次入力（gzip CSV） |
| `quality` | `YYYY-MM-DD` | 除外、価格、指標、イベントの記録（gzip JSON） |
| `history_quality` | 最新 snapshot の日 | 履歴投影の品質（gzip JSON） |
| `universe_daily` | `YYYY-MM-DD` | 当日のユニバース（gzip CSV） |
| `monthly`、`monthly_candidate` | `YYYY-MM` | 月次（zip）。根拠は `evidence.csv` |
| `price_store`、`index_store`、`delisted_list` | `current` | 現行のストアと上場廃止一覧 |
| `run_artifact` | `<workflow>-<run id>-1/<name>` | 実行ごとの付随物。14 日保持 |

`run_artifact` の主な名前は `price-report`、`index-report`、`metrics-report`（失敗時、gzip JSON）、`events/event_manifest.json`（gzip）、replay の `input`、`quality`、`xlsx`。`<workflow>` は `.yml` を除いた名前。

## 2. 手動実行

GitHub の Re-run は拒否される。必ず新しく起動する。

```bash
# 失敗・未実行の枠を復旧する
gh workflow run daily.yml -f slot_id=daily:<day> -f run_date=<day> -f mode=recover

# 共有領域に書かずに試す
gh workflow run daily.yml -f run_date=<day> -f mode=replay
sr run daily --run-date <day> --mode replay

# 保守の一部だけを臨時に動かす（slot_id は空）
gh workflow run maintenance.yml -f only=audit,capacity
gh workflow run maintenance.yml -f only=gc -f cleanup=apply
```

- 枠 ID は `<job>:YYYY-MM-DD`。`job` は `monthly`、`patch`、`daily`、`maintenance`。保守の日付は UTC 日付で、JST の実行日の前日になる。
- `recover` は `recover_enabled_from` 以降かつ当月 + 3 か月以内。`replay` も当月 + 3 か月以内。
- 完了済みの枠を指定すると `slot_not_claimed` で何もせず終わる。作り直すには訂正、月次の `replace`、パッチの `force` を使う。
- 臨時の保守は通知を送らず、削除は `cleanup=apply` のときだけ行う。

### 取消と時間切れ

実行中の run は `gh run cancel <run id>` か Actions 画面の Cancel で止める。強制取消（force-cancel）は後始末を飛ばすので、通常の取消で止まらないときだけ使う。

- 取消を受けると、進行中の 1 件の確定を終えたところで止まり、以後の確定と配布を行わない。結果は `cancelled`（終了コード 2）。結果が決まった後の取消では結果は変わらない。
- 内部期限（daily は prepare 55 分・finalize 25 分、patch 13 分、monthly 135 分、maintenance 75 分）を超えると `timeout`。events は 25 分を超えると `events_job_failed` で続行する。期限は `config/pipeline.yaml` の `deadlines`。
- 止まった段は詳細の `interrupted_in` とログの `stage <name>` で分かる。
- それまでに確定した成果物は残る。次の実行が残りを作る。
- プロセスが結果を残さずに終わると、同じジョブの `Close unfinished run` ステップ（`close`）が実行記録を閉じ、枠を解放し、通知する。この場合は詳細に `closed_by: close` が入る。本処理が閉じていれば `close` は何もしない。
- `Notify setup failure` ステップが動いたときは、依存の導入か `close` が失敗している。実行記録が `running` のまま残れば、次の保守の `stale_runs` が閉じる。

### 取り消した日次を止めたままにする

取り消した実行は失敗と同じに扱われ、自動で再起動される。

- ディスパッチャ（`workers/github-cron-dispatcher/src/decide.js`）は、最後の終了から 30 分後に 1 回再起動する。権利落ち日は 3 時間後と翌朝 8:00 JST の 2 回。ジョブ開始前の取消は待たずに 3 回まで再起動する。
- 予備起動（`fallback_dispatch.yml`、毎日 10:20 と 22:20 JST）も、期限内の `failed` の枠を試行 4 回まで起動する。
- 枠を 1 つだけ保留する手段はない。`replay` と `slot_id` なしの手動実行は、ディスパッチャの再起動の対象にならない。

止めておくには、取消の前に次のどちらかを行う。

| 範囲 | 手順 | 影響 |
|---|---|---|
| 日次だけ | `gh workflow disable daily.yml` | 起動要求が失敗し、`stockradar-scheduler` と `stockradar-fallback` が異常を知らせる。手動の `recover` もできない |
| 全ジョブ | ディスパッチャを `--var DISPATCH_DRY_RUN:true` で配備し（第 5 節）、`gh workflow disable fallback_dispatch.yml` | 他のジョブも起動しない。手動実行はできる |

再開するときは `gh workflow enable` で戻し、ディスパッチャを止めた場合は `--var` なしで配備し直す。期限内の枠は自動で起動される。期限を過ぎた枠は `recover` で復旧する。

## 3. 訂正、再生成、復元

いずれも既定は試行で、`apply=true` で書き込む。配布先のファイルも上書きされる。

### 1 日を訂正する

```bash
sr status --date <day>   # daily_input.sha256
gh workflow run regenerate.yml -f action=correct -f date=<day> -f expected=<sha256> -f apply=true
```

既定ではその日のユニバースから価格を取り直す。`config/price_overrides.yaml` の変更もこのとき反映される。`keep_prices=true` は元の銘柄と現在のストアを使うので、ストアに入っていない補正は効かない。試行は digest の照合だけを行う。途中で止まったら同じ引数で `apply=true` を再実行する。

### まとめて再生成する

```bash
gh workflow run regenerate.yml -f action=regenerate -f start=<day> -f end=<day> -f apply=true
```

1 回 10 日まで。営業日の 11:30〜18:30 JST は適用できない。各日の入力はその日だけを実行した場合と同じになる。

元の行が欠けたときは、試行の結果か `quality` の `lost_reasons` で銘柄ごとの理由を見る。

| 理由 | 意味と対応 |
|---|---|
| `absent` | ストアにない。`defer_build` で見送った銘柄など。日次の新規取込を待つ |
| `no_bars`、`no_bar_on_run_date` | その日までの足、またはその日の足がない |
| `quarantined` | その日以前に隔離が始まっている。補正表で解消して価格を更新する |
| `unverified` | 未照合の範囲に入っている。`price_unverified` の対応を見る |

### バンドルを戻す

`sql/restorable_bundles.sql` で 14 日の猶予中の世代を探す。

```bash
gh workflow run regenerate.yml -f action=restore -f generation=<id> -f expected=<current_digest> -f apply=true
```

戻るのは Web バンドルだけ。その日は欠損として報告され、次の `regenerate` で再び置き換わる。

## 4. 理由コード別の対応

### 価格（[契約](../contracts/adr006_prices.md)）

| コード | 対応 |
|---|---|
| `price_exclusions`、`price_fetch_error` | `quality` の除外理由を見る。後から足が届いたら訂正で戻せる |
| `price_exclusions_exceeded` | `price-report` を見る。一時的な障害なら自動再試行を待つ。原因が分かっていて当日分を出すなら `approve_exclusions=<件数>` を付けて起動する。再生成、`keep_prices` の訂正、`backfill` では元の行が 10 行以上欠けている。`lost_reasons` を見る（第 3 節） |
| `price_unverified` | 保存値と提供元の値が食い違い、取り直せなかった銘柄を除外した。`quality` の `prices.unverified.active`（失敗時は `price-report` の `report.unverified.active`）で種類、対象日、観測値、`cause` を見る。一時的な失敗なら次の実行で解消する。解消しなければ下の判断を登録する |
| `price_split_delay_suspected` | 3 時間後と翌朝 8:00 の自動再試行を待つ |
| `price_split_delay_exempted`、`price_exempted` | 提供元の修正を待つ。解消後に必要なら訂正する |
| `price_long_hold`、`price_long_hold_weekly`、`price_repeated_exclusion` | 銘柄を調べ、補正表に補正、`accept`、`hold` のいずれかを登録する。未照合の長期保留なら `price_unverified` と同じ判断を登録する |
| `price_store_unreviewed`、`price_build_incomplete` | 初回構築時のみ。切替手順の第 4 節 |
| `price_store_corrupt` | `sql/write_failures.sql` と監査を確認する。ストアを手で書き換えない |
| `benchmark_divergence`、`benchmark_invalid` | 1475.T などの値を確かめ、誤りなら補正表に登録する。指数は `"1475.T"` の形で書く |
| `benchmark_missing` | その実行で受け入れた応答に当日足がない。`index-report` を見て再試行を待つ。`unverified.active` に載っていれば下の判断を登録する。既知の欠損日は `accept_missing` に登録する |

補正表の各項目には `code`、`type`、`note` を書く。確認済みなら `verified: true` と `evidence` を付ける。未確認の項目は `note` に「未確認」と書き、`evidence` を付けない。変更は次の価格更新で反映される。

除外理由 `legacy_only` は、上場廃止を根拠に旧データ扱いにした銘柄が廃止日以降の対象に現れ、全期間の履歴を取得できなかったことを示す。上場廃止一覧と対象銘柄を確かめる。履歴が揃えば次の実行で通常の銘柄に戻る。

未照合が解消しないときは、`unverified.active` の `code` と `id` を使って判断を 1 件登録する。`evidence` は必須。

```yaml
  - code: "7203"
    type: keep_stored        # 保存値を採る。取り直した値を採るなら accept_refresh
    mismatch: "m0123456789ab"
    note: "提供元の一時的な誤配信"
    evidence: "確認した資料"
```

`accept_refresh` は検査で拒否された取り直しを受け入れる。受け入れた値が隔離の条件に当たれば、続けて隔離される。登録後の実行で `unverified.resolved` に載ることを確かめる。観測値が変わると識別子も変わるので、登録し直す。

### 指標（[契約](../contracts/adr006_engine.md)）

| コード | 対応 |
|---|---|
| `metrics_missing`、`candle_errors` | `quality` の欠損列と失敗銘柄を見る |
| `metrics_missing_exceeded`、`candle_errors_exceeded` | `metrics-report` を見て原因を直し、`recover` で再実行する |
| `projection_missing`、`projection_over_budget`、`projection_invalid` | `history_quality` の `worst_day` などを見る。隔離と未照合の行数は `blocked` に出る |
| `catalog_mismatch` | `sql/metric_sets.sql` の有効セットとリポジトリのカタログを照合する。切替直後なら `regenerate` を進める |

### イベント（[契約](../contracts/adr006_events.md)）

`quality` の `events` か `events/event_manifest.json` で提供元ごとの状態を見る。

| コード | 対応 |
|---|---|
| `events_blocked` | 提供元がアクセスを拒否している。下記の正規経路を用意する。それまで止めるならリポジトリ変数 `EVENTS_DISABLED_SOURCES=kabutan` |
| `events_partial`、`events_unavailable`、`events_truncated` | 障害か画面構造の変更かを調べる。復旧後 10 日以内なら訂正で取り直せる |
| `events_job_failed` | イベント段の子プロセスが異常終了したか上限を超えた。`quality` の `events.events_failure` と、`Run daily` ステップのログの `events stage failed` を見る。上限は `config/pipeline.yaml` |
| `events_contract_violation` | 実装の不具合。修正して再実行する |

正規経路を使うには、接続先のホストを `config/data_sources.yaml` の `authorized_hosts` に登録し、`<SRC>`（`KABUTAN` か `TDNET`）ごとに設定する。

- 変数 `EVENTS_<SRC>_ENDPOINT` または secret `EVENTS_<SRC>_FEED_URL`
- 変数 `EVENTS_<SRC>_AUTH_HEADER_NAME` と secret `EVENTS_<SRC>_AUTH_HEADER_VALUE`

取得方法は `config/events.yaml` の `mode`（`auto`、`import`、`direct`）で選ぶ。`EVENTS_IMPORT_DIR` は手元の実行でだけ使える。

### ユニバース（[契約](../contracts/adr006_selection.md)）

| コード | 対応 |
|---|---|
| `universe_gate_failed` | `sr fetch monthly_candidate <YYYY-MM> c.zip` で `evidence.csv` と `manifest.json` を見る。妥当なら `gh workflow run monthly.yml -f slot_id=monthly:<YYYY-MM>-01 -f mode=recover -f approve=<candidate_sha256>` |
| `universe_fetch_carried`、`universe_prev_missing` | `evidence.csv` を見る |
| `monthly_stale`、`monthly_expired`、`monthly_missing` | 月次を復旧する。間に合わなければ `config/universe.yaml` の `freshness.override` に `start`、`end`、`reason`（最長 10 営業日）を書く |
| `monthly_override` | 解除期間が切れる前に月次を復旧する |
| `patch_stale` | パッチを復旧する |
| `delisted_source_stale`、`delisted_unavailable` | JPX のページ変更を疑う。正当な掲載取消は `delisted.acknowledged_removals` に `"コード@YYYY-MM-DD"` で登録する |
| `delisted_excess_removal` | 上場廃止一覧の解析結果を確かめる |

確定済みの月次は `-f replace=<sha256>`、パッチは `-f force=true` で作り直す。過去日を指定するときは `mode=recover` も付ける。

### 配布と保存（[保存契約](../contracts/adr006_storage.md)）

| コード | 対応 |
|---|---|
| `mirror_*_failed` | 保守が毎日再送する。急ぐなら `gh workflow run maintenance.yml -f only=mirror_resend` |
| `mirrors_all_failed`、`publish_failed`、`snapshot_failed`、`bundle_failed` | `recover` で再実行すると欠けた成果物だけを作る |
| `input_invalid` | 詳細の違反内容を直す |
| `storage_conflict` | 同時実行か古い digest。`sr status --date` で取り直す |
| `storage_error` | `sql/write_failures.sql` と Supabase、R2 の状態を見る |
| `storage_capacity_warning` | 8GB 以上。9GB 以上ではバンドル保持が 245 営業日に縮む。`sql/storage_usage.sql` で内訳を見る |
| `storage_capacity_exceeded` | `gc` を実行するか `limit` を減らす |
| `gc_backlog`、`gc_partial_failure` | 次回に持ち越される。続くなら `sql/storage_history.sql` を見る |
| `gc_limit_exceeded` | 何も消していない。`only=gc` か `only=mirror_cleanup` の試行で対象を確かめる |
| `audit_mismatch` | 欠損した実体を特定し、訂正か再生成で作り直す |
| `audit_unowned` | 所有者のない実体。旧領域なら切替手順の第 8 節 |

### 運用（[契約](../contracts/adr006_ops.md)）

| コード | 対応 |
|---|---|
| `missing_days`、`slot_missed` | `recover` で復旧する。置換が途中の過去日は `regenerate` |
| `calendar_expiring` | 第 5 節のカレンダー更新 |
| `config_drift` | 期限切れの機能フラグ、監視設定のずれ、無効な workflow、読めない保持規則のいずれか |
| `signup_enabled` | Supabase Auth の新規登録を無効にする |
| `issues_stale` | 90 日以上更新のない Issue を更新するか閉じる |
| `maintenance_task_failed` | `detail.failed_tasks` を見る。Drive の削除失敗はフォルダの所有者を確かめる |
| `preflight_failed` | 添えられた理由と詳細を直す。データ源台帳の `review_by` 超過もここに出る |
| `invalid_request` | 入力、対象期間、Re-run の有無を確かめる。当日分の価格は 15:45 JST より前には取り込めない |
| `timeout`、`cancelled` | `interrupted_in` で止まった段を見る（第 2 節）。自動再試行か `recover`。止めたままにするなら第 2 節の手順 |
| `stale_run` | 実行記録か枠が閉じられずに残った。`close` のログを見て、自動再試行か `recover` |
| `unexpected_skip`、`internal_error` | ログを保存して実装を直す |

## 5. 定期作業と変更

- **予定の変更**: `config/schedule.yaml` を編集し、`uv run python -m stockradar.ops.schedule generate` を実行する。マージ後にディスパッチャを配備し、`uv run python -m stockradar.ops.healthchecks sync --apply` を実行する。
- **カレンダー**: 収録は実行時点の約 1 年先まで。半年ごとに `generate` とディスパッチャの配備を行い、`exchange-calendars` も更新する。
- **ディスパッチャの配備**: `workers/github-cron-dispatcher` で `../web-ui-static/node_modules/.bin/wrangler deploy`。止めるときは `--var DISPATCH_DRY_RUN:true` を付け、`fallback_dispatch.yml` も無効にする。
- **機能フラグ**: `config/feature_flags.yaml`。削除を止めるには `gc_mode: dry_run`。
- **secret の追加**: `config/secrets_registry.yaml` と `.env.example` に登録する。
- **履歴の書き出し**: `sr projection --out x.parquet --start <day> --end <day> --codes 7203,6758`（`.csv` も可）。

### 指標セットの切替

1. 新しいカタログを `src/stockradar/metrics/catalog_bind.py` の `CANONICAL_YAML_NAMES` に登録し、Web バンドルに対応させる。現在バンドルを作れるのは `metric_set_v1_1` だけ。
2. `sr catalog-sql <fingerprint> --out seed.sql` を実行して shadow として登録する。
3. `gh workflow run derived_backfill.yml -f set_id=<id>` で計算と欠落検査を試し、`-f apply=true` を付けて全日分揃うまで繰り返す（1 回 60 日）。
4. `sql/metric_sets.sql` で確かめ、`sql/activate_metric_set.sql` で切り替える。
5. `regenerate` で入力、配布物、バンドルを作り直す。

## 6. Web（[契約](../contracts/adr006_web.md)）

- 配備と切戻し: `gh workflow run deploy_web.yml -f action=deploy|rollback`。CSP で表示が壊れたら `-f csp_mode=report-only` で配備できる。
- 終了コード 2 は未配備、3 は自動で切戻し済み、4 は切戻し失敗で手動対応が必要。
- 切替前の BFF へ戻すときだけ `sql/web_rollback_grants.sql` を使い、新版に戻すときに `sql/web_restore_grants.sql` を実行する。
- 障害は BFF のログを `request_id` で探す。
- 利用者設定は `sql/preferences_history.sql` で調べ、`sql/restore_preferences.sql` で戻す。
