# ADR-006 共通計算エンジンの契約（K2）

対象コード: `src/stockradar/engine/`、`src/stockradar/utils/candle_descriptor.py`、`src/stockradar/storage/web_asof_bundle.py`（追加分）
設定: `config/metrics/*.yaml`（計算パラメータ）、`config/engine.yaml`（品質判定・比較・投影・急増日の閾値）
テスト: `tests/adr006/test_engine_*.py`

エンジンは計算だけを行い、保存・通信・環境変数の参照をしない。読むのは上記の設定ファイルと `config/jpx_limit_table.yaml` だけである。同じ入力からは同じ出力が得られる。

## 1. 公開 API（`stockradar.engine.api`）

| API | 内容 |
|---|---|
| `resolve_catalog(fingerprint) -> Catalog` | fingerprint からカタログを引く |
| `all_catalogs() -> list[Catalog]` | 登録済みの全カタログ |
| `compute_history(series, benchmarks, catalog, start=None) -> DataFrame` | 1 銘柄の全日付の指標 |
| `compute_daily(series, benchmarks, catalog, run_date, names, *, enforce_quality=True, precomputed=None) -> DailyResult` | 日次の指標表と品質判定 |
| `daily_columns(catalog) -> list[str]` | 日次表の列順 |
| `market_surge(frame) -> dict` | 市場全体の急増日の判定 |
| `build_snapshot_parts(frame, catalog, *, set_id, run_date, input_fingerprint, input_id) -> list[DerivedPart]` | 日次 snapshot |
| `read_snapshot(b) -> DataFrame` | 新旧の snapshot を読む |
| `build_bundle_parts(frame, series, benchmarks, catalog, *, set_id, run_date, input_id, input_sha256, columnar=True, extra=None, precomputed=None) -> (list[DerivedPart], Outcome)` | Web バンドル |
| `bundle_axis(run_date) -> list[date]` | バンドルの 60 営業日の軸 |
| `precompute_history(series, benchmarks, catalog, start=None, *, variants=()) -> PrecomputedHistory` | 複数日の再生成用の事前計算（キャッシュ） |
| `build_projection(series, benchmarks, catalog, dates, *, blocked=None) -> DataFrame` | 履歴投影 |
| `projection_quality(proj, *, elapsed, snapshots) -> (dict, Outcome)` | 投影の品質記録と判定 |

日次計算、バンドル、投影はすべて同じ計算関数（`engine.compute.compute`）を使う。

## 2. カタログ

- カタログは 64 桁の fingerprint で指定する。引数なしの読込はできない。
- 形式不正、未登録、読込失敗、未対応の指標、パラメータの過不足、定義内の矛盾は `PipelineError("catalog_mismatch")`。
- 計算パラメータは fingerprint の対象である `definition_canonical` からだけ取る。`rsN_*` の窓はキー名の N。窓内の最小標本数 `max(20, int(窓 × 0.7))` は計算式の一部として固定する。
- `Catalog` は `spec`、`fingerprint`、`metric_keys`（カタログ順）、`benchmarks`（`topix`、`nikkei` の順）、`metrics`、`set_key`、`value_types`、`required_bars` を持つ。

対応カタログ（fingerprint はテストで固定）:

| ファイル | 指標数 | fingerprint |
|---|---|---|
| `metric_set_v1.yaml` | 21 | `1d63b2856e4db1688df097c41fa9c0d9f0a2824d6c142f727309d98626db34af` |
| `metric_set_v1_1.yaml` | 23 | `04f32c67f984ad43776312cf34fc4ef00abb29930334fda02828e53397d234c6` |
| `metric_set_v1_1_free.yaml` | 15 | `603911261d9dfb93c4dc737c25b9f3fb8c6ac9b90b79ced5062ef461a8c4d59d` |
| `metric_set_v1_free.yaml` | 13 | `4dca11eaed323f8fb409830580a92033dd3648ce76ec59e2c2292ec14c2f7c69` |

### 必要本数

