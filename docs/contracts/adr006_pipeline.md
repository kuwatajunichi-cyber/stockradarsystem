# ADR-006 実行経路の契約

日次・月次・保守・再生成・移行の各ジョブを組み立てる層の契約。
実装は `src/stockradar/pipeline/`、入口は `scripts/stockradar.py`、設定は `config/pipeline.yaml` と `config/feature_flags.yaml`。
決定の背景は [ADR-006](../adr/adr-006-pipeline-rebuild.md)、運用手順は [adr006_runbook.md](../operations/adr006_runbook.md) を参照。

各部品の契約: [価格](adr006_prices.md)、[計算](adr006_engine.md)、[イベント](adr006_events.md)、[銘柄選定](adr006_selection.md)、[保存](adr006_storage.md)、[起動と配布](adr006_ops.md)、[Web](adr006_web.md)。

## 1. 入口と結果

workflow と手元の実行は同じ CLI を使う。workflow は引数を渡すだけで、判断を持たない。

- 標準出力に `{"status", "reasons", "detail"}` の JSON を 1 行出す。GitHub Actions では同じ内容を実行サマリーにも書く。ログは標準エラーへ直接出す。
- 状態は `success`、`degraded`、`failed`。理由コードは `src/stockradar/core/outcome.py` の `REASONS` に登録されたものだけを使い、最も重い理由で状態が決まる。
- 複数の段を持つ処理は、期待する段の一覧と照合する。欠けた段と想定外の段は `unexpected_skip`（failed）。段ごとの結果は `detail.stages` に入る。
- 一部の段だけが `already_complete` や `check_skipped` のとき、その理由は段の記録にだけ残す。
- 想定外の例外は `internal_error`、成果物の段の中ではその段の理由コードにする。エラー文から URL と資格情報らしい部分を伏せる。

| 終了コード | 意味 |
|---|---|
| 0 | `success` または `degraded` |
| 1 | 先頭の理由が `invalid_request` または `preflight_failed` |
| 2 | その他の失敗。引数の構文誤り（argparse）も 2 |

日付は `YYYY-MM-DD`。真偽値の引数は `--x` と `--x=true` の両方を受け付ける。

## 2. コマンド

| コマンド | 内容 | workflow |
|---|---|---|
| `run <daily\|patch\|monthly\|maintenance>` | 予定ジョブを 1 プロセスで実行 | `daily.yml`、`daily_universe_patch.yml`、`monthly.yml`、`maintenance.yml` |
| `close <job>` | 同じジョブで閉じ損ねた実行を閉じる（第 3.2 節） | 予定ジョブと `regenerate.yml`、`derived_backfill.yml` |
| `regenerate <action>` | 再生成、訂正、復元、移行 | `regenerate.yml` |
| `backfill --set-id` | shadow セットの snapshot 作成 | `derived_backfill.yml` |
| `prune-releases` | 退避済みの `daily-*` release を削除 | なし |
| `preflight [workflow] [--live]` | 事前検査 | `test.yml` |
| `status [--date]` | 欠損、未再生成の日、現行ストアの sha256（`stores`）、digest | なし |
| `fetch <kind> <slot> <out>` | 保存物の取り出し | なし |
| `projection --out` | 履歴投影の書き出し | なし |
| `catalog-sql <fingerprint> --out` | 指標セット登録用 SQL の生成 | なし |

実行場所の制約:

- GitHub Actions の外では、予定ジョブは `--mode replay` だけを受け付ける。`close` は GitHub Actions 上に限る。
- 手動ジョブ（`regenerate`、`backfill`、`prune-releases`）は既定で試行し、`--apply` を付けたときだけ書き込む。
- `regenerate` と `backfill` の Actions 上の `--apply` は main に限る。手元からの `--apply` も受け付けるが、排他グループと実行記録の対象外になるため、本番では workflow を使う。`prune-releases` は手元から実行する。

## 3. 予定ジョブの開始と終了

