# ADR-006 価格ストア契約（K1）

実装は `src/stockradar/prices/`、公開 API は `stockradar.prices.api`、しきい値は `config/price_store.yaml`、補正表は `config/price_overrides.yaml`。

## 1. 調整方針

- 方針は `split_and_dividend`（分割と配当の両方を調整）。従来 `auto_adjust=True` で意図していた調整を正しく適用するもので、指標セットの版と fingerprint は変えない。方針名は `config/price_store.yaml` の `adjustment_policy` と本書に置く。
- 配当係数は `1 − 配当 ÷ 前日終値`（分割後の尺度）。スピンオフは一律には調整しない。
- `asof` 以前のイベントだけを適用する。最終足の尺度は未調整と一致し、当日の売買代金は未調整の終値×出来高に等しい。
- `split_only` も指定できる。未知の方針は `PipelineError("invalid_request")`。
- 未調整価格は内部保存に限り、配布しない。

## 2. 保存形式

`PriceStore` / `IndexStore` は不変オブジェクトで、parquet 群と `manifest.json`（各ファイルの SHA-256）を 1 つの zip にまとめる。同じ内容からは同じバイト列ができる。保存先は `cache/ohlc-store-v3/` と `cache/index-store-v2/`。形式は `adr006-prices-2`。旧形式からの変換は用意しない。

| 表 | 内容 |
|---|---|
| `meta` | 形式、開始日、最終実行日、取込済みの上限日 `settled_through`、使用済み承認など |
| `codes` | 銘柄ごとの本数、`legacy`、上場前判定と除去境界 |
| `bars` | 未調整 OHLCV（提供元の値） |
| `filled` | 旧キャッシュから補った日 |
| `actions` | 権利台帳（銘柄、権利落ち日、種別 `split`/`dividend`/`spinoff`、値、`first_seen`、`revision`）。改訂は追記し、値 0 は取消。`first_seen` はそのイベントを最初に観測した日 |
| `overrides` | その時点の補正表の写し |
| `quarantine` | 隔離状態と履歴 |
| `findings` | 通した超過、受容、不正配当、確認待ち |
| `exclusions` | 除外記録と事後分類 |
| `exemptions` | 特例分 |
| `mismatches` | 食い違い（識別子、種類、対象範囲、検出日、状態 `open`/`long_hold`/`kept`、失敗理由、観測値） |
| `legacy` | 旧データ扱いの根拠（廃止日、理由、根拠にした一覧） |

日付は 1970-01-01 からの日数。配当額は権利落ち日の分割後 1 株あたり。破損、チェックサム不一致、種別違いは `PipelineError("price_store_corrupt")`。

保存と読込の両方で次を検査し、違反は `price_store_corrupt` とする。`settled_through` より後の足とイベントがないこと、旧データ扱いの全銘柄に根拠があること、未解消の食い違いが 1 銘柄 1 件以下であること。

## 3. 公開 API

| API | 内容 |
|---|---|
| `PriceStore.to_bytes()` / `from_bytes(b)` | 直列化 |
| `codes()` / `last_date()` / `start_date()` | 銘柄一覧、最終足の日、開始日 |
| `settled_through()` | 取込済みの上限日 |
| `load_view(codes, asof, policy="split_and_dividend")` | `SeriesView(series, unavailable)`。`unavailable` は使えない銘柄と理由（`absent`、`no_bars`、`quarantined`、`unverified`）。隔離は発生日以降、未照合は第 5 節の範囲に及ぶ。キーは渡された表記のまま |
| `load_series(codes, asof, policy=...)` | `load_view` の `series` |
| `load_range(codes, last)` | 複数日用の `RangeView(series, blocked, absent)`。`blocked` は銘柄ごとの `(開始日, 理由)` で、判定は `load_view` と同じ。利用側は開始日以降を使わない |
| `action_days(codes, after, last)` | 期間内の補正後の権利落ち日 |
| `fingerprint(codes, asof)` | 論理入力ハッシュ |
| `flags(asof=None)` / `findings()` / `quarantines()` / `mismatches()` / `legacy_codes()` / `actions(code)` / `exclusions()` | 監査用の読み出し |
| `IndexStore.load_benchmarks(asof)` / `load_benchmark_range(last)` | `{"topix", "nikkei"}` とその複数日版 |
| `settle_minutes()` / `settled_session(now)` | 確定までの猶予と、`now` 時点で確定済みの最後の営業日 |
| `update_prices(store, codes, run_date, provider, *, now, attempt="normal", approval=None, sleep=time.sleep, config=None, overrides=None)` | 日次更新 |
| `update_index(store, run_date, provider, *, now, attempt="normal", sleep=time.sleep, config=None, overrides=None)` | ベンチマーク更新 |
| `build_initial(codes, provider, *, now, legacy=(), delisted=None, delisted_source="", sleep=time.sleep, config=None, overrides=None)` | 初回構築 |
| `fetch_for_universe(codes, asof, provider, min_bars=300, *, now, config=None, overrides=None)` | 月次選定用の取得。ストアに書かない |
| `read_legacy_zip(b)` | 旧 `ohlc_store.zip` の読み込み |

