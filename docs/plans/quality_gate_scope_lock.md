# Quality Gate Scope Lock

[ADR-006](../adr/adr-006-pipeline-rebuild.md) の範囲の変更は、2026-12-30 にリポジトリ所有者が一括で承認した。Gate 0 時点の凍結リストにあった旧ジョブと旧 CLI は削除済み。

以後、次の変更には明示の承認が要る。

- `config/metrics/` のカタログと指標の計算式（`src/stockradar/engine/`、`src/stockradar/indicators/`）
- `config/price_store.yaml` の調整方針
- `config/universe.yaml` の選定基準
- `config/data_sources.yaml` へのデータ源の追加と許諾状態の変更
- `config/storage_lifecycle.yaml` の保持期間の短縮
- 書込み許可表、DB 権限、Web の認可
- `.github/workflows/` の権限と `config/schedule.yaml` の `workflow_policy`

障害対応のための `config/price_overrides.yaml`、`freshness.override`、`delisted.acknowledged_removals`、機能フラグの操作は [運用手順](../operations/adr006_runbook.md) に従う。
