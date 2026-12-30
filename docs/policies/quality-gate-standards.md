# Quality Gate Standards

品質ガバナンスの原則（`.cursor/rules/quality-governance.mdc`）を現行の構成に当てはめた基準。

## 1. 契約

ジョブと CLI は、入力、出力、終了コード、冪等性、失敗の可視化を定める。契約は `docs/contracts/adr006_*.md` に置く。共通の入口と終了コードは [adr006_pipeline.md](../contracts/adr006_pipeline.md) に従う。

## 2. テスト

| マーカー | 対象 |
|---|---|
| `unit` | 純粋なロジック、境界、契約 |
| `job_integration` | ジョブの契約、実行形態の等価性、再実行 |
| `smoke` | 入口と終了コード |
| `postgres_integration` | 実 Postgres 上の migration、RPC、権限 |

すべてのテストにマーカーを付ける。テストは資格情報を使わず、外部と通信しない。

## 3. CI と workflow

- CI（`.github/workflows/test.yml`）が lint、型検査、workflow 検査、混入検査、方針検査、容量予測、テスト、ブラウザ E2E を行う。
- 本番の実行は `stockradar.pipeline.preflight` を通らなければ本処理を始めない。
- workflow は引数を渡すだけにし、判断を持たせない。`${{ ... }}` は環境変数に束ねてから使う。
- Actions はコミット SHA、依存は `uv.lock` と `package-lock.json` で固定する。

## 4. 成果物

- 出力の順序を固定し、同じ入力からは同じ内容を作る。
- 新しい保存物は `config/storage_lifecycle.yaml` に、新しい理由コードは `core/outcome.py` と運用手順に登録する。
- 除外、縮退、再試行は理由コードかメタ情報に残す。

## 5. 変更管理

契約を変えるときは、契約文書、受入テスト、実装、CI、切戻し単位の確認の順に進める。PR には変えた契約、影響範囲、失敗時の挙動、検証結果、切戻し単位を書く。

## 6. 見直し

四半期ごとに、契約と実装のずれ、しきい値、データ源台帳、期限付きの機能フラグを見直す。