1. 入力から予定枠を決める（[adr006_ops.md](adr006_ops.md) 第 5 節）。
2. 枠を確保する。確保できなければ記録も通知もせずに終える。先行実行が保持中ならその結論を待ち、完了済みなら成功、拒否なら `invalid_request` を返す。
3. 実行記録を作り、事前検査を行う。失敗したら本処理を起動しない。
4. 本処理を実行する。
5. 結果を確定する。以後に届いた取消は結果を変えない。
6. 実行記録を閉じ、枠を解放し、通知する。記録に失敗しても枠の解放と通知は行う。

- 開始時の例外も終了処理が扱う。結果が空なら `unexpected_skip`。取消と期限切れは第 3.1 節、プロセスが途中で消えた場合は第 3.2 節に従う。
- GitHub の Re-run は `invalid_request` で拒否する。
- 完了済みの枠に対する月次の `--replace` と patch の `--force` は、枠を確保せず実行記録だけを残す。main 上の新しい起動に限る。
- `--only` を付けた保守は臨時実行とし、枠を確保せず、通知もせず、実行記録だけを残す。`slot_id` は受け付けない。`run_date` を省くと予定時刻を過ぎた直近の枠の日を対象にする。書き込む実行は main 上の新しい起動に限る。
- DB に残す詳細は 16,000 文字まで。超える場合は段ごとの状態と理由だけにする。

### 事前検査

`preflight.static` は設定と環境変数だけを、`preflight.check` は加えて保存層を読む。どちらも書き込まない。

| 検査 | 対象 |
|---|---|
| 設定、保持台帳、機能フラグ、カタログ | 全 workflow |
| データ源台帳 | 外部データを使う workflow（regenerate は yfinance と jpx） |
| 価格設定と補正表 | daily、monthly、regenerate |
| 定時起動が日足の確定時刻（15:45 JST）以降 | daily |
| 選定設定 | daily、patch、monthly、regenerate |
| イベント設定と XLSX テンプレート | daily、regenerate |
| 有効な指標セットとカタログの一致 | fallback 以外 |
| 価格・指数ストアの存在 | daily、regenerate（再生成と訂正）、backfill |
| 有効な配布先の資格情報 | daily、monthly、maintenance、regenerate の書込み実行 |
| その日のユニバース | daily、patch |

失敗は `preflight_failed` に原因の理由コードを添えて返す。

### 3.1 取消と期限

対象は予定ジョブ 4 種と `regenerate`、`backfill`。制御は `core/interrupt.py` の 1 か所にあり、CLI が実行ごとに設置する。

- SIGINT と SIGTERM を同じ取消として扱う。workflow の実行ステップは `exec python ...` で起動し、シグナルを Python へ直接届ける。
- 中断は `BaseException` を継ぐ `Interrupted` で伝える。段ごとの `except Exception` では捕まらず、イベント段の代替も起こさない。
- 取得と計算の最中は直ちに中断する。確定 1 件（保存層の書込み 1 回、配布 1 回、削除の 1 まとまり、枠の確保）の最中は、その 1 件が終わるまで遅らせる。
- 中断の事実は消えない。例外が途中で握りつぶされても、各段・各タスク・各読み書きの前の確認で再び中断する。
- CLI が保存層、配布、旧データの読取口を `pipeline/guard.py` で包む。分類のないメソッドは書込みとして扱う。
- 中断後は新しい確定も配布も始めない。中断前に確定した成果物は残り、次の実行が残りを作る。

| 事象 | 結果 | 終了コード |
|---|---|---|
| 結果の確定前の取消（どの段でも） | `cancelled` | 2 |
| 内部期限の超過（events 以外） | `timeout` | 2 |
| イベント段の異常終了・期限超過 | `events_job_failed` で続行 | 0 |
| 結果の確定後の取消 | 確定した結果のまま | その結果による |

詳細には中断した段（`interrupted_in`）と、受けたシグナル（`signal`）か期限（`deadline`、`limit_seconds`）を残す。

| ジョブ | 内部期限（分） | 実行ステップ（分） | ジョブ（分） |
|---|---|---|---|
| daily | prepare 55、events 25、finalize 25 | 110 | 120 |
| patch | 13 | 16 | 20 |
| monthly | 135 | 140 | 150 |
| maintenance | 75 | 80 | 90 |
| regenerate、backfill | なし | 110 | 120 |