`lookback_trading_days`（fingerprint 対象外）は、入力窓がすべて埋まるのに必要な本数（評価日を含む）とする。

| 指標 | 式 | 現行値 |
|---|---|---|
| `turnover_yen` | 1 | 1 |
| `price_change_pct` | 2 | 2 |
| `z_turnover_N`、`turnover_ma_ratio_N` | `z_lookback + 1` | 61 |
| `perfect_order_days` | `max(min_history_days, 最長 SMA)` | 220 |
| `rsN_*` | `N + 1` | 32 / 64 / 127 / 253 |
| `rs_acceleration_*` | `long_window + 1` | 253 |
| `rs_acceleration_zscore_*` | `long_window + z_lookback` | 312 |
| `beta_adjusted_rs_*` | `return_window + beta_window + 1` | 379 |
| `information_ratio_*` | `window + 1` | 64 |
| `rs_sma75_*` | `sma_window + rs_window` | 106 |

`rs_acceleration_zscore_*` と、上場が遅い銘柄の `information_ratio_*`・`beta_adjusted_rs_*` は、これより短い履歴でも部分窓の値を出す。`perfect_order_days` の 220 は値を出せる最小本数で、連続日数を正しく数えるための助走は `projection.warmup_bars`（1,000）を目安とする。

## 3. 計算

- 入力は `PriceSeries`。index は tz なしの昇順・一意の日付、列は OHLCV、`scale` と `split_scale` は正の有限値。違反は `input_invalid`。
- 意味は従来の 1 日ずつの実装と同じ。許容誤差は `max(1e-9, |x| × 1e-8)`、整数は完全一致。
- 出力型は整数指標が `Int64`、それ以外が `float64`。有限でない値は欠損にする。
- `turnover_yen` は `(Close × scale[t]) × (Volume / split_scale[t])`。`z_turnover_N` と `turnover_ma_ratio_N` は、窓全体を評価日 t の尺度に戻して計算する。
- ベンチマーク相対の指標は、銘柄とベンチマークの日付の和集合を軸にする。
- `perfect_order_days` の連続が判定可能な最初の足まで遡る場合、打ち切りフラグを立てる。フラグは日次の `report` と投影の列に出し、日次表と snapshot の列には加えない。
- `compute_history` の index は銘柄の日付（名前 `date`）、列は `catalog.metric_keys`。`start` は出力行を絞るだけで値を変えない。
- 既知の制約: 2 本の SMA が数学的に等しい日は、従来実装と同じく浮動小数点の丸め誤差で大小が決まる。後の配当調整で尺度が変わると、`compute_history` と履歴投影の `perfect_order_days` がまれにその日時点の計算と食い違う。日次表とバンドルは、事前計算を使う場合もその日時点の尺度で計算する。

### ベンチマーク

カタログが要求するベンチマークについて、次のいずれかなら全経路で `PipelineError("benchmark_missing")` を送出する。`enforce_quality=False` の場合も停止する。

- 存在しない、空、形式不正、終値に非有限値がある。
- `compute_daily`・`build_bundle_parts`: `run_date` の足がない。
- `build_projection`: `dates` のいずれかの足がない。
- `compute_history`: 最終日が銘柄の最終日より前。

## 4. ローソク足

- 前日終値の二重シフトを修正した。`compute_true_range` と `compute_candle_features` の `prev_close` は、各行に対応する前日終値（`df["Close"].shift(1)`）として受け取る。
- 比率は小数 9 桁、価格は小数 4 桁に丸めてから比較する。
- ギャップが前日終値の 30% 以上なら、ATR の有無にかかわらず `ACTION_SUSPECT` とする。
- `compute_candle_descriptors_batch(df, scale=None, positions=None, atr_period=14, percentile_window=252)` は特徴量を 1 回だけ計算し、`candle_labels` と `price_text` の表を返す。値幅判定と窓判定は各日の尺度（`× scale[t]`）で行う。各日の結果は、その日までの系列をその日の尺度にして `compute_candle_descriptors` を呼んだ結果と一致する。
- 先頭の足と 2 本未満の系列は `("", "")`。
- 制限値幅表が壊れているか空なら例外にする。日次計算では `preflight_failed`。ファイルが存在しない場合だけ既定表を使う。

