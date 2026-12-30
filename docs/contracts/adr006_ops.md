# ADR-006 起動・予定枠・通知・配布・保守

予定に基づく起動、予定枠の確保、監視通知、ミラー配布、保守確認（K4）の契約。
実装は `src/stockradar/ops/`、`workers/github-cron-dispatcher/`、`supabase/migrations/040_adr006_scheduled_slots.sql`。
設定は `config/schedule.yaml`、`config/distribution.yaml`、`config/secrets_registry.yaml`。
具体的な時刻と期限は生成文書 [schedule.md](../operations/schedule.md) を参照。

## 1. 共通

- 結果は `core.outcome.Outcome`（`success` / `degraded` / `failed` と理由コード）。
- 入力不正は `PipelineError("invalid_request")`、資格情報の不足は `PipelineError("preflight_failed")`。
- 時刻はタイムゾーン付きの `datetime`。naive な値は `ValueError`。
- `env`、`http`、`github`、`mirrors`、`schedule`、`now` などの任意引数は差し替え用。省略時は本番の設定と通信を使う。

| CLI | 出力 | 終了コード |
|---|---|---|
| `python -m stockradar.ops.fallback` / `.healthchecks` / `.dist` / `.checks` | 標準出力に `Outcome` の JSON 1 行 | 0 成功・縮退、1 入力不正・事前検査失敗、2 その他の失敗 |
| `python -m stockradar.ops.schedule` / `.policy` | テキスト | 0 正常、1 入力不正、2 差分・違反あり |
| `python -m stockradar.ops.runlog` | 子プロセスの出力 | 子プロセスと同じ。124 タイムアウト、127 起動不能 |

## 2. workflow との取り決め

対象は `daily.yml`、`daily_universe_patch.yml`、`monthly.yml`、`maintenance.yml`。いずれも `workflow_dispatch` だけで起動する。

### 2.1 入力

| 入力名 | 値 | 自動起動時 |
|---|---|---|
| `slot_id` | `<job>:YYYY-MM-DD`。`<job>` は `monthly` / `patch` / `daily` / `maintenance`。日付は予定時刻の UTC 日付 | 必ず渡す |
| `run_date` | `YYYY-MM-DD`。`slot_id` の日付と一致させる | 必ず渡す |
| `mode` | `normal` / `recover` / `replay` | `normal`（予定から 24 時間未満）か `recover` |

- 3 つとも `required: false`、既定値は空文字にする。`mode` を choice にする場合は空文字を選択肢に含めて既定にする。既定を `normal` にすると、種別を指定しない過去日の手動実行が `replay` にならない。
- 自動起動はこの 3 つ以外を渡さない。追加の入力は任意にする。
- 手動の `recover` でも `slot_id` を指定する。`run_date` だけでも枠は確保できるが、`run-name` に枠 ID が入らず Worker から見えない。

### 2.2 run-name

形式は `<job> [<slot_id>]`（例: `daily [daily:2027-01-04]`）。`mode=replay` のときは `(replay)` を付ける。

```yaml
run-name: daily [${{ inputs.slot_id }}]${{ inputs.mode == 'replay' && ' (replay)' || '' }}
```

Worker と予備起動は、`main` 上の `workflow_dispatch` で、`display_title` に `[<slot_id>]` を含み `(replay)` を含まない実行だけをその枠の実行と数える。

### 2.3 その他の要件

