# derived orphan sweep 契約

> **旧契約。** [ADR-006](../adr/adr-006-pipeline-rebuild.md) により [adr006_storage.md](adr006_storage.md) に置き換えた。

`derived_object_index` の `status=orphan` 行と、対応する R2 オブジェクトを保持期間後に削除する。
日次処理は置換した series / manifest を `orphan` にするため（1 営業日あたり約 4,500 行）、定期実行しないと Supabase Free の 500 MB を超える。

- 実装: `src/stockradar/storage/derived_orphan_sweep.py`、CLI `scripts/storage/derived_generation_sweeper.py`
- 起動: `.github/workflows/derived_orphan_sweep.yml`
- RPC: `supabase/migrations/030_derived_orphan_sweep_by_id.sql`
- テスト: `tests/test_derived_generation_sweeper_contract.py`
- 実施記録: [2026-12-30 の容量回復](../operations/evidence/derived_orphan_sweep_2026-12-30.json)

## 対象と保持期間

保持期間は [ADR-005](../adr/adr-005-monthly-new-core-backfill.md) §6.1 に従う。座標は `(metric set, kind, trade_date, code, year, benchmark)`。

| 対象 | 扱い |
|------|------|
| `committed` / `superseded` / `pending` 行 | 削除しない |
| 置換済みの series / snapshot とその manifest | 世代距離 > 1 かつ置換から 3 日超で削除 |
| 一度も commit されていない orphan | 作成から 7 日超で削除 |
| `derived-web-asof/` | 既定では残す。手動の `--include-web-asof` でのみ同じ規則で削除 |
| `derived-inputs/` と delta | R2 も DB 行も残す |

次の行も残し、理由別の件数を summary の `retained` に出す。

- `protected`: live 行と同じ key、または delta
- `unexpected_key`: key がその行の世代・座標・`byte_sha256` から組み立てた key と一致しない
- `latest_observation`: 同じ世代・銘柄を `latest_derived_observations` が参照している
- `no_committed_successor`: 座標の最新世代が `committed` でない

削除は登録済み key の完全一致だけで行う。prefix 削除は保持対象を巻き込むため行わない。

## 入力

| 引数 | 既定 | 範囲 |
|------|------|------|
| `--dry-run` | なし（workflow の手動実行は dry-run） | 計画と容量だけを出す |
| `--delete-orphan-rows` | なし（`purged_at` を記録） | R2 削除後に DB 行を物理削除 |
| `--include-web-asof` | なし | 上記 |
| `--batch-size` | 1000 | 1..1000 |
| `--concurrency` | 4 | 1..5 |
| `--max-objects` | 無制限（workflow は 100000） | 1 以上 |
| `--max-seconds` | 無制限（workflow は 2700） | 正の数 |
| `--archive` | なし | 削除前の行を `.jsonl.gz` に追記 |

範囲外の値と認証情報の不足は、I/O の前に終了コード 2 で止める。

## 事前検査

1. RPC を空配列で呼び、migration 030 の適用を確認する。
2. heartbeat が 6 時間以内の `pending` 世代があれば止める。各バッチ群の前にも確認する。
3. 最新の `committed` オブジェクトを HEAD し、bucket と base prefix の誤りを検出する。

## 実行と冪等性

- 古い順に、R2 の一括削除（最大 1000 key）→ 削除を確認できた id だけの DB 更新、の順で進める。
- R2 で失敗した key の行は残し、そのバッチ群で停止する。
- 存在しない R2 key と DB 行の再削除は成功扱い。途中で止まった場合は再実行で続きから進む。
- 並列数、バッチ幅、分割実行を変えても最終状態は同じ。

## 終了コード

| code | status | 意味 |
|------|--------|------|
| 0 | `ok` / `dry_run` | 正常終了 |
| 0 | `object_limit` / `time_limit` | 上限で停止。残数は `remaining` |
| 1 | `preflight_failed` / `failed` | 事前検査または I/O の失敗 |
| 2 | なし | 入力不正、認証情報不足 |
| 3 | `writer_active` | 書き込み中の世代がある |
| 4 | `over_capacity` | 削除後も DB 容量が 400 MiB 以上 |

DB 容量はクラスタ内の全データベースの合計。350 MiB 以上で warning を出す。閾値は `phase45_budget.py` を使う。

## 定期実行

毎日 17:30 UTC に `--delete-orphan-rows` 付きで動く。`derived-web-asof/` は対象外。
定常状態では削除した領域を autovacuum が再利用するため、`VACUUM FULL` は不要。

## 容量超過時の回復

1. `--dry-run --delete-orphan-rows` で対象件数を確認する。
2. `--delete-orphan-rows` で実行する。終了コード 4 は領域未回収を示す。
3. 日次処理の時間外に、運用者が SQL Editor で `VACUUM (FULL, ANALYZE) public.derived_object_index;` を実行する。実行中はテーブルがロックされる。
4. 再度 dry-run し、`capacity_after.level` が `ok` であることを確認する。

## 移行とロールバック

- 旧実装は R2 を 1 件ずつ削除し、020 の RPC で任意の orphan 行を消していた。保持期間、web-asof の除外、id 指定の削除に改めた。
- `--batch-size` の上限は 20000 から 1000 に変わった。
- 030 は追加のみ。020 の RPC は旧リビジョンのために残す。
- ロールバックは workflow の無効化（`gh workflow disable derived_orphan_sweep.yml`）または本変更の revert。削除したデータは戻らない。