## 5. 日次計算

`DailyResult(frame, outcome, report)` を返す。

- 列順は従来の日次 CSV と同じ（`date`、`code`、銘柄単独の指標、リンク 6 列、`n_bars_used`、`name`、`candle_labels`、`price_text`、ベンチマーク相対の指標）。行は `code` の昇順。
- `run_date` より後の足は使わない。`run_date` の足がない銘柄は除外し、`report["excluded"]` に記録する。
- 欠損率の分母は「行数 × カタログの指標数」、列ごとは行数。

| 条件 | 理由コード | 判定 | `enforce_quality=False` |
|---|---|---|---|
| 全体の欠損率 > 1% | `metrics_missing` | degraded | 記録のみ |
| 全体 > 5% またはいずれかの列 > 10% | `metrics_missing_exceeded` | failed | 記録のみ |
| ローソク足の失敗 ≥ 1 | `candle_errors` | degraded | 記録のみ |
| ローソク足の失敗 ≥ 10 | `candle_errors_exceeded` | failed | 記録のみ |
| 除外 ≥ 3 | `price_exclusions` | degraded | 適用 |
| 除外 ≥ 10 | `price_exclusions_exceeded` | failed | 適用 |
| 銘柄名が空、または 0 行 | `input_invalid` | failed | 適用 |

判定が failed のとき `frame` はヘッダーだけの空表になる。ローソク足の計算に失敗した銘柄は 2 列を空にする。

`report` の項目: `run_date`、`catalog`、`enforce_quality`、`excluded`、`rows`、`missing_rate`、`missing_rate_by_column`、`missing_cells`、`candle_errors`、`perfect_order_censored`（`flag`、`count`、`codes`）、`quality_gate`（`reasons`、`enforced`）、`market_surge`、銘柄名が空のときは `unnamed`。

### 市場全体の急増日

`market_surge` は `{"ratio": float, "surge": bool, "note": str | None}` を返す。`ratio` は `z_turnover_60 > 2` の行数 ÷ 全行数。15% を超えると `surge=True` となり、`note` に注記が入る。

## 6. snapshot

- `snapshot`（Parquet）と `snapshot_manifest`（JSON）の 2 つ。形式と `logical_digest` は `stockradar.storage.derived_snapshot` に従う。
- 入力表は型付きでも CSV 由来の文字列でもよい。`code` とカタログの全指標が必須。空表、列不足、`code` の重複、日付の不一致、数値でない値は `input_invalid`。`set_id` か `input_fingerprint` が空なら `invalid_request`。組立ての失敗は `snapshot_failed`。
- manifest の `generation_id`、`source_github_run_id`、`mode` は書込み時に決まるため null とし、`input_id` を加える。
- `read_snapshot` は index `code`（昇順）、列は指標キー。旧 Parquet（`_flags` 列は除く）、JSON 代替形式、旧 `{code: {metric: value}}` 形式を読める。gzip も可。読めなければ `input_invalid`。

## 7. Web バンドル

`web_asof_bundle`（`topix`、`nikkei`）と `web_asof_manifest` の 3 つを返す。論理スキーマは `docs/contracts/web_asof_bundle.schema.json`。

- 行と系列のキー順、小数 6 桁の丸めは従来と同じ。全行のキー順は一致する。
- 軸は `core.calendar` による `run_date` までの 60 営業日。足のない日は null。最終足は入力表の値を使う。
- `csv_source` は常に `enriched_csv`。
- 行に `event_status`（`not_target`、`found`、`none`、`unavailable`、`not_collected`）を加える。列のない旧 CSV からはイベント処理の引き継ぎと同じ規則で推定する。
- 最上位の任意項目は `extra` から取る。`event_coverage` は指定時のみ、`market_context` は未指定なら `market_surge` の結果、`input` は未指定なら `input_id` と `input_sha256`（どちらかが null なら省略）。
- ニュースの URL は `core.links.safe_url` で検査し、通らない URL は外して件数を記録する。
- `core.bundle_codec.pack` で符号化する。列指向を指定して通常形式に戻った場合は `bundle_encoding_fallback`（success）。`logical_digest` は符号化方式に依存しない。

