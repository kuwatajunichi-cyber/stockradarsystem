# 品質変更チェックリスト

## 契約

- [ ] 入力、出力、終了コード、冪等性を明示した
- [ ] `docs/contracts/adr006_*.md` を更新した
- [ ] `docs/plans/quality_gate_scope_lock.md` の対象なら承認を得た

## 実装

- [ ] 同義のロジックを再実装していない
- [ ] 実行形態（1 プロセスと分割、手動と定時）で結果が変わらない
- [ ] 共有状態の更新は期待する版を指定している
- [ ] 「0 件」「未取得」「失敗」「対象外」を区別している

## 台帳

- [ ] 保存物と表を `config/storage_lifecycle.yaml` に登録した
- [ ] secret と変数を `config/secrets_registry.yaml` に登録した
- [ ] 外部ホストを `config/data_sources.yaml` か `config/link_policy.json` に登録した
- [ ] 予定を変えたら `python -m stockradar.ops.schedule generate` を実行した
- [ ] 機能フラグに `remove_after` を付けた

## テストと CI

- [ ] 必要なマーカーのテストを追加・更新した
- [ ] DB の変更は実 Postgres、画面の変更はブラウザ E2E で確かめた
- [ ] 事前検査の失敗時に本処理が起動しない

## 運用

- [ ] 失敗、除外、縮退が理由コードで追跡でき、運用手順に対応を書いた
- [ ] 切戻し単位を定義した