- 排他グループは予定表の `concurrency_group`（`stockradar-<job>`）を文字列のまま書き、`cancel-in-progress: false` にする。`regenerate.yml` は `stockradar-daily` を共有する。
- 予定 workflow のジョブは 1 つにし、`exec python scripts/stockradar.py run <job>` を呼ぶ。`always()` で動く後続ジョブは置かない。
- 期限は、内部期限（`config/pipeline.yaml` の `deadlines`）< 実行ステップ < ジョブ ≦ 予定表の `timeout_minutes` の順にする。確保の有効期間は `timeout_minutes` + 30 分。
- 確保は事前検査より前に行う。終了の記録と通知は同じプロセスが成否にかかわらず行う。
- 実行ステップの後に、失敗か取消のときだけ動く `close` ステップを置く。閉じ損ねた実行だけを閉じる（[adr006_pipeline.md](adr006_pipeline.md) 第 3.2 節）。`close` には保存層と通知の資格情報だけを渡す。
- 依存の導入か `close` が失敗したときは、最後のステップが curl で本体 check へ `/fail` を送る。
- `degraded` は終了コード 0 で終える。重複実行は先行する実行と同じ結論で終える。
- トップレベルに `permissions: {contents: read}` を置く。書込権限は `fallback_dispatch.yml` のジョブ単位の `actions: write` だけを許す。
- `fallback_dispatch.yml` の cron は `20 1,13 * * *`。ほかの workflow に `schedule` を置かない。
- `maintenance.yml` には `actions: read`、`issues: read` と `GITHUB_TOKEN` を渡す。
- `actions/upload-artifact` には `retention-days` を付ける。

`python -m stockradar.ops.policy check` が、入力名、`run-name`、排他グループ、権限、タイムアウト、cron、保持日数、廃止 workflow、secret 台帳との一致を検査する。

## 3. 予定表（`ops.schedule`）

```python
load_schedule() -> Schedule
parse_schedule(raw) -> Schedule
generate(sched=None, root=None, horizon=None) -> list[str]
check(sched=None, root=None) -> list[str]
healthchecks_config(sched) -> dict
run_name(slot_id) -> str
slot_id_from_title(title) -> str | None

Schedule.job(job_id) / job_for_workflow(workflow) -> Job
Schedule.slot(job_id, d) / parse_slot(slot_id) -> Slot
Schedule.expected_slots(now) / open_slots(now) -> list[Slot]
Schedule.is_latest(slot, now) -> bool
Schedule.auto_mode(slot, now) -> str
Schedule.dispatch_inputs(slot, now) -> dict[str, str]
Schedule.price_attempt(slot, attempt_no, now, mode) -> str
Schedule.cleanup_dry_run(slot_id, requested=None) -> bool
```

- `Slot(slot_id, job, workflow, target_date, scheduled_at, deadline_at, lease_seconds, is_session, ex_rights)`。有効区間は `[scheduled_at, deadline_at)`。
- 日次のジョブは休場日にも枠を持つ。休場日の実行は `market_closed` で成功させる。`trading_days: true` は最新枠の判定にだけ使う。
- `deadline.sessions` は対象日（休場日なら直前の営業日）から N 営業日後の同時刻。
- `enabled_from` より前の枠は自動起動と未実行検知の対象外。切替日に合わせる。
- 生成物は `workers/github-cron-dispatcher/src/schedule.generated.json`（営業日と権利落ち日を含む）、`src/stockradar/ops/healthchecks.generated.json`、`docs/operations/schedule.md`。`generate` は冪等。`check` は生成時のカレンダー終端を使うので実行日に依存しない。
- カレンダーの収録範囲外は平日を営業日とみなし、権利落ち日はないものとする。
- `price_attempt`: 権利落ち日の 2 回目以降の試行で翌朝 8:00 JST 以降なら `retry_late`。それ以外は `mode` と同じ。
- `cleanup_dry_run`（X16）: 機能フラグ `gc_mode` が `apply` 以外か `requested="dry_run"` なら dry-run。枠があれば予定表の `cleanup_mode` に従う。枠がなければ `requested="apply"` のときだけ実削除。

## 4. Worker（`github-cron-dispatcher`）

5 分ごとに動き、状態も DB の資格情報も持たない。各枠の確認期間内は毎回、それ以外は 15 分ごとに GitHub を調べる。

期限内の枠を古い順に評価する。判定は上から順。