`config` は設定の部分上書き、`overrides` は補正表の差し替え（`None` で設定ファイル）。`FakeProvider` に対しては既定の `time.sleep` を実行しない。

### 確定済みの営業日

- 日足は取引終了の 15 分後（`ingest.settle_minutes`、現在は 15:45 JST）に確定したとみなす。判定は `core.calendar.settled_session` の 1 か所。
- 取得を伴う 4 つの API は、タイムゾーン付きの `now` を必須とする。呼び出し側は処理の開始時に 1 回だけ決めた値を渡す。
- 取得と解析は `ingest.fetch_parsed` だけが行う。後の分割を戻した後で、上限日より後の足、イベント、不正値を捨て、件数を `unsettled_dropped` に記録する。迂回する呼び出しはテストで禁止する。
- 分割比が 0.001 未満（`ingest.min_split_ratio`）の株式併合を含む個別銘柄の応答は、上限日より後の併合も含めて判定し、全体を採らない（`extreme_split`）。上場廃止に伴う極端な併合は、提供元が過去の足へ反映したかどうかが定まらず、未調整値へ戻すと価格の精度と配当が失われるため。採らなかった応答は空応答と同じに扱い、理由を `extreme_split:<日付>:<比>` として残す。既存の銘柄は保存済みの足を使う。

### 結果と冪等性

- `UpdateResult(store, excluded, outcome, report)`。失敗は例外にせず `outcome.status == "failed"` で返し、`store` は入力のまま（`None` 入力なら空のストア）。
- 入力のストアは変更しない。同じ日を同じ入力で再実行してもストアは変わらない。
- タイムゾーンのない `now`、不正な `run_date`（休場日、未確定の日）、空の銘柄一覧、未知の `attempt`、不正な `approval` は `invalid_request`。設定や補正表の不備は `preflight_failed`。
- `attempt="replay"` は、未照合を除き当日足が既にある銘柄を取り直さず、巡回照合と繰り上げを行わない。結果の永続化は呼び出し側が決める。

## 4. 保持期間

開始日は初回 2022-06-01。最古の出力日（2026-07-02）から 5 年を超えた後は、暦年に 1 回だけ「実行日の 5 年前 − 1,000 営業日」へ繰り上げる。全足が範囲外になった銘柄はその時に落とす。

## 5. 取込

1. 差分取得は「最終日の 10 営業日前から現在まで」。過去日の実行でも現在まで取得し、後の分割を戻す。
2. ストアにない銘柄は開始日から全期間を取得する。
3. 新しいイベントは台帳に追記するだけで、過去の足は書き換えない。
4. 重複区間の価格かイベントが食い違えば全期間を取り直す。取り直せなければ未照合にする。出来高だけの修正はその足だけ更新して記録する。
5. 取り直しは足単位で併合する。応答にない足と不正な足は既存値を残す。空応答、重なりなし、イベントの全滅、既存足の書き換えで新たな異常が生じる応答は採らず、`report.ingest.kept_existing` に記録する。
6. 毎日 1/20 の銘柄を全期間照合する。3 月末・9 月末の権利落ち後 20 営業日は、その日にイベントのあった銘柄を先に回す。全期間取得を受け入れられなかった銘柄は同じ実行内で差分取得に切り替え、`report.ingest.rotation_deferred` に記録する。
7. 対象外の銘柄も保持期間中は残す。
8. 先頭 5 本以内から 20 本以上続く出来高 0 の区間は、初回取込時にだけ判定して除き、結果を保存する。開始日の境界から続く区間も除き、`trimmed_boundary` として区別する。繰り上げ後に再判定しない。

足のない日のイベントは台帳に残し、直後の足に適用する。最終足より後のイベントは足が届くまで適用しない。休場日の足は拒否する。

### 未照合

| 状況 | 扱い |
|---|---|
| 食い違いの後、取り直しが失敗・拒否された | 未照合として記録し、同じ実行内で再試行する。残れば当日足があっても除外する |
| 取り直しの応答が食い違いの対象を含まない | 併合せず未照合のまま（`mismatch_not_covered`） |
| 未照合が残ったまま次の実行が来た | `replay` を含めて確かめる。差分取得で対象範囲全体の一致を確認できたとき（`agreed`）、または対象を覆う全期間応答を受け入れたとき（`refreshed`）に解除する |
| 食い違いがなく、取得の一時的な失敗時に当日足が保存済み | 保存済みの足を使い、`verification=reused` と記録する |

