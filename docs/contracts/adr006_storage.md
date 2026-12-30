# ADR-006 保存層の契約（K2 書込み許可、K3 保存と寿命、K4 実行結果）

## 1. 構成

| 要素 | 場所 |
|---|---|
| 契約と共有規則 | `src/stockradar/store/api.py`、`rules.py` |
| 本番実装 / テスト実装 | `store/ledger.py`（`open_store()`）/ `store/fake.py` |
| 通信路 | `store/transport.py`（PostgREST、テスト用 psycopg） |
| 実体 | `store/blobs.py`（`open_blobs()`、`MemoryBlobs`） |
| 保持台帳と容量予測 | `config/storage_lifecycle.yaml`、`store/lifecycle.py` |
| 削除・照合・容量 | `store/gc.py`、`store/audit.py`、`store/backend.py` |
| 移行と一回限りの削除 | `store/legacy.py`、`store/cleanup.py`、`supabase/retirement/retire_legacy.sql` |
| DB | `supabase/migrations/031`〜`038` |

非派生の保存物は `storage_objects`、派生は `derived_generation_runs` と `derived_object_index` に置く。読み書きはすべて RPC を通す。`service_role` は表への SELECT だけを持ち、`anon` と `authenticated` には権限がない。新しい表は RLS を有効にし、SECURITY DEFINER 関数は `search_path` を固定する。

## 2. 失敗の分類

| 分類 | SQLSTATE | Python | 扱い |
|---|---|---|---|
| 競合・不許可 | SR409 | `ConflictError`（`storage_conflict`） | 再試行しない |
| 不正入力・障害 | SR400、SR403 ほか | `StorageError`（`storage_error`） | 再試行しない |
| 結果不明 | 08、40、53、57P、55P03、57014、通信断、408、425、429、502〜504、コードのない 5xx | `TransientError`（`StorageError` の一種） | 冪等な呼出しだけ再試行 |

未登録の kind と不正な slot は `ValueError`。`store.rpc()` は再試行しない。`store.call()` は冪等な RPC 専用で、結果不明の失敗を再試行する。

## 3. 状態

`pending → committed | orphan`、`committed → superseded | purging`、`superseded → purging`、`orphan → purging`、`purging → purged`。派生に限り復元で `superseded → committed` を許す。これ以外の遷移と内容の書換えはトリガーが拒否する。各状態の時刻を列に持つ。

- `(kind, slot)` と `(set, profile, trade_date)` ごとに committed は高々 1 件（部分一意索引）。
- キーは ID と内容ハッシュを含む不変キー。削除済みと同じ内容を書き直すと新しいキーになる。

## 4. 書込み

1. begin RPC で pending を登録する。
2. 実体を新規作成のみで書く（`x-amz-meta-byte_sha256` 付き）。
3. commit RPC が旧版の `superseded` 化と新版の確定を 1 トランザクションで行う。

- `expected=None` は新規作成のみ。同じ内容が committed なら既存を返し、違えば競合。
- `expected` を渡すと、現行が一致するときだけ置換する。同じ内容が現行なら `expected` にかかわらず既存を返す。
- 冪等キーが確定済みなら既存を返す。中断した pending は同じ内容なら引き継ぎ、違えば閉じてやり直す。失敗した試行のキーは再利用できる。
- 結果不明の commit は同じ ID で計 3 回まで試し、決まらなければ同じロックを取る中止 RPC を呼ぶ。確定済みなら成功として返す。中止も失敗したら pending のまま残し、24 時間後に削除処理が orphan にする。
- 失敗は `failure_code`（`upload_failed`、`conflict`、`commit_unknown`、`commit_failed`、`begin_unknown`、`abandoned`、`duplicate`、`expired`、`legacy_unspecified`）と `failure_detail` に残る。
- `daily_input` と `universe_daily` は gzip でなければ拒否する。

### 派生の許可表

`rules.WRITE_POLICY` と `derived_write_policy` が同じ内容を持ち、begin と commit の両方で検査する。表にない組合せは拒否する。

| profile | mode | lifecycle |
|---|---|---|
| snapshot_only | normal / reconcile | active |
| snapshot_only | backfill | shadow |
| web_asof | normal / reconcile | active |

`expected_digest` は reconcile で必須、それ以外では禁止。`input_fingerprint` と各 `logical_digest` は 64 桁の小文字 16 進で、各実体は 1 バイト以上。`input_id` を渡す場合は committed の保存物に限る。復元は `restore_generation(generation_id, expected_digest)` で、active または shadow のセットについて、実体の存在とサイズを確かめてから入れ替える。

旧 profile（`snapshot_series`、`snapshot_series_latest`）の世代は `snapshot_only` として見える。digest は新規世代と同じ式で求めるので、そのまま `expected_digest` に使える。旧 commit が orphan にした置換済みの行は `superseded` に直す。