| 条件 | 結果 |
|---|---|
| 営業日でない、`set_id` が空、未知の `extra` | 例外 `invalid_request` |
| カタログに系列の指標がない（対応は `metric_set_v1_1` のみ） | 例外 `catalog_mismatch` |
| 必須列の不足、イベント列の一部不足、空表、空の銘柄名、不正な `event_status`・`extra`、当日の足がない銘柄 | 例外 `input_invalid` |
| `rs_sma75` の非 null 率 < 98%（分母は銘柄とベンチマークの双方に必要本数がある行） | `([], failed bundle_failed)` |
| 圧縮後 8 MiB 以上 | `([], failed bundle_failed)` |

イベント列がすべてない表は受け付け、全行を `not_collected` として `event_columns_absent` を記録する。最終足と再計算値の不一致（`last_bar_mismatches`）、拒否した URL（`rejected_urls`）、営業日外の足（`off_calendar_bars`）は `Outcome.detail` に記録する。

### 事前計算

事前計算はキャッシュであり、計算対象も結果も変えない。`start` には最初の再生成日を渡す。その日のバンドルに必要な 59 営業日前から計算する。

- 計算対象は渡された `series` だけで決まる。空の `series` や欠けた銘柄を事前計算で補わない。
- 対象日までの日付、四本値、出来高、`scale`、`split_scale` が完全に一致するときだけ使う。一致しなければ、渡された系列でその場で計算する。
- ベンチマークが一致しない場合と範囲より前の日は、事前計算を使わずに計算する。
- `variants` には `(銘柄, 系列)` を渡せる。後に権利イベントがある銘柄について、イベント前の尺度の系列を持たせる用途で、使うときに計算する。
- カタログの不一致は `catalog_mismatch`。

## 8. 履歴投影

- `dates`（重複を除いて昇順）× 全銘柄の全組合せを `(date, code)` の昇順で返す。
- 列は `date`（datetime64）、`code`（category）、カタログ順の指標、`reason`（category）、`perfect_order_censored`（bool）。
- 足のない行は全指標が null。`reason` は最初の足より前が `pre_listing`、それ以降が `suspended`、足が 1 本もない銘柄が `no_data`。足のある行は null。
- `blocked` は `{銘柄: ((開始日, 理由), ...)}`。開始日以降の行は空にし、`reason` を `quarantined` か `unverified` にする。複数あれば先に挙げたものを優先する。未知の理由は `invalid_request`。
- `dates` が空なら `invalid_request`、`series` と `blocked` がともに空なら `input_invalid`。

`projection_quality` の記録: 件数（`rows`、`dates`、`codes`、`rows_with_bar`、`rows_by_reason`）、欠損（`missing_cells`、`missing_rate`、`missing_rate_by_column`、`worst_day`、`max_daily_missing_rate_by_column`、`suspended_rate`）、利用不可（`blocked`）、打ち切り件数、`digest`、`elapsed_seconds`、`budget_seconds`、`snapshot_diff`、`warmup`、`status`、`reasons`。欠損率は足のある行だけで数える。売買停止率の分母から `pre_listing`、`quarantined`、`unverified` の行を除く。

| 条件 | 理由コード | 判定 |
|---|---|---|
| 列・型の不一致、重複、順序違反、格子の欠け、理由付きの行に値がある | `projection_invalid` | failed |
| いずれかの日の欠損率 > 1% または列 > 10%、売買停止率 > 1%、足のある行が 0 | `projection_missing` | degraded |
| `elapsed` > 600 秒 | `projection_over_budget` | degraded |

snapshot との差は第 3 節の許容誤差で数えて記録する。過去の snapshot は当時の入力による値なので、差だけでは判定を変えない。