- 種類は `price_mismatch`、`action_mismatch`、`no_overlap`、`rejected`（ベンチマーク）。価格だけの食い違いは最初の食い違い日以降、それ以外は全期間の読み出しを止める。更新と読み出しは同じ判定を使う。
- 検出から 10 営業日で `long_hold` に移る。扱いは大幅隔離の長期保留と同じで、以後も毎回確かめる。
- `report.unverified` に `active`、`opened`、`resolved`、`moved_to_long_hold` を出す。

## 6. 検査と隔離

基準値段 = 前日終値 ÷ 分割比 − 配当。高値・安値が `config/jpx_limit_table.yaml` の値幅を 2% 超えた足を分類する。

| 分類 | 条件 | 扱い |
|---|---|---|
| `absurd` | 20 倍超、1/20 未満、超過 20 倍超 | 大幅として隔離 |
| `split_misaligned` | 前後 5 本の分割比に一致 | 大幅として隔離 |
| `expanded_limit` | 直前 2 日が同方向の制限値で超過 4 倍以内 | 通して記録 |
| `post_listing` | 上場直後 5 本 | 通して記録 |
| `minor` | 超過 1.25 倍以内 | 通して記録 |
| `moderate` | 0.65 < 比 < 1.55 | 隔離 |
| `large` | それ以外 | 隔離 |
| 不正な足 | 非有限値、0 以下、高安の矛盾 | その足を拒否 |
| `invalid_dividend` | 前日終値の 50% 以上 | 適用せず記録 |
| `unscaled_dividend` / `partial_adjustment` | 分割日の過大配当 / 出来高が 100 株単位から外れる短い区間 | 値は通し `price_review_pending` |

- 新しい異常は全期間を取り直してから隔離する。隔離中の銘柄は毎日取り直し、解消すれば解除する。比率の推測による自動補正はしない。
- 中程度は 10 営業日変化がなければ `auto_released` とし、`price_quarantine_released` と `flags()` で示す。
- 大幅は 10 営業日で `long_hold` に移る。長期保留は除外数に数えず、6 件以上で `price_long_hold`。週の最初の実行で `report.notices` に `long_hold_weekly` を出す。実行経路はこれを `price_long_hold_weekly`（degraded）として通知する。
- 新規編入銘柄の過去の異常は発生日から数える。

## 7. 補正表

全項目に `code`、`type`、`note` が必須。任意で `evidence`、`verified`、`reviewed`。提供元の値は残し、読み出しと検査の時に記載順で重ねる。

| type | 項目 | 意味 |
|---|---|---|
| `accept` | `date`、任意 `expect_ratio` | 受容。確認待ちの解消にも使う |
| `hold` | 任意 `date` | 除外継続（長期保留）。項目を消すと再判定 |
| `accept_missing` | `date` | ベンチマークの既知の欠損 |
| `scale_bars` | `start`/`end`、`price_factor`、任意 `volume_factor`・`scale_dividends` | 区間の倍率補正 |
| `drop_bars` | `start`/`end` | 区間を除く |
| `set_dividend` / `set_split` / `set_spinoff` | `date`、`value` | イベントの設定。0 で取消 |
| `move_split` | `date`、`to` | 分割日の移動 |
| `keep_stored` | `mismatch`、`evidence` | その食い違いについて保存値を採る。同じ観測値は以後も食い違いに数えない |
| `accept_refresh` | `mismatch`、`evidence` | その食い違いについて、検査で拒否された取り直しを受け入れる |
| `accept_short_history` | `max_missing`、`evidence` | 初回構築で、欠けが `max_missing` 本以下の短い履歴を通常の銘柄として採る |
| `defer_build` | `evidence` | 初回構築を見送り、日次の新規取込に任せる |

`expect_value` と `expect_date`+`expect_close` は、提供元の値が一致するときだけ適用する条件。補正表の変更は次の更新で反映される。

末尾 4 種は運用者の判断で、`evidence` が必須。`mismatch` には `report.unverified.active[].id` を書く。識別子は内容から決まるので、失敗して保存されなかった実行の食い違いにも、次の実行で同じ食い違いを検出した時点で判断が効く。同じ対象への重複は `preflight_failed`。判断は指紋に含めない。

## 8. 取得状態と除外

`report.status[code]` は `fetch_outcome`（`ok`/`no_new_data`/`error`/`not_needed`）、`freshness`（`current`/`missing_run_date`/`absent`）、`verification`（`verified`/`reused`/`unverified`/`none`）、`history`（`sufficient`/`short`、272 本）、`bars`、`attempts` を持つ。