## 5. 読取

増え続ける一覧は `{total, rows}` を返す RPC でページ送りし、件数が合わなければ 1 回読み直してから失敗する。どの RPC も 1 つの jsonb 値を返すので、PostgREST の行数上限で切り捨てられない。`store.select(table, **filters)` は呼出し元の権限で動き、値（等値）、`None`（IS NULL）、list（IN）、`{"gte": .., "lt": ..}`（eq, ne, gt, gte, lt, lte, in, is_null）を受ける。

## 6. 実行結果とミラー

`runs` に `degraded` 状態と `reason_codes`、`outcome_version`、`run_attempt`、`mode`、`slot_id`、`outcome_detail` を加えた。`(workflow, github_run_id, run_attempt)` で一意。`finalize_run` は `success`、`degraded`、`failed` と理由コード（`[a-z0-9_]+`）を 1 つ以上要求する。同じ状態と理由の再送は成功、違えば競合。運用ビューは既存列を保ち、末尾に列を足した（`n_terminal` と成功率の分母は degraded を含む）。

`mirror_deliveries` は `(object_id, target)` ごとに配布結果を持つ。`failed_mirrors()` は現行 committed の分だけを返す。

## 7. R2

接続は `open_blobs()` だけが作る。prefix は `environments` から `STOCKRADAR_ENV`（既定 `prod` → `stock-radar-system`）で選ぶ。設定の prefix が空、または `R2_BASE_PREFIX` が設定と食い違えば起動しない。`R2_BASE_PREFIX` が未設定なら設定値を使う。

ミラーは同じ prefix の下に置く（論理 `0011_work/` は物理 `011_work/`、`0012_paid/` はそのまま）。上書きできるのはミラー領域だけ。ミラーの実体の削除は `ops.dist.cleanup_mirrors` が担う。削除は `DeleteResult(targeted, deleted, failed)` を返し、`Errors`（`NoSuchKey` を除く）と確認のないキーを失敗に数える。

環境変数: `SUPABASE_URL`、`SUPABASE_SECRET_KEY`、`R2_ACCESS_KEY_ID`、`R2_SECRET_ACCESS_KEY`、`R2_BUCKET`、`R2_ACCOUNT_ID` または `R2_ENDPOINT_URL`。任意: `R2_BASE_PREFIX`、`STOCKRADAR_ENV`。`GITHUB_RUN_ID` などがあれば派生世代の出所として記録する。

## 8. 保持と削除

保持期間は `config/storage_lifecycle.yaml` が正本。`archive` は移行前の保全用の写しだけを置き、作成から 365 日で消す（配布物はその場で置き換える）。

`run_gc(store, now, *, dry_run)` の `dry_run` は必須。`config/feature_flags.yaml` の `gc_mode` が `apply` 以外なら常に dry-run。

1. 純関数 `plan()` が計画を作る。通常の失効が種類別・全体の上限（400 件、3GB）を超えるか、滞留分が 5,000 件を超えたら何もせず `gc_limit_exceeded`。
2. 滞留分（置換済み、残骸、旧データ、短縮、退役セットのバンドル、`drain` 指定の種類、失効から 45 日超）は 1 回 150 件・1.5GB まで消し、残りがあれば `gc_backlog`。
3. 期限切れ pending を orphan にする。
4. `store_gc_claim` が保護条件を再確認して `purging` にし、実体を消し、成功分だけ `purged` にする。失敗分は次回再開する（一部失敗 `gc_partial_failure`、全滅 `maintenance_task_failed`）。保持規則や日付が読めない項目は残して `config_drift` を返す。
5. `store_prune` が 90 日を過ぎた purged 行と保持期限を過ぎた DB 行（`download_grants` 400 日、`runs` と派生世代 5 年など）を消し、集計を `storage_prune_log` に残す。子が残る行は消さない。

保護: 現行のストア、最新 2 か月の月次、保全指定（pin）、48 時間以内に始まった実行中の run、同じキーを指す生存行、子が残る親。

参照（派生世代の `input_id` と `meta` の UUID）:

- `input_id`、`parent_id`、`refs`: 子が生きている間、親を保護する。
- `price_store_id`、`index_store_id`（`price_store`、`index_store` も可）、`soft_refs`: 参照元の日の成果物が揃うまで最長 92 日保護する。
- `run_id`: その run の実行中は保護する。`run_artifact` は slot の先頭が run の ID、GitHub の run ID、`<workflow>-<run id>-<attempt>` のいずれかでも判定する。

直接の DELETE と TRUNCATE は権限剥奪とトリガーで禁じる。`runs` への外部キーは RESTRICT。

## 9. 照合と容量

