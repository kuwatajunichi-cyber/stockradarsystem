# ADR-006 対象銘柄の選定と上場廃止の除外

月次の対象銘柄選定（K6）と、日次の上場廃止除外（K5）の契約。
実装は `src/stockradar/selection/`、入口は `stockradar.selection.api`、設定は `config/universe.yaml`。

## 1. 公開 API

```python
run_monthly(store, month, *, provider=None, listing=None, approve=None, dry_run=False,
            fetch=None, replace=None, delisted_fetcher=None, listing_fetcher=None, config=None,
            now=None) -> MonthlyResult
monthly_files(store, obj) -> dict[str, bytes]
monthly_bundle(store, obj) -> MonthlyBundle
pack_monthly(files: dict[str, bytes], manifest: dict) -> bytes
unpack_monthly(data: bytes) -> MonthlyBundle
run_patch(store, run_date, *, fetcher=None, force=False, override=None, config=None) -> Outcome
resolve_universe(store, run_date, *, override=None, config=None) -> UniverseResult
preview_patch(store, run_date, *, config=None) -> UniverseResult
seed_delisted(store, *html_pages, fetched_on=None, replace=False) -> Outcome
fetch_delistings(store, start, today, *, fetcher=None) -> Delistings
save_delistings(store, delistings) -> None
stored_delistings(store, start) -> Delistings | None
```

- `MonthlyResult(outcome, files, obj)`、`UniverseResult(frame, outcome, meta)`。
- `run_monthly`、`run_patch`、`resolve_universe`、`preview_patch`、`seed_delisted` は想定内の失敗を failed の `Outcome` で返す。
- `monthly_files`、`monthly_bundle`、`pack_monthly`、`unpack_monthly` は `PipelineError` を送出する。
- `fetcher` 類は `callable(url) -> bytes` か `.get(url)` を持つもの。
- `config` は `UniverseConfig` か、節ごとに上書きする辞書。不正な設定は `preflight_failed`。
- 本番の通信前に `config/data_sources.yaml` の `jpx` が利用可能であることを確かめる。

## 2. 月次選定

### 2.1 入力

- `month` は `date`、`YYYY-MM`、`YYYY-MM-DD`。判定基準日 `asof` は前月の最終営業日。
- 銘柄一覧は JPX の東証上場銘柄一覧（xls / xlsx）。`jpx_as_of` は「日付」列の値。
  対象は内国株式で、5 桁コードの種類株を除く。
- `jpx_as_of` は対象月の 1〜2 か月前に限る。列の欠落、複数の日付、重複コード、空の銘柄名、取得失敗は `input_invalid`。
  未知の市場区分は manifest の `listing.warnings` に残す。
- `listing` には `Listing`、同じ列の DataFrame、バイト列、パス、それらを返す関数を注入できる。
- 価格は `stockradar.prices.api.fetch_for_universe` で取得し、価格ストアには書かない。`fetch` を注入しない場合は `now`（タイムゾーン付き）が必須で、欠けているか `asof` が未確定なら、取得の前に `invalid_request` を返す。
- 前回の所属は対象月より前で最新の確定済み月次。前月でなければ `universe_prev_missing`（degraded）。
  1 件もなければ編入基準だけで判定し、増減の検査は行わない。

### 2.2 判定

判定値は直近 60 本の売買代金の中央値。売買代金は各日時点の実際の価格と出来高で求め、小数 2 桁に丸めてから比べる。

| reason | 条件 | 所属 |
|---|---|---|
| `entered` | 前回が core 以外で 2,000 万円以上 | core |
| `below_entry` | 前回が core 以外で 2,000 万円未満 | illiquid |
| `retained` | 前回が core で 1,600 万円以上 | core |
| `below_exit` | 前回が core で 1,600 万円未満 | illiquid |
| `short_history` | 252 本未満 | ipo |
| `no_data` | 取得は成功したが履歴がない（前回が core / illiquid 以外） | ipo |
| `fetch_failed_carried` | 取得失敗が 2 か月以内 | 前回と同じ |
| `fetch_failed_expired` | 取得失敗が 3 か月目 | excluded |
| `fetch_failed_excluded` | 維持する所属がない銘柄の取得失敗 | excluded |
| `delisted` | `jpx_as_of` 以上 `asof` 以下に上場廃止 | excluded |
| `not_listed` | 前回所属していたが銘柄一覧にない | excluded |