- 当日足がない銘柄と未照合の銘柄は履歴長に関係なく再試行する（60 秒間隔で 2 回）。
- `excluded` の値: `missing_bar`、`fetch_error`、`no_data`、`quarantined`、`unverified`、`legacy_only`、`long_hold`、`exempted`。
- 除外合計（`long_hold` と `exempted` を除く）は 0〜2 件が正常、3〜9 件が `price_exclusions`、10 件以上が `price_exclusions_exceeded`。取得エラーは 1 件から `price_fetch_error`、未照合は 1 件から `price_unverified`。
- 同じ銘柄が 5 営業日続けて除外されるごとに `price_repeated_exclusion`。
- 後から届いた足を `late_no_trade`（出来高 0）か `late_arrival` に分類する。直近 60 営業日に `late_no_trade` が 2 回以上ある銘柄は再試行しない。

### 分割の一斉遅延と承認

- 上限超過のうち、同じ権利落ち日に始まった大幅隔離を除けば 9 件以下になる場合は `price_split_delay_suspected`。
- `retry_late`、`recover`、または権利落ち日より後の実行で、該当が Core の 4% 以下なら特例分にして `price_split_delay_exempted`。
- それ以外の停止は `approval={"date": 対象日, "max_count": 上限}` で 1 回だけ解除できる。除外合計が上限以下なら全件を特例分にする。
- 特例分は解消まで `price_exempted`。10 営業日を過ぎると長期保留に移る。

## 9. ベンチマーク

1475.T を 1306.T・1308.T・1348.T の騰落率の中央値と比べる。乖離 5% 超は当日分だけ `benchmark_divergence`。乖離 15% 超と日次変動 20% 超は全履歴を対象に `benchmark_invalid`。日経平均は日次変動 20% 超で停止。比較先がない日は日次変動だけで判定する。当日足の欠落と未知の欠損日は `benchmark_missing`。

- 必須のベンチマークは、その実行で受け入れた応答に当日足があることを要する。なければ `benchmark_missing`。`attempt="replay"` に限り、一時的な取得エラーなら保存済みの足を使える。
- 応答を拒否した銘柄は未照合（`rejected`）として記録する。未照合の比較用 ETF は比較から外す。

## 10. 初回構築と旧データ

- 未処理の過去異常が 1 件でもあれば `price_store_unreviewed`。一覧は `report.unreviewed`。
- 旧キャッシュのある銘柄が、2 回の再試行後も取得エラー、空応答、`extreme_split`、5 本を超える欠けのいずれかなら、次のように扱う。`extreme_split` で採らなかった銘柄は、旧キャッシュの有無にかかわらず `report.rejected_responses` に残す。
  - `delisted`（銘柄 → 廃止日）にあり、廃止日が観測日以前の銘柄は `legacy_adjusted` で取り込み、廃止日と `delisted_source` を記録する。古い世代は重なる 20 本の価格比・出来高比のばらつきが 0.1% 以内なら継ぎ足す。
  - それ以外（廃止予定を含む）は 1 件でも `price_build_incomplete` で失敗し、何も作らない。一覧は `report.incomplete`。`accept_short_history` か `defer_build` があれば従い、`report.build_decisions` に残す。
- 旧キャッシュのない銘柄の取得失敗は従来どおり除外し、日次の新規取込に任せる。
- 取得エラーによる旧データへの退避は 9 銘柄まで。
- 廃止日以降の対象に旧データ扱いの銘柄があれば全期間を取得する。欠けが 5 本以下で当日足があれば通常の銘柄に切り替える（`report.ingest.revived`）。揃わなければ `legacy_only` として除外数に数える。廃止日より前の日は旧データを使う。
- 個別に欠けた足と、孤立した桁違いの足は、前後の比が一定なら旧キャッシュから補う。

## 11. 月次選定用の取得

`UniverseFetch(status, series, detail)`。不正な `now` と未確定の `asof` は `PipelineError("invalid_request")`。取得失敗は `error`。提供元に履歴がない銘柄は `ok` で空の系列と `detail="no_data"`。`extreme_split` で採らなかった銘柄も同じ扱いで、`detail="extreme_split"`。異常は `detail` に `anomaly:<日付>:<分類>` として記す。短い取得窓の先頭から埋め草が続く銘柄は、ストアの開始日から取り直して判定をそろえる。

## 12. 提供元

`Provider.fetch(symbols, start)` は `FetchResult(status="ok"|"empty"|"error", frame, detail, attempts)` を返す。`YFinanceProvider` は `yf.download(auto_adjust=False, actions=True, start=...)` を 100 銘柄ずつ呼び、エラーを間隔を空けて再試行する。バッチ内の大量の空応答はエラーとみなし、全滅が 2 バッチ続いたら残りもエラーで返す。

## 13. 入力の指紋

`asof`、銘柄集合、`asof` 以前の足と有効なイベント、`asof` 以前に効く補正（注記を除く）の SHA-256。取得日、改訂履歴、対象外銘柄、運用者の判断は含めない。
