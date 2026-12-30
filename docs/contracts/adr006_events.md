# ADR-006 外部イベント取得の契約（K5）

対象コード: `src/stockradar/events/`、`src/stockradar/event_causes/`
設定: `config/data_sources.yaml`、`config/events.yaml`、`config/event_cause_daily.yaml`、`config/kabutan_name_aliases.yaml`

## 1. 公開 API（`stockradar.events.api`）

| API | 内容 |
|---|---|
| `EVENT_COLUMNS` | 従来の 14 列 + `event_status` |
| `enrich(frame, run_date, *, sources=None, cache=None, today=None)` | 指標表にイベント列を付ける |
| `fallback(frame, run_date, reason="events_job_failed")` | 処理自体が失敗したとき対象行を `unavailable` にする |
| `carry_over(frame, original, run_date, *, sources=None, cache=None, today=None)` | 再生成用。元の値を引き継ぎ、新たな対象だけ取得する |
| `coverage(manifest)` | `{"sources": {name: status}, "lookback_days": 20, "cutoff": "15:30"}` |
| `preflight()` | 設定・台帳・環境変数を通信なしで検査し `Outcome` を返す |
| `open_sources()` | 複数回の呼び出しで共有する提供元一式を作る |

戻り値 `EventResult(frame, outcome, manifest, cache, artifacts)`。`artifacts` には `events.jsonl`、`event_cause_summary.csv`、`event_cause_candidates.csv`、`event_manifest.json` が入る。0 件でもヘッダー付きで出す。

## 2. 入力と失敗

- 必須列は `code` と抽出条件が参照する列（`z_turnover_60`）。値は数値でも文字列でもよい。
- コードは文字列として扱う。出力の `code` 列は文字列になる。
- 列の欠落、空のコード、重複コードは `PipelineError("input_invalid")`。
- `run_date` と `today` は `date` で渡す。それ以外は `PipelineError("invalid_request")`。
- 設定・台帳・環境変数の不正は通信前に `PipelineError("preflight_failed")`。
- 提供元が不正な結果を返した場合は `PipelineError("events_contract_violation")`。
- 提供元の取得失敗や想定外の例外は例外にせず、その提供元の失敗として扱う。`MemoryError` だけは外へ伝える。
- `fallback` は対象を判定できない入力では全行を `unavailable` にする。`cache` は `None` を返す。

### 日次での実行形態

日次は `enrich` を子プロセス（`pipeline/events_child.py`）で呼ぶ。詳細は [adr006_pipeline.md](adr006_pipeline.md) 第 4.2 節。

- 子が受け取る環境変数は `EVENTS_` で始まるものに限る。イベント用の環境変数を増やすときもこの接頭辞を付ける。`.env` は読まない。
- 入力と出力の表は CSV、`outcome` と `manifest` は JSON を経由する。`artifacts` の名前は英数字と `_ . -` に限る。
- キャッシュと `artifacts` の保存は親が行う。`enrich` 自身は保存層に触れない。
- 子の異常終了（`enrich` の送出した例外を含む）、25 分の超過、3,072MB の超過では、親が `fallback` を呼んで続行する。
- 実行の取消では子を止め、`fallback` を呼ばずに終える。
- 再生成と訂正の `carry_over` は同じプロセスで呼ぶ。

## 3. データ源台帳

`config/data_sources.yaml` に kabutan、tdnet、yfinance、jpx の提供元、規約 URL、確認日、許諾状態、再配布、保持期間、許可ホストを登録する。

- kabutan と tdnet は、リポジトリ所有者が 2026-12-30 に現行の取得方法の適合を確認したこと（confirmed by owner）を記録している。再配布条件の詳細は記録していない。保持期間は本システムの運用上限である。
- yfinance と jpx は台帳導入前からの利用の継続（`existing_use`）として登録している。
- `permitted`、`confirmed_by_owner`、`existing_use` 以外、未登録、`review_by` 超過は拒否する。
- 他の領域からは `stockradar.events.registry.require_source(name)` または `check_sources(names)` を使う。
- `tests/adr006/test_events_registry.py` が新しいパッケージの文字列定数を走査し、台帳・基盤ホスト・`config/link_policy.json` のいずれにもないホストを検出する。

## 4. 対象期間

`run_date - 20 日` の 0:00 から `run_date` の 15:30（JST）まで。両端を含む。日次と再生成で同じコードを使う。