| その枠の実行 | 動作 |
|---|---|
| 待機中か実行中がある | 何もしない |
| 成功がある | 何もしない |
| 1 件もない | 起動する |
| ジョブ開始前の取消だけ | 起動する（3 回まで） |
| それ以外 | 最後の終了から 30 分後に 1 回再起動。権利落ち日の `daily` は 3 時間後と翌朝 8:00 JST の 2 回 |

- 実行中に取り消された実行も失敗と同じく再起動の対象になる。枠を 1 つだけ保留する手段はない。
- 同じ排他グループで古い枠が未決着なら、新しい枠は待つ。
- 先行ジョブが成功するか再試行を使い切るまで待つ。上限は自分の予定時刻と先行の最初の実行のうち遅い方から数える。
- 認証は GitHub App（`GH_APP_ID`、`GH_APP_INSTALLATION_ID`、`GH_APP_PRIVATE_KEY`）。RS256 で署名し、鍵は PKCS#1 と PKCS#8 を受け付ける。トークンは確認する tick でだけ、このリポジトリの Actions 権限に限って発行する。
- App の 3 つがすべて未設定のときだけ `GH_DISPATCH_TOKEN` を使う。一部だけの設定や App 認証の失敗では切り替えない。使った方式は `auth_mode` としてログに残す。
- 429、5xx、通信断は最大 3 回再試行する。起動要求の再送前には新しい実行ができていないことを確かめる。401、403、404、422 は再試行しない。
- GitHub への要求は 1 tick 40 回まで（別に監視通知が最大 2 回）。
- 失敗は `stockradar-scheduler` へ `/fail` を送り、例外で終える。成功通知は確認した tick だけ送る。カレンダー期限切れと PAT の期限接近（14 日未満）は、起動を続けたまま `/fail` で知らせる。
- `DISPATCH_DRY_RUN="true"` では判定だけ行う。

## 5. 予定枠（`ops.slots`）

```python
resolve_request(workflow, *, slot_id=None, run_date=None, mode=None, now=None, schedule=None) -> RunRequest
claim(store, slot_id, *, workflow, github_run_id, attempt, ref, mode=None, run_date=None, now=None,
      schedule=None) -> Claim
finish_slot(store, slot_id, outcome, *, github_run_id, now=None) -> SlotState
wait_for_holder(store, slot_id, *, timeout_s=None, poll_s=30.0, sleep=time.sleep, schedule=None) -> Outcome
mark_missed(store, now, *, schedule=None) -> Outcome
sync_slots(store, now, *, schedule=None) -> None
list_slots(store, *, statuses=None, job=None, since=None, slot_id=None, page_size=500) -> list[SlotState]
get_slot(store, slot_id) -> SlotState | None
MemorySlotStore()
attach_memory_slots(store) -> MemorySlotStore
```

- `RunRequest(job, slot_id, run_date, mode)`。`Claim(claimed, job, target_date, attempt_no, wait_for_run, slot_id, reason, mode, price_attempt, is_session)` と `.rejected`、`.message`、`.outcome()`。
- `attempt` は `GITHUB_RUN_ATTEMPT`、`ref` は `GITHUB_REF`。
- `store` は `rpc(name, **params)` を持つもの。`FakeStore` にはメモリ実装が自動で付く。

### 5.1 入力の解決

- `slot_id` があれば対象日は枠で決まる。`run_date` の不一致、他 workflow の枠は `invalid_request`。`mode` 省略時は自動起動と同じ規則。
- `slot_id` がなければ `run_date`（省略時は当日）から枠を決める。月次は月の 1 日に丸める。`mode` 省略時、予定から 24 時間以上過ぎていれば `replay`。
- `replay` の `slot_id` は `None`。

### 5.2 確保