- 内部期限は `config/pipeline.yaml` の `deadlines`。正の整数で、予定表の `timeout_minutes` より短いことを事前検査で確かめる。daily の prepare は開始処理を含む。
- 実行ステップの期限に達すると GitHub が SIGINT を送るので、プロセスが応答できれば `cancelled` になる。

### 3.2 強制終了後の後始末（close）

CLI は実行状態を `$RUNNER_TEMP/stockradar-<workflow>-<run id>-<attempt>.json` に書く。一時ファイルに書いてから置き換える。段階は `running` → `decided`（結果を保持）→ `closed`。

workflow は実行ステップの後に `close` を置く。`(failure() || cancelled()) && steps.setup.outcome == 'success'` のときだけ動き、取消は別のステップの `cancelled()` で判定して渡す。

- `closed` なら何もしない。何度呼んでも記録と通知は 1 回まで。
- `decided` なら保持した結果で閉じる。
- `running` なら、取消は `cancelled`、実行ステップの期限に達していれば `timeout`、それ以外は `internal_error` で閉じる。詳細に `closed_by: close` を入れる。
- ファイルがないか読めないときは、実行中の実行記録と、この実行が確保した枠を DB から探す。理由は取消なら `cancelled`、それ以外は `preflight_failed`。DB にも何もなければ通知だけを行う。
- 重複実行、Re-run、main 以外からの実行は記録も通知もしない。手動ジョブと臨時実行は実行記録だけを閉じる。
- 閉じられたとき、閉じる必要がないときは終了コード 0。記録や解放に失敗したら `storage_error`（2）。入力不正は `invalid_request`（1）。
- 依存の導入に失敗したときと `close` が失敗したときは、予定ジョブの workflow が curl で失敗を通知する。`mode=replay` と臨時実行では通知しない。

## 4. 日次

| 種別 | 動作 |
|---|---|
| `normal` | 未確定の成果物だけを作る |
| `recover` | `normal` と同じ。過去日の復旧に使う |
| `replay` | 共有領域に書かない。出力は `run_artifact` だけ |

休場日は `market_closed` で成功する。

### 4.1 prepare

1. `daily_input` が確定済みなら、計算せずに finalize へ進む。
2. 入力がないのに旧入力や成果物がある日は `invalid_request`。
3. ユニバースを解決し、指数と価格を更新する。現在時刻はここで 1 回だけ決めて両方に渡す。対象日の日足が未確定なら `invalid_request`。失敗したら共有領域に書かず、報告を `run_artifact` に残す。
4. 更新したストアを CAS で確定し、その世代を最長 `pin_days`（90 日）保護する。
5. 第 4.5 節の入口で入力を作り、指標を計算する。`quality_gate_enforce_from` より前の日は、欠損率とローソク足例外の判定を記録だけにする。

`--approve-exclusions N` は、その日に限り N 件までの価格除外を許す。

### 4.2 events

イベント列を付け、キャッシュを保存する。本番と手元の実行（`production.build`）は `enrich` を子プロセスで動かす。実行器は `Deps.events_executor` で差し替えられ、Fake の提供元を使うテストは同じプロセスで動かす。

- 上限は 25 分（`deadlines.daily.events`）と 3,072MB（`events_process.memory_mb`）。Linux では `RLIMIT_DATA` と常駐量の監視、Windows ではジョブオブジェクトで掛ける。
- 子へ渡す環境変数は `EVENTS_` で始まるものと、OS と Python の動作に要る最小限だけ。子は `.env` を読まない。
- 受け渡しは一時ディレクトリの JSON、CSV、バイト列で行う。保存層の読み書きはすべて親が行う。
- 子の異常終了（`enrich` が送出した例外、メモリ超過、不正な受け渡し内容を含む）と期限超過に限り、対象行を `unavailable` にして `events_job_failed` で続行する。原因は詳細と品質記録の `events_failure` に残す。
- `enrich` が正常に返した失敗の結果は、そのまま finalize が扱う。親の保存層の失敗は実行全体の失敗にする。
- 取消と期限超過では子をプロセスグループごと止める。親が強制終了されたときも子は終わる。