- 前回 core / illiquid だった銘柄の空応答と 252 本未満の応答は取得失敗として扱う。
- `excluded` は 3 つの CSV に出さず、`evidence.csv` にだけ残す。
- 最終足が `asof` より数日古くても失敗にしない。2026-12-30 時点で約 20 銘柄が 1 日遅れていた。

### 2.3 確定前の検査

次のいずれかを超えると確定せず、候補を `monthly_candidate` に保存して `universe_gate_failed` を返す。
結果の `detail.candidate_sha256` が承認用のハッシュで、`files` は空になる。

| gate | 分子 / 分母 | 上限 |
|---|---|---|
| `fetch_failure` | 数える取得失敗 / 評価した銘柄数 | 0.5% |
| `net_change` | core の純増減の絶対値 / 前回の core 数 | 8% |
| `gross_churn` | core の追加数 + 除外数 / 前回の core 数 | 12% |

core が 0 件になる場合は候補を保存せずに失敗する。

### 2.4 取得失敗の数え方

2026-12-30 に 2026-07 以降の全対象銘柄を取得したところ、取得できなかった銘柄はすべて上場廃止済みだった。
月初の実行は前々月末の一覧を使うため、廃止済みの銘柄が残る。2026-10-01 の実行では当日までの廃止が 23 銘柄あり、
2026-03 には 26 銘柄が廃止された。約 3,700 銘柄の 0.5% は 18 銘柄なので、そのまま数えると誤停止しうる。
旧月次で十分な履歴がありながら ipo に入っていた銘柄（取得失敗と推定）は 1 回あたり 0〜2 件だった。そこで次のように扱う。

1. `asof` までに廃止された銘柄は価格を取得せず `delisted` とする。一覧の 2% を超えたら `delisted_excess_removal`。
2. `asof` より後の廃止が判明している銘柄の失敗は数えない（`delisted_after_asof`）。
3. 前回から続く失敗は評価対象の 0.5% まで数えない（`persistent`）。
   根拠のない旧月次では、旧方式が失敗を入れていた ipo の銘柄をこれに準じて扱う。
4. 提供元に履歴がない新規・ipo 銘柄は 1% まで数えない（`no_data`）。超えた分は失敗に数える。

数える失敗が 1 件以上あれば `universe_fetch_carried`（degraded）。除外した理由は `gate_exempt` 列に残る。

月次も日次と同じ上場廃止一覧を使い、正常に取得した一覧を保存する。取得に失敗すれば代替一覧と degraded で続行する。
`listing` か `fetch` を注入し `delisted_fetcher` を省略した場合は通信せず、保存済みの一覧だけを使う。

### 2.5 再実行・承認・置換

- 同じ月が確定済みなら、再計算せず `already_complete` とその内容を返す。
- `approve=<sha256>` は、その月の現行候補とハッシュが一致するときだけ候補をそのまま確定する。
  不一致は `invalid_request`。候補作成後に前回や当月の月次が変わっていれば `storage_conflict`。
  承認の事実は meta の `approved` に残る。同じハッシュでの再承認は `already_complete`。
- `replace=<確定済みの sha256>` を指定したときだけ作り直して置換する。前回の所属は常に対象月より前から取る。
  置換の候補を承認するときは `approve` と `replace` を両方指定する。
- `dry_run=True` は何も書かない。
- manifest に実行時刻を含めないので、同じ入力からは同じバイト列になる。

### 2.6 成果物

`monthly` / `YYYY-MM` に決定的な zip を 1 つ保存する。

- `equity_domestic_{core,ipo,illiquid}_with_name.csv`: 従来と同じ列、UTF-8 BOM、LF、コード昇順。
  `monthly_files` と `MonthlyResult.files` はこの 3 つだけを返す。
- `evidence.csv`: 全銘柄の判定根拠。`change` は core に関する `added` / `removed` / `kept`（それ以外は空欄）。
- `manifest.json`: 基準日、前回の月次、設定値、集計、検査結果、理由コード、各ファイルの sha256（`bundle_files`）。
  `summary.added_by_reason` と `removed_by_reason` の合計は core の差分と一致する。

### 2.7 旧月次の移行

`pack_monthly` に従来のファイル名で渡す。core は必須で、ipo・illiquid・evidence はなくてもよい。
manifest か meta に `jpx_as_of` がなければ、実行日（`monthly-YYYYMMDD` 形式のタグ、なければ月初）から推定する。
JPX は第 3 営業日に前月末分を掲載するので、第 3 営業日までは前々月末、それより後は前月末とみなす。