| `reason` | 意味 | `Claim.outcome()` |
|---|---|---|
| `claimed` | 確保した | `ok` |
| `held` | 他の実行が保持中。`wait_for_run` に実行 ID | `wait_for_holder` を使う |
| `already_complete` | 完了済み | `slot_not_claimed`（成功） |
| `replay` | 確保しない | `replay_only` |
| `ref_not_allowed` | main 以外 | `invalid_request` |
| `rerun_rejected` | GitHub の Re-run、または使用済みの実行 ID | `invalid_request` |
| `not_due` | 予定時刻前 | `invalid_request` |
| `expired` | 期限 + 60 分を過ぎた `normal` | `invalid_request` |
| `recover_out_of_range` | `recover_enabled_from` より前（月次はその日を含む月より前）、または当月 + 3 か月より前 | `invalid_request` |
| `job_disabled` | 無効なジョブ | `invalid_request` |

- 状態は `due` → `claimed` → `success` / `degraded` / `failed`。`failed`、`missed`、確保期限切れの `claimed` は新しい実行が確保でき、`attempt_no` が増える。過去の試行は `history` に残る。
- 確保は原子的。保持中の同じ実行からの再送は同じ結果を返す。
- 確保時に過去 40 日分の枠を登録し、期限切れを `missed` にする。

### 5.3 終了と未実行

- 取消と内部期限の超過は `cancelled`、`timeout` の `failed` として記録し、枠を解放する。
- `finish_slot` は確保した実行だけが呼べる。理由コードは必須。同じ結果の再送は成功し、異なる結果や他の実行からは `ConflictError`。
- `mark_missed` は期限切れの未完了枠を `missed` にし、未報告の分を `slot_missed`（degraded）で 1 回だけ返す。報告前に復旧した枠は `recovered_slots` に入れる。
- `wait_for_holder` は先行実行の結果を返す。待ちきれなければ `timeout`。
- 一時的な通信失敗は 3 回まで試す。`mark_missed` だけは報告を失わないよう再試行しない。

### 5.4 DB

RPC は `ops_claim_slot`、`ops_finish_slot`、`ops_mark_missed`、`ops_list_slots`。実行できるのは `service_role` だけで、表への直接書込みはできない。入力不正は SQLSTATE `SR400`、競合は `SR409`。migration は再適用できる。

## 6. 予備起動（`ops.fallback`）

```python
run_fallback(store, github, now=None, *, dry_run=False, schedule=None) -> Outcome
select_slot(sched, states, now, runs_for) -> Selection
```

- DB 上で未完了かつ期限内で、予定から 30 分以上過ぎた最も古い枠を 1 件起動する。
- 実行中の枠や再試行待ちの枠があれば何もしない。試行が 4 回に達した枠は飛ばす。
- 対象がなくても成功。`detail.reason` に判断理由を入れる。
- CLI は結果を `stockradar-fallback` へ通知する（`--dry-run` を除く）。

## 7. 通知と監視（`ops.notify`、`ops.healthchecks`）

```python
notify_start(job, slot_id, *, mode="normal", now=None, run_id=None, notifier=None) -> NotifyResult
notify_finish(job, slot_id, outcome, *, mode, now, run_id=None, notifier=None) -> NotifyResult
notify_check(check, outcome, *, notifier=None) -> NotifyResult
Notifier(*, env=None, http=None, schedule=None, sleep=time.sleep)

diff_checks(desired, actual, env=None, tag="stockradar") -> list[Change]
check_drift(api=None, *, env=None, http=None, schedule=None) -> Outcome
sync(api=None, *, apply=False, env=None, http=None, schedule=None) -> Outcome
```