## 5. 取得結果と判定

`EventSource.fetch(request, cache) -> SourceResult`。

| 状態 | 意味 | 理由コード |
|---|---|---|
| complete | 全単位を取得 | なし |
| partial | 一部の日・銘柄が失敗 | `events_partial` |
| truncated | 上限到達、反復ページ、件数不一致、予算切れ | `events_truncated` |
| blocked | アクセス拒否・確認画面 | `events_blocked` |
| failed | 全単位が失敗 | `events_unavailable` |
| disabled | 無効 | 全て無効なら `events_disabled`（success） |

複数の状態が混在するときは blocked、truncated の順に優先する。縮退は提供元の状態だけで判定し、候補なしの比率は使わない。対象が 0 件なら通信せず complete とする。

行の `event_status`:

| 値 | 条件 | `event_cause_type` | 表示 |
|---|---|---|---|
| not_target | 抽出対象外 | 空 | 空 |
| found | 判定 A/B の候補あり | A / B | 上位 3 件 |
| none | 有効な全提供元が complete で候補なし | C | 従来どおり「材料不明・需給起因疑い」 |
| unavailable | 候補がなく、いずれかの提供元が不完全 | U | `research_prompt_block` に「イベント情報の取得状況」を追加 |
| not_collected | 全提供元が無効 | N | 同上 |

`unavailable` と `not_collected` の `event_news_*` は空にする。

## 6. HTTP

- `requests.Session` を共用し、`StockRadar/1.0` を名乗る。ブラウザを名乗る User-Agent は設定エラー。
- ホストごとに間隔を空ける（株探 3 秒以上、TDnet 1 秒）。
- タイムアウト、接続断、408、425、429、500、502、503、504 は最大 2 回、指数バックオフと揺らぎ付きで再試行する。`Retry-After` に従い、60 秒を超える指定や再試行後も続く 429 ではそのホストを止める。
- 401、403、405、451、202、`x-amzn-waf-action`、`cf-mitigated: challenge`、確認画面を検知したら再試行せず、その実行中は同じホストを呼ばない。
- 連続 3 回の失敗（解析失敗を含む）でそのホストを止める。
- 時間予算は全体 1200 秒、TDnet 400 秒、株探 800 秒。株探は異常度の大きい銘柄から取得する。呼び出し側の期限（`config/pipeline.yaml` の `deadlines.daily.events`、25 分）はこれより長くする。
- 転送は同じホスト・同じパスに限って追う。

## 7. ページ送りと解析

- TDnet: 日ごとに最終ページまで取得する。上限は 1 日 100 ページ・1 万件。見出しの日付、件数範囲、総件数、次ページを照合する。「開示された情報はありません」だけを 0 件とし、404 は失敗。リンク・表題・有効な銘柄コードのない行は総件数にだけ数え、`skipped_rows` に記録する。
- 株探: 最新ニュース一覧を、期間開始より古い記事か最終ページまで辿る。サイトの表示件数設定を 50 件にして要求回数を減らす。上限は 1 銘柄 10 ページ。総件数の表示がないため、反復ページ、ページ番号の不一致、日付順の乱れを truncated とする。期間の終わりが 7 日より古ければ月別アーカイブを使う。一覧領域が空のときだけ 0 件とする。
- 市場全体のニュース一覧は一覧の行から銘柄を特定できず、1 ページで数時間分しかないため採用しない。
- 直接取得するのは 30 日前まで（`availability_days`）。TDnet は公開期間、株探は運用上限による。

## 8. キャッシュ

`event_cache/current` に置く gzip JSON。

- TDnet は日ごとに全銘柄、株探は銘柄ごとに取得済み期間を持つ。株探は取得済み期間の最終日以降だけを取り直す。
- 当日より前の、完全に取得できた結果だけを保存する。
- 保持は 45 日（台帳の上限が短ければそちら）、容量は 8MB。超える分は古い日から捨てる。
- 読めないキャッシュは捨て、manifest の `cache_status` を `discarded` にする。

## 9. 正規の代替経路

WAF による遮断を恒久的に解消するには、提供元に呼び出し元を許可してもらうか、公式フィードの提供を受ける必要がある。本実装は遮断の回避（プロキシや IP の切替、偽装、CAPTCHA の解決、トークンの偽造、実行場所の移動）を行わない。