## 3. 上場廃止

### 3.1 解析

- UTF-8 として厳密に復号する。
- `select.backnumber` から年と URL の対応を作る。アーカイブ番号は固定しない。
- 列は見出し名で特定し、5 列すべてを要求する。
- 先頭ページは最新の年が選択され、その年以降の行だけを持つ。過去の年のページは要求した年と全行の年が一致する。
- 先頭ページの 0 行は正常。過去の年のページの 0 行は異常。
- 対象期間は `jpx_as_of` 以上、実行日以下。期間にかかる年のページと先頭ページを取得する。
  年明け 31 日間は、先頭ページが前年のままでも許容する。
- 前回の取得日以前に廃止された期間内の銘柄が新しい一覧から消えていたら異常。
  正当な取消は `delisted.acknowledged_removals` に `"コード@YYYY-MM-DD"` で登録する。

失敗の種別は `fetch`、`decode`、`structure`、`row`、`year_mismatch`、`missing_year`、`vanished`。

### 3.2 保存と代替

正常な一覧は予定分も含めて `delisted_list` / `current`（gzip JSON）に保存する。

| 状況 | 動作 |
|---|---|
| 保存済み一覧が 5 営業日以内 | その一覧で除外し `delisted_source_stale` |
| 5 営業日超、または期間を網羅しない | その一覧で除外し `delisted_unavailable` |
| 一覧がない | 除外せず `delisted_unavailable` |
| 除外が core の 2% 超 | `delisted_excess_removal` で失敗し、何も保存しない |

初期一覧は 2026-12-30 時点の 2026-10 以降の分を `delisted_seed.py` に同梱している。
`seed_delisted(store)` で保存でき、未保存のまま本番経路で実行した場合も同じ一覧を代替に使う。

価格ストアの初回構築は `fetch_delistings` を使う。`start` 以降を網羅する一覧を新しく取得し、取得できなければ保存済みの一覧で代用せず `PipelineError("preflight_failed")` を送出する。`Delistings` は `codes`（銘柄 → 廃止日、予定分を含む）と `source`（取得元、取得日、内容ハッシュ）を持つ。保存は `save_delistings` で行う。`stored_delistings` は通信せず、保存済みの一覧が `start` 以降を網羅するときだけ返す。

### 3.3 日次パッチ

`universe_daily` / `YYYY-MM-DD` に gzip CSV を保存する。meta は `monthly_slot`、`monthly_id`、
`reasons`（理由コードの配列）、`removed`（除外コードの昇順配列）のほか、鮮度と取得状況を持つ。

- 休場日は `market_closed`。
- 同じ月次に基づく正常なパッチがあれば `already_complete`。縮退していた、月次が変わった、`force=True` のいずれかなら作り直す。
- 作り直した結果の CSV が既存と同一で `monthly_id`、`reasons`、`removed` のいずれかが変わる場合は、
  gzip ヘッダーの MTIME 欄に版番号（meta の `revision`）を入れて置換する。展開後の CSV は変わらない。

## 4. 日次の銘柄解決

`resolve_universe` は実行日の月以前で最新の月次を選ぶ。書き込みは行わない。

| 状況 | 結果 |
|---|---|
| 当月の月次がある | 正常 |
| 欠落してから 5 営業日以内 | `monthly_stale`（degraded） |
| 6 営業日目以降で解除期間内 | `monthly_override`（degraded） |
| 6 営業日目以降 | `monthly_expired`（failed） |
| 月次がない、ID が空、core が空 | `monthly_missing`（failed） |

- 営業日数は最初に欠けた月の初日から数える。2 か月続けて欠けても猶予は戻らない。
- 解除は `freshness.override` に `start`、`end`、`reason` を書く。期間は最長 10 営業日。
- 同じ月次 ID の当日パッチを使い、その理由を引き継ぐ。鮮度は実行日で判定し直す。
- 当日分がなければ `patch_stale` を付け、同じ月次の直近のパッチ、それもなければ月次の core を使う。
- `run_patch` も同じ鮮度規則に従う。
- `preview_patch` は、保存済みの上場廃止一覧で `run_patch` と同じ規則を適用した一覧を返す。通信も書き込みもせず、移行の完了検査が使う。