- 通知関数は例外を出さない。`NotifyResult(sent, missing, errors, skipped)`。
- 送信先: `daily` は `HEALTHCHECKS_DAILY_PING_URL`、`patch` は `HEALTHCHECKS_PATCH_PING_URL`。それ以外と URL 未設定時は `https://hc-ping.com/<HEALTHCHECKS_PING_KEY>/<slug>`。
- 任意の check が未設定・未作成ならログを残して `missing` に入れる。必須の 2 つが未設定なら `errors`。
- 本体 check へ送るのは最新の枠だけ（X26）。後続の枠（`trading_days` のジョブは営業日の枠）が予定時刻を過ぎていれば `stockradar-recovery` へ送る。枠が不明な失敗は本体へ送る。
- `failed` と `outcome=None` は `/fail`。`degraded` は本体へ success、`stockradar-<job>-degraded` へ `/fail`。縮退は最新枠の次の `success` で解除する（`market_closed`、`already_complete`、`check_skipped` を除く）。
- `replay` と `slot_not_claimed` では送らない。
- `notify_finish` を呼ぶのは `pipeline.runner.finish` だけ。取消も `/fail` で知らせる。
- `sync` は既定で dry-run。既存 check は ping URL、slug、name の順に照合し、作成と更新だけを行う。停止中、通知先なし、URL 不一致、管理外の check は報告だけする。
- `check_drift` は差分を `config_drift` で返す。`HEALTHCHECKS_API_KEY` がなければ `check_skipped`。保守には読取専用キーを渡し、`sync --apply` には書込キーを使う。

## 8. 配布（`ops.dist`）

```python
distribute(store, obj, files, day, *, targets=None, mirrors=None, force=False, env=None, config=None) -> Outcome
resend_failed(store, *, mirrors=None, loader=None, today=None, env=None, config=None) -> Outcome
cleanup_mirrors(today, dry_run, *, targets=None, mirrors=None, env=None, config=None) -> Outcome
default_filename(kind, day, *, meta=None, cfg=None) -> str
files_for(store, obj, *, cfg=None) -> dict[str, bytes]
open_mirror(target, cfg, env) -> Mirror
judge_mirrors(results) -> list[str]
```

| kind | 配布先パス | ファイル名 |
|---|---|---|
| `published_csv` | `0011_work/YYYY-MM/YYYY-MM-DD/` | `indicators_event_enriched_YYYYMMDD.csv` |
| `published_xlsx` | `0012_paid/YYYY-MM/` | `YYYY-MM-DD_Daily.xlsx` |
| `monthly` | `0011_work/YYYY-MM/YYYY-MM-01/` | `equity_domestic_{core,ipo,illiquid}_with_name.csv` |

Dropbox と R2 では従来どおり `0011_work` を `011_work` に読み替える。

- 入力: `obj` は確定済み、`day` は `obj.slot` と一致（月次は 1 日）、`files` は空でない bytes。違反は `invalid_request`。
- 配布先ごとの成否を `store.record_mirror` に記録する。一部失敗は `mirror_<target>_failed`（degraded）、全滅は `mirrors_all_failed`（failed）。有効な配布先の資格情報不足もその配布先の失敗。
- 同じ正本で成功済みの配布先は飛ばす（`force=True` で再送）。置換後の正本は全配布先で同じパスを上書きする。
- Drive は同名ファイルの最新を上書きし、古い重複をゴミ箱へ移す。フォルダ ID は `GDRIVE_FOLDER_ID_WORK` と `GDRIVE_FOLDER_ID_PAID` だけから読む。
- R2 は `ops.r2mirror.R2Mirror` 経由で `stockradar.store.blobs` の `mirror_put` を使う。
- `resend_failed` は失敗したミラーを正本から再送する。残った失敗は degraded。無効な配布先と保持期間外は飛ばし、1 回 50 件まで。
- `cleanup_mirrors` は当月 + 3 か月より古い月フォルダを消す。結果は全体と配布先ごとの `targeted`、`deleted`、`failed`。
  - 一覧は全ページ読む。一覧に失敗した配布先では何も消さない。
  - 1 配布先で 6 フォルダを超えたら消さずに `gc_limit_exceeded`。
  - Drive は `canTrash` を確かめてゴミ箱へ移す。権限がなければ dry-run でも失敗。
  - 1 件でも失敗すれば `maintenance_task_failed`。