### 4.3 finalize

入力を検査して確定し、その入力から成果物を作る。

- 入力の検査: 必須列、1 行以上、全行が対象日、コードが一意で空でない、銘柄名が空でない（違反は `input_invalid`）。イベント段が銘柄集合を変えたら `events_contract_violation`。
- 品質記録を先に置き、入力の sha256 で結び付ける。
- 入力の meta: `version`、`origin`、`set_id`、`catalog`、`price_store_id`、`index_store_id`、`input_fingerprint`、`rows`、`market_context`、`reasons`、`event_coverage`、置換時は `replaces`。
- `input_fingerprint` は、使った銘柄の価格、指数、カタログ、対象日の論理ハッシュ。

| 段 | 成果物 | 対象期間 | 失敗時 |
|---|---|---|---|
| `quality` | `quality` | 全日 | `storage_error`。欠けていれば meta から作り直し `audit_mismatch` |
| `snapshot` | `snapshot_only` | 全日 | `snapshot_failed` |
| `publish` | `published_csv`、`published_xlsx` | 当月 + 3 か月 | `publish_failed` |
| `mirrors` | ミラー配布 | 同上 | 一部失敗は degraded、全滅は `mirrors_all_failed` |
| `bundle` | `web_asof` | 直近 300 営業日 | `bundle_failed` |

- 各段は独立に進む。`publish` が失敗したときだけ `mirrors` を飛ばす。期間外の段は `check_skipped`。
- 成果物は入力 ID を記録する。全段が成功したらストア世代の保護を外す。
- 入力のカタログが有効なセットと違えば `catalog_mismatch`。

### 4.4 冪等性と等価性

- 同じ日の再実行は確定済みの入力を使い、欠けた成果物だけを作る。通常の実行は確定済みの内容を置き換えない。
- 本番、手元、テストは同じ `run_daily` を通る。後段は常に CSV を読み直した表を扱い、イベント段を子プロセスで動かしても同じプロセスで動かしても結果は一致する。
- 実行ごとの付随物は `run_artifact` の `<workflow>-<run id>-<attempt>/<name>`（手元では `local-<乱数>/<name>`）。

| 名前 | 内容 |
|---|---|
| `price-report`、`index-report`、`metrics-report` | 失敗時の報告 |
| `events/*` | イベント処理の付随物 |
| `input`、`quality`、`xlsx`、`price-store`、`index-store`、各派生部品 | replay の出力 |
| `price-build`、`index-build` | 移行時の構築報告（指数は失敗時だけ） |

### 4.5 計算入力

`pipeline/inputs.py` の `load_day` が、ある 1 日分の価格、ベンチマーク、使えない銘柄とその理由（`absent`、`no_bars`、`quarantined`、`unverified`）を返す。日次、再生成、訂正、`backfill`、バンドル生成はすべてここを通し、ストアからの直接の読込はテストで禁止する。

- 同じストアと同じ日からは、経路や一括処理の区切り方によらず同じ入力ができる。
- バンドル生成は入力が使ったストアから読み直す。入力にある銘柄が使えなければ `input_invalid`。
- 複数日の事前計算はキャッシュに限る。ベンチマークの権利イベントで期間を区切り、銘柄ごとの権利イベント前の系列も候補に持つ。一致しなければその場で計算する。

## 5. XLSX

`pipeline.render.render_xlsx(csv, day)` が `config/render_sheet.yaml` とテンプレートから作る。

- 名前定義 `headerAnchor` の行を見出しとし、その下に書く。テンプレートに残った値は消す。行が足りなければ書式と条件付き書式を延ばす。
- 見出しやソート列が CSV になければ `input_invalid`。
- 文字列は数式として解釈させない。リンクは `config/link_policy.json` を通るものだけを付ける。
- シート保護はパスワードなし。同じ入力からは同じバイト列を返す。

## 6. その他の予定ジョブ