- `run_audit`: 索引と実体を双方向に照合する。欠損・サイズ不一致は `audit_mismatch`、所有者のない実体・未登録 prefix・prefix 外は `audit_unowned`。旧索引の欠損は件数だけを報告する。何も消さない。
- 使用量 = 索引の合計 + 直近の実測で分かった索引外の量。旧索引の記録は実測値で置き換える。実測が 10 日より古ければその場で測る。
- `check_capacity`: 8GB 以上で `storage_capacity_warning`。9GB 以上で `level=critical` とし、バンドル保持を 245 営業日に縮める印を付ける。8GB 未満で解除する。`run_gc` も、実測があり使用量が 9GB 以上なら短縮して計画する。
- `capacity_headroom`: 8GB までの残り。旧キャッシュの一回限りの削除が済むまでは 9GB を上限にする。
- CI ゲート: 3,000 銘柄・年 250 営業日で 5 年間の予測（半年刻みの最大値）が 7GB 以下。`python -m stockradar.store.lifecycle` でも確認できる。

### 表を追加するとき

`config/storage_lifecycle.yaml` の `tables` に 1 行足す。未登録の表は CI で落ちる。`retention` は `forever`、`user`、`with_parent`、`days`、`keep` など。

```yaml
  my_table: {owner: ops, retention: days, days: 400}
```

`days` または `keep` の場合は、その表を作る migration に次を加える。`table_name` を VALUES の先頭に書く。DB 側の値は下限で、設定からは延ばすことだけができる。

```sql
INSERT INTO public.storage_retention_extra (table_name, columns, partitions, days, keep)
VALUES ('my_table', ARRAY['created_at'], NULL, 400, NULL);
-- 件数で保つ場合: ('my_hist', ARRAY['id'], ARRAY['user_id'], NULL, 200)
```

## 10. 移行と一回限りの削除

旧索引 5 表は読取専用。`LedgerLegacySource` が移行処理に読取口を提供する。既存の実体を複製せずに登録するには `store.adopt(kind, slot, key)` を使う。印 `legacy_migration_complete` が付くまで、日次削除は旧 `published/`、旧 `runs/`、旧 snapshot を消さない。印は `price_store` と `monthly` が確定しているときだけ付けられ、外せない。

```
python -m stockradar.store.cleanup plan <scope> --out plan.json [--table T] [--prefix P] [--keep K] [--include-kept]
python -m stockradar.store.cleanup backup plan.json --dest A --dest B --out approved.json
python -m stockradar.store.cleanup apply approved.json [--dest A --dest B]                  # 検査のみ
python -m stockradar.store.cleanup apply approved.json --approve <sha256> [--dest A --dest B] [--limit N]
python -m stockradar.store.cleanup restore --dest A --out DIR [--match TEXT]
```

| scope | 対象 | 条件 |
|---|---|---|
| `old_caches` | 旧価格・指数キャッシュ（固定キー、現行、各月末は既定で残す） | 移行完了 |
| `unindexed_series` | 索引にない旧系列（設定の prefix と期限で限定） | 退避 2 か所と照合、7 日待機 |
| `legacy_rows` | 指定した旧索引の行と実体 | 移行完了 |
| `legacy_objects` | 旧領域で索引にない実体 | 移行完了 |
| `retirement` | 旧系列、latest、MNC、試験用セット | 移行完了、退避 2 か所と照合 |
| `mark_migrated` | 移行完了の印（手動の代替手段） | — |

承認は一覧ファイルの sha256。途中で止めても同じ一覧で再開できる。終了コードは成功・縮退が 0、失敗が 1。退避は 90 日保管する想定で、期限後の処分は運用者が行う。復元先はローカルディレクトリ。

`retirement` の完了後に、所有者権限で `supabase/retirement/retire_legacy.sql` を実行する。旧表と旧 RPC、試験用セットを撤去し、`set_fingerprint` に一意制約を付け、撤去用 RPC を消す。条件を満たさなければ全体を取り消す。

## 11. 導入と切戻し

031〜038 を適用すると旧書込み RPC と、`runs`・派生表・旧索引への直接書込みが止まるので、旧 workflow を止めてから適用し、新パイプラインへ切り替える。観測点は `storage_gc_runs`、`storage_audits`、`storage_prune_log`、`ops_runs_success_rate_30d`、各表の `failure_code`。削除だけを止めるには `gc_mode: dry_run` にする。スキーマの逆 migration はない。

## 12. 試験

共通契約 `tests/postgres/store_contract.py` を FakeStore と LedgerStore の両方に適用する。実 DB 試験は `STOCKRADAR_TEST_PG_DSN`（ローカルまたは CI サービスの Postgres）を設定して `pytest tests/postgres -m postgres_integration`。未設定なら飛ばす。