環境変数（すべて任意。`<SRC>` は `KABUTAN` または `TDNET`）:

| 変数 | 用途 |
|---|---|
| `EVENTS_DISABLED_SOURCES` | 無効にする提供元（カンマ区切り、または `all`） |
| `EVENTS_<SRC>_AUTH_HEADER_NAME` / `_VALUE` | 提供元が発行した資格情報ヘッダー。その提供元の接続先にだけ送り、記録しない。`FEED_URL` だけを設定した場合はフィードにだけ送る |
| `EVENTS_<SRC>_ENDPOINT` | 同じ形式を返す、提供元指定の接続先 |
| `EVENTS_<SRC>_FEED_URL` | 下記 JSONL 形式を返すフィード |
| `EVENTS_IMPORT_DIR` | 取込ファイル（`*.jsonl`）の置き場 |

接続先のホストは台帳の `authorized_hosts` に登録しておく。`User-Agent`、`Cookie`、`Referer`、送信元 IP を示すヘッダー、WAF トークンは指定できない。

`mode: auto`（既定）は取込で期間全体を賄える銘柄に取込を使い、残りを直接取得する。取込ファイルが壊れていた場合は、直接取得で補えても partial とする。`import` は取込のみ、`direct` は直接取得のみ。

### 取込形式

UTF-8 の JSONL。1 行目が見出し。

```json
{"type":"coverage","source":"kabutan","start":"2026-12-01","end":"2026-12-29T16:00:00","codes":"*","count":1,"channel":"収集経路の説明"}
{"code":"7203","published_at":"2026-12-29T10:00:00","title":"表題","url":"https://kabutan.jp/...","source_category":"材料"}
```

- 見出しの項目はすべて必須。`end` が日付だけならその日の終わりまで。`codes` は `"*"` か文字列の配列。複数ファイルで期間を隙間なく覆ってもよい。
- `count` または任意の `sha256`（見出し行の改行より後の内容）の不一致は truncated。
- 形式不正、宣言範囲外のイベントを含むファイルは取り込まない。
- 取込のみの場合、期間の一部しか覆えない銘柄は partial、全く覆えない銘柄は failed。
- イベント行の必須項目は `code`（文字列）、`published_at`、`title`。従来の JSONL と同じ項目を受け付け、省略された分類項目は表題から補う。

## 10. 重複除去・URL・採点

- 同じ銘柄・日時・表題、同じ開示書類 ID（TDnet と株探の PDF URL に共通の 18 桁）、提供元をまたぐ同日同表題の開示をまとめ、TDnet を優先する。書類 ID が異なるものは表題が同じでも別の書類として残す。TDnet 側を残すため、同じ開示が株探だけで得られた場合より判定が下がる（A から B）ことがある。
- URL は `core.links.safe_url` で検査し、外れたものは空にして `urls_rejected` に数える。
- 抽出と採点は従来の v2 のまま。TDnet は `category_signal` が 0.5 固定のため A にならない。当日の TDnet 開示の点数は既に 0.741 で A の閾値 0.72 を超えており、一律に引き上げると直近の開示の大半が A になり B/C の境界も動く。過去の A 判定 22 件も広報や英文の PDF が多い。是正には採点の再調整が必要なので変更していない。

## 11. 再生成（carry_over）

- 元の行が対象で `found` か `none` なら、元の 14 列を引き継ぐ。旧 CSV は `event_cause_type` から状態を推定する。URL の検査だけは行う。
- 新たに対象になった行と、元が `unavailable` / `not_collected` の行は取得する。期間全体を賄えない提供元には通信しない（manifest の `out_of_range`）。その場合は degraded（`events_unavailable`）となり、候補がない行は `unavailable` になる。直接取得できるのは期間の開始日が 30 日前以降、つまり `run_date` が 10 日前以降の日に限られる。
- 対象でなくなった行は `not_target`。
- 複数日を処理するときは前の `cache` を次へ渡す。同じ日に実行する呼び出しは、遮断状態と要求数の上限（600）をキャッシュ経由で共有する。
- 新たに取得する行がなければ通信せず、`coverage` の `sources` は空になる。

## 12. 冪等性

同じ入力と取得結果からは同じ表を返す。イベント列を含む表を渡した場合は置き換える。キャッシュの直列化は決定的である。