- **patch**: `selection.run_patch`。replay はメモリ上だけで作り直す。
- **monthly**: 開始時の時刻を渡して `selection.run_monthly` を実行し、保持期間内ならミラーへ配る。`--approve` と `--replace` は [adr006_selection.md](adr006_selection.md) に従う。
- **maintenance**: [adr006_ops.md](adr006_ops.md) のタスクに次を加える。`--only` で絞ったタスクは周期に関係なく実行し、削除は `--cleanup apply` のときだけ行う。`--force` は全タスクの周期を無視する。replay は全体を読取だけにし、`--cleanup dry_run` は削除だけを試行にする。

| タスク | 周期 | 内容 |
|---|---|---|
| `gaps` | 毎日 | 欠けた成果物があれば `missing_days` |
| `history_quality` | 毎日 | 新しい snapshot があれば全期間の投影を計算し `history_quality` に記録。直近 5 日を snapshot と比べる |
| `audit` | 毎週月曜 | 索引と実体の照合 |
| `capacity` | 毎日 | 容量判定 |
| `gc` | 毎日 | 削除 |

`gaps` は `recover_enabled_from` 以降かつ公開期間内の営業日と、置換が途中で止まった過去日を調べる。

## 7. 再生成と訂正

確定済みの内容を置き換えられるのはこの入口だけ。入力を先に置き換え、続けて全成果物を揃える。途中で止まった日は、同じ操作か次の日次実行が残りを揃える。

### 7.1 regenerate

- 対象は、旧入力・入力・派生台帳にある日のうち、入力がない日、別のカタログで作った日、置換が途中の日。古い順に 1 回 10 日まで。
- 書込みは営業日の 11:30〜18:30 JST を拒否する。1 日 12MB 分の容量余裕がなければ `storage_capacity_exceeded`。
- 銘柄と銘柄名は元の入力から取り、現在の価格ストアで計算する。
- 欠落検査は `regenerate`、`--keep-prices` の `correct`、`backfill` で共通。元の行が 10 行以上欠ければ `price_exclusions_exceeded`（`lost_count` と先頭 50 件の `lost_reasons`）。9 行以下は銘柄ごとの理由を `quality.lost_reasons` に残す。理由は第 4.5 節の 4 種、計算側の除外理由（`no_bar_on_run_date` など）、`not_computed`。使える系列が 1 つもなければ `input_invalid`。
- イベントは `carry_over` で引き継ぐ。
- 元の入力が見つからない日があれば `input_invalid`。
- 配布物は同じパスで上書きする。元の CSV は `legacy_input` に残る。
- 最初に失敗した日で止まる。対象がなければ `already_complete`。
- 試行は計算と欠落検査までを行う。

### 7.2 correct

`--date` と `--expected`（現行入力の sha256）が必須。

- 既定ではその日のユニバースから価格を取り直す。`--keep-prices` では元の銘柄と現在のストアを使い、第 7.1 節と同じ計算と欠落検査を行う。
- 内容が変わらなければ入力はそのまま。
- `--expected` が直前の訂正の置換元と一致すれば、その訂正の残りを揃える。それ以外の不一致は `storage_conflict`。
- 試行は digest の照合だけを行う。

### 7.3 restore

`--generation` と `--expected`（現行世代の digest）で、猶予中の旧バンドルを現行に戻す。戻した日は欠損として報告され、次の `regenerate` で再び置き換わる。

### 7.4 backfill

shadow セットに限り、`daily_input` があって snapshot がない日を 1 回 60 日まで作る。品質判定は記録だけにする。欠落検査は第 7.1 節と共通で、欠けた行は結果の `lost_reasons` に出す。最初に失敗した日で止まる。試行も同じ計算と検査を行う。

## 8. 移行

各段は冪等で、途中から再実行できる。

| action | 内容 |
|---|---|
| `migrate-import` | 旧月次（月ごとに最後の確定分）、`import_from`（2026-07-02）以降の旧 CSV、release 資産を取り込み、読み戻して照合する。旧台帳にない分は release 資産で補う。上場廃止の初期一覧を保存する |
| `migrate-build` | 指数と価格のストアを作る。対象は旧入力の全銘柄と最新月次の core。旧キャッシュは固定キー、各月の最終世代、現行を使う。確定済みの最後の営業日までを取り込む |
| `migrate-rebuild` | `--expected`（現行の価格ストアの sha256）を指定して両方のストアを作り直す。移行完了前で `daily_input` がない間に限る |
| `migrate-complete` | ストア、上場廃止一覧、全月次、旧公開台帳と派生台帳の全日の入力が揃い、旧データ扱いの検査を通れば移行完了の印を付ける。この印が付くまで旧領域は削除できない |

