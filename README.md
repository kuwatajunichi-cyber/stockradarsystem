# Stock Radar System

## Document

- **ドキュメント索引（正本）**: [docs/INDEX.md](docs/INDEX.md)  
  Raw: <https://raw.githubusercontent.com/kuwatajunichi-cyber/stockradarsystem/refs/heads/main/docs/INDEX.md>
- **設計と運用**: [ADR-006](docs/adr/adr-006-pipeline-rebuild.md)、[運用手順](docs/operations/adr006_runbook.md)。開発の原則は [.cursor/rules/quality-governance.mdc](.cursor/rules/quality-governance.mdc)。

## 概要

Stock Radar System は、日本株市場を対象に、相対的に注目度が急浮上している銘柄群を
定量指標にもとづいて日次で抽出・可視化するデータパイプライン型システム。

本システムは投資判断や売買シグナルの提示ではなく、「調査対象候補の抽出」に特化する。
日次成果物は XLSX / CSV で配布し、内部向けの Web UI でも閲覧できる（[docs/contracts/adr006_web.md](docs/contracts/adr006_web.md)）。

> This repository contains research and experimental code for market analysis.
> It does not provide investment advice.

---

## 重要事項（データ取得・利用ポリシー）

- 本リポジトリは研究・検証目的のコードおよび設計を含む。
- データ取得は、各データ提供元の利用規約・robots.txt・レート制限等を順守すること。
- 本システムは、取得元の生データ（例：生のOHLCV等）を再配布しない設計とする。
- データ取得手段は差し替え可能な構造とし、特定提供元への恒久依存を前提としない。
- 本リポジトリに含まれるコードおよび設計は、特定のデータ提供元や取得手段の継続的利用を保証しない。
- 実行環境における具体的なデータ取得設定（頻度・接続方法・認証情報等）は、本リポジトリの管理外とする。

利用するデータ源と確認状況は [config/data_sources.yaml](config/data_sources.yaml) に登録する。

---

## 対象市場・前提

- 対象市場：日本株（JPX 上場の内国株式）
- 時系列単位：日次
- 実行方式：バッチ処理（定時）
- 実行環境：GitHub Actions。起動は Cloudflare Worker、実体は Cloudflare R2、台帳は Supabase
- ローカル PC の常時稼働は不要

---

## 全体構成

設計判断は [ADR-006](docs/adr/adr-006-pipeline-rebuild.md)、導入状況は [adr006_gate_status.yaml](docs/operations/adr006_gate_status.yaml) を参照。

```text
価格データ ─▶ 価格ストア（未調整価格 + 権利イベント）
                    │ 計算日時点で調整
月次選定 ─▶ 対象銘柄 ─▶ 計算エンジン ─▶ イベント付与 ─▶ 日次入力
                                                         ├─▶ snapshot
                                                         ├─▶ Web バンドル
                                                         └─▶ CSV / XLSX ─▶ ミラー配布
```

| 場所 | 内容 |
|---|---|
| `src/stockradar/core/` | 結果判定、カレンダー、設定、リンク検査 |
| `src/stockradar/prices/` | 価格の取込、検査、調整 |
| `src/stockradar/engine/` | 指標計算、snapshot、Web バンドル、履歴投影 |
| `src/stockradar/events/` | 外部イベントの取得 |
| `src/stockradar/selection/` | 月次選定と上場廃止の除外 |
| `src/stockradar/store/` | 台帳、実体、保持、削除、監査 |
| `src/stockradar/ops/` | 予定、起動、通知、配布、保守 |
| `src/stockradar/pipeline/` | ジョブの組み立てと CLI |
| `scripts/stockradar.py` | 実行の入口 |
| `config/` | 設定 |
| `supabase/` | DB の migration |
| `workers/` | 起動用 Worker、Web の BFF と画面 |

---

## ユニバース

月に 1 回、直近 60 本の売買代金の中央値で銘柄を分ける。

- `core`: 日次指標の対象。2,000 万円以上で編入し、1,600 万円以上なら継続する
- `illiquid`: 基準に満たない銘柄
- `ipo`: 履歴が 252 本に満たない銘柄

取得に失敗した銘柄は前回の所属を最長 2 か月保つ。増減が大きすぎる月は確定せず、承認を待つ。日次では上場廃止銘柄を除く。詳細は [選定契約](docs/contracts/adr006_selection.md)。

---

## 指標（概要）

- Relative Strength（RS）: 比較指数に対する相対的な強さ。RSI とは異なる
- 売買代金の偏差と移動平均比: 銘柄ごとの平常時と比べた増減
- 騰落率、移動平均との位置関係、パーフェクトオーダー

指標の定義は `config/metrics/` のカタログにある。計算は [計算契約](docs/contracts/adr006_engine.md) を参照。売買代金が急増した銘柄には、関連しうる開示やニュースの候補を付ける（[イベント契約](docs/contracts/adr006_events.md)）。

---

## 成果物

| 成果物 | 保持期間 |
|---|---|
| 日次入力、snapshot、月次選定 | 5 年 |
| Web バンドル | 300 営業日 |
| CSV（`0011_work`）と XLSX（`0012_paid`） | 当月 + 3 か月 |

確定した CSV と XLSX は R2、Dropbox、Google Drive へ配布する。一部の配布先が失敗しても縮退として続行し、保守ジョブが再送する。保持期間の正本は [config/storage_lifecycle.yaml](config/storage_lifecycle.yaml)。

---

## 実行・運用方針

- 「止まらない」より「壊れない」を優先する
- 事前検査に失敗したら本処理を起動しない
- 実行結果は `success`、`degraded`、`failed` と理由コードで記録する
- 欠損、除外、取得失敗は品質記録と `event_status` 列で示す
- 成果物は `pending` で書き、検査後に原子的に `committed` へ切り替える
- 通常の再実行は欠けた成果物だけを作る。確定済みの内容の置換は専用の入口に限る

予定は [schedule.md](docs/operations/schedule.md)、操作と障害対応は [adr006_runbook.md](docs/operations/adr006_runbook.md)、切替は [adr006_cutover.md](docs/operations/adr006_cutover.md) を参照。

---

## スコープ外（明示）

- 投資助言・推奨
- 個別銘柄の定性評価
- 一般公開の Web UI（現状は内部向け）

---

## ローカル実行手順

Python 3.13 と [uv](https://docs.astral.sh/uv/) を使う。

```bash
uv sync --locked --extra dev
cp .env.example .env   # 本番データを読む場合だけ値を入れる
```

手元から予定ジョブを動かすときは `--mode replay` を付ける。共有領域には書き込まない。

```bash
uv run python scripts/stockradar.py preflight
uv run python scripts/stockradar.py status
uv run python scripts/stockradar.py run daily --run-date 2027-01-04 --mode replay
```

### 検証

テストは資格情報なしで動く。

```bash
uv run ruff check src tests scripts
uv run mypy src/stockradar
uv run pytest --strict-markers -m "unit or job_integration or smoke"
uv run python scripts/ci/leak_scan.py
uv run python -m stockradar.ops.policy check
```

実 DB のテストは、手元の Postgres を `STOCKRADAR_TEST_PG_DSN` に指定して `uv run pytest tests/postgres -m postgres_integration` で実行する。

### Web

Node 24 を使う。

```bash
npm ci --prefix workers/web-ui-static
npm run dev --prefix workers/web-ui-static
npm test --prefix workers/web-ui-bff
npm test --prefix workers/web-ui-static
npm run test:e2e --prefix workers/web-ui-static
```