## 9. 保守（`ops.checks`）

```python
reap_stale_runs(store, github, now=None, *, dry_run=False, schedule=None) -> Outcome
check_calendar(today, *, horizon=None, schedule=None) -> Outcome
check_feature_flags(today, *, flags=None) -> Outcome
check_signup_disabled(*, env=None, http=None, sleep=time.sleep) -> Outcome
check_stale_issues(github, now=None, *, schedule=None) -> Outcome
check_readonly_workflows(github, hooks=None, *, schedule=None) -> Outcome
Task(name, run, cadence="daily")
run_tasks(tasks, day, *, force=False, schedule=None) -> Outcome
default_tasks(store, now, *, dry_run, github=None, env=None, http=None, readonly_hooks=None, mirrors=None,
              schedule=None) -> list[Task]
run_maintenance(store, now=None, *, day, dry_run, extra=(), force=False, **kw) -> Outcome
```

| タスク | 周期 | 内容と結果 |
|---|---|---|
| `stale_runs` | 毎日 | 開始から 60 分以上の running のうち、GitHub 上で終了済みか存在しないものを閉じ、握っていた枠を解放する。`stale_runs_closed` |
| `missed_slots` | 毎日 | `mark_missed` |
| `mirror_resend` | 毎日 | `resend_failed` |
| `mirror_cleanup` | 毎日 | `cleanup_mirrors` |
| `calendar` | 毎日 | 残り 180 日未満で `calendar_expiring` |
| `feature_flags` | 毎日 | `remove_after` 超過・欠落で `config_drift` |
| `healthchecks_drift` | 毎日 | `check_drift` |
| `signup` | 毎週月曜 | `/auth/v1/settings` の `disable_signup` が偽なら `signup_enabled` |
| `stale_issues` | 毎月 5 日 | 90 日超更新のない open Issue で `issues_stale` |
| `readonly_workflows` | 毎月 5 日 | 手動 workflow が有効でなければ `config_drift`。有効なら `hooks[workflow]()` を実行 |

- `run_tasks` は各タスクを独立に実行する。例外は `maintenance_task_failed`（failed の `PipelineError` はその理由）、`Outcome` 以外の戻り値は `unexpected_skip`。結果は `detail.stages` と `detail.failed_tasks`。
- 周期は保守枠の対象日で決まる。周期外は `check_skipped` として `stages` にだけ残る。
- `dry_run=True` では DB とミラーに書かない。
- 個々の確認関数は通信失敗などで例外を出すことがある。`run_tasks` を通して使う。

## 10. 検査とログ（`ops.policy`、`ops.runlog`）

```python
check_repo(root=None, *, sched=None, registry=None) -> list[str]
check_workflow(name, doc, sched) -> list[str]
check_secrets(texts, reg, *, require_all=True) -> list[str]
run_logged(cmd, log_path, *, stdout_path=None, timeout=None, stream=None) -> Logged
```

`config/secrets_registry.yaml` が secret と変数の台帳。`.github/` の参照が台帳にない、廃止済みを参照している、必須の secret がどこからも参照されていない、のいずれかで違反になる。

## 11. 移行と切戻し

1. `040_adr006_scheduled_slots.sql` を適用する。他の migration に依存しない。
2. `GDRIVE_FOLDER_ID_WORK`、`GDRIVE_FOLDER_ID_PAID`、`HEALTHCHECKS_PING_KEY`、GitHub App の資格情報を登録する。
3. `config/schedule.yaml` の `enabled_from` を切替日にして再生成する。
4. `healthchecks sync` で差分を確認して反映する。
5. 新 workflow を main に入れた後で Worker を配備する。先に `DISPATCH_DRY_RUN="true"` で判定を確認できる。

切り戻すときは Worker の cron を止めるか前の版へ戻す。`scheduled_slots` は残しても旧経路に影響しない。