- 旧実体のハッシュ不一致は `storage_error`、形式不正は `input_invalid`。
- 構築と作り直しは、試行を含めて最初に `import_from` 以降を網羅する上場廃止一覧を JPX から取得する。取得できなければ価格を取りに行かず `preflight_failed`。試行は銘柄数、対象の最終日、一覧の識別子、旧キャッシュを返す。
- 一覧とストアは、両ストアを作れた後に保存する。`price_build_incomplete` などの失敗では `run_artifact` の報告だけを残す。
- `migrate-rebuild` は、`--expected` の欠落、完了後、`daily_input` がある場合、ストアがない場合に `invalid_request`。不一致は `storage_conflict`。現行ストアがその `--expected` を置き換えたものなら `already_complete`。meta は `origin=rebuild` と `replaces`。
- 完了検査は、旧データ扱いの全銘柄について、根拠の一覧があり廃止日が保存済みの一覧と一致すること（`legacy_basis:<code>`、一覧の範囲不足は `delisted_list:coverage`）と、確定済みの最後の営業日にパッチを作った場合の対象銘柄（`preview_patch`）に含まれないこと（`legacy_in_universe:<code>`）を確かめる。不足は `preflight_failed` の `problems` に出す。
- release 資産は `<dir>/<tag>/<asset>` で渡す。workflow が自動で取得する。タグごとに `archive/releases/<tag>` へ退避する。
- `prune-releases` は移行完了後、全 `daily-*` の資産が退避物と一致するときだけ削除する。1 件でも食い違えば何も消さない。

## 9. 読取コマンド

- `projection` は有効なセットの確定済み全日 × 最新月次の core を `.csv` か `.parquet` に書く。隔離や未照合の開始日より前は値を出し、開始日以降は理由 `quarantined` か `unverified` の空行にする。保守の `history_quality` も同じ入力を使う。一時ファイルに書いてから置き換える。
- `catalog-sql` は DB に接続しない。生成した SQL は shadow として登録し、再実行しても何も変えない。

## 10. 機能フラグ

`remove_after` を過ぎたフラグは保守処理が `config_drift` で報告する。

| フラグ | 意味 |
|---|---|
| `bundle_columnar_encoding` | バンドルを列指向 JSON で書く |
| `quality_gate_enforce_from` | 指標の品質判定を有効にする最初の日 |
| `recover_enabled_from` | 手動復旧と欠損検知の対象となる最初の日 |
| `gc_mode` | `apply` か `dry_run`。`dry_run` なら削除は常に試行 |

## 11. 検証

`.github/workflows/test.yml` が Secrets なしで次を実行する。

| ジョブ | 内容 |
|---|---|
| `lint` | ruff、mypy |
| `policy` | actionlint、gitleaks、混入検査、workflow と secret の方針、予定表の生成差分、容量予測、全 workflow の事前検査 |
| `pytest` | `unit`、`job_integration`、`smoke` |
| `postgres` | 全 migration を適用した実 Postgres での `postgres_integration` |
| `workers` | Worker の単体テスト、ビルド、ブラウザ E2E、配備の試行 |

- 全テストにマーカーが必要。テストは資格情報を外し、外部通信を遮断して動く。
- 依存は `uv.lock` で固定し、CI と本番が同じ action で導入する。Actions はコミット SHA で固定する。
- 実 DB と E2E は CI だけで動かし、本番実行の事前検査には含めない。
- 実行経路のテストは `tests/adr006/test_pipeline_*.py`、`tests/adr006/test_ci_workflows.py`、`tests/postgres/test_pipeline_e2e.py`。
- 取消と期限のテストは `tests/adr006/test_interrupt.py`、`test_cancel_workflow.py`（workflow の条件式を評価して模擬する）、`test_events_process.py`（子プロセスと Linux 上の実シグナル）。
