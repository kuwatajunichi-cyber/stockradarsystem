# Documentation Index

本リポジトリの設計・判断ドキュメントの正規インデックス。議論・レビュー・共同作業は、原則このページを起点とする。

---

## 現行の設計と運用（ADR-006）

- 設計判断: [ADR-006 パイプラインの再構築と月次補完の廃止](adr/adr-006-pipeline-rebuild.md)
- 導入状況: [adr006_gate_status.yaml](operations/adr006_gate_status.yaml)
- 切替手順: [adr006_cutover.md](operations/adr006_cutover.md)
- 運用手順: [adr006_runbook.md](operations/adr006_runbook.md)
- 実行予定表: [schedule.md](operations/schedule.md)
- 運用 SQL: [operations/sql/](operations/sql/)

### 契約

旧契約と食い違う部分はこちらを優先する。

| 領域 | 契約 |
|---|---|
| 実行経路、終了コード、再生成、移行、検証 | [adr006_pipeline.md](contracts/adr006_pipeline.md) |
| 価格ストア | [adr006_prices.md](contracts/adr006_prices.md) |
| 計算エンジン | [adr006_engine.md](contracts/adr006_engine.md) |
| 外部イベント取得 | [adr006_events.md](contracts/adr006_events.md) |
| 銘柄選定と上場廃止 | [adr006_selection.md](contracts/adr006_selection.md) |
| 保存と寿命 | [adr006_storage.md](contracts/adr006_storage.md) |
| 起動、通知、配布、保守 | [adr006_ops.md](contracts/adr006_ops.md) |
| Web とセキュリティ | [adr006_web.md](contracts/adr006_web.md) |

### 開発の原則

- [.cursor/rules/quality-governance.mdc](../.cursor/rules/quality-governance.mdc)
- [quality-gate-standards.md](policies/quality-gate-standards.md)
- [quality-change-checklist.md](policies/quality-change-checklist.md)
- [quality_gate_scope_lock.md](plans/quality_gate_scope_lock.md)

---

## 仕様

- [MVPdesignDoc_v1.2.md](MVPdesignDoc_v1.2.md) — 当初の設計。実装の現状は ADR-006 を参照
- [MVPuserstorymap_v1.1.md](MVPuserstorymap_v1.1.md)
- [OHLC_desripter_v1.3.md](OHLC_desripter_v1.3.md) — ローソク形状・ラベル・閾値
- [JPX_limitTable.md](JPX_limitTable.md) — 制限値幅表（`config/jpx_limit_table.yaml` と対応）
- [research_prompt_frame_v1.0.md](research_prompt_frame_v1.0.md)
- [render_sheet_setup.md](render_sheet_setup.md) — XLSX テンプレート

### ユーザー向け仕様説明

設計正本ではない。一覧は [user-facing-spec/README.md](user-facing-spec/README.md)。

- [universe_and_indicators_v1.2.md](user-facing-spec/universe_and_indicators_v1.2.md)
- [indicators_template_v1.2_design.md](user-facing-spec/indicators_template_v1.2_design.md)
- [price_behavior_judgement_guide.md](user-facing-spec/price_behavior_judgement_guide.md)

---

## Phase 5（Issue #93）

- ロードマップ: [issue_93_roadmap.md](operations/issue_93_roadmap.md)（[#93](https://github.com/kuwatajunichi-cyber/stockradarsystem/issues/93)）
- Phase 5 gate SSOT（in_progress。5.5a 単独では overall を閉じない）: [phase5_gate_status.yaml](operations/phase5_gate_status.yaml)
- Phase 5 observability 調査: [phase5_observability_options.md](operations/phase5_observability_options.md)
- Phase 5 observability runbook（カレンダー契約 `closed_day_expected_ping`）: [phase5_observability_cutover.md](operations/phase5_observability_cutover.md)
- Track B signed URL capability（live_gate_5b closed。公開 mint なし）: [signed_url_capability.md](contracts/signed_url_capability.md)
- Track A 5.5b ops `runs` views（live_gate_55b closed）: [ops_runs_views.md](contracts/ops_runs_views.md)
- Track D Web UI ファーストバージョン（live_gate_5d は open）: [web_ui_v1.md](contracts/web_ui_v1.md) / [web_asof_bundle.schema.json](contracts/web_asof_bundle.schema.json)
- Web UI ラベルカタログ第一版・改訂2（契約としては未採用。web_ui_v1 の置換ではない）: [web_ui_label_catalog_v1.md](operations/web_ui_label_catalog_v1.md)
- metric_set_v1_1（rs_sma75 追加）: [metric_set_v1_1.md](contracts/metric_set_v1_1.md)
- 製品・Web UI 要件整理（全体は仕様正本ではない）: [phase5_product_spec_requirements.md](operations/phase5_product_spec_requirements.md)

---

## 過去の判断と記録

### ADR

- [adr/README.md](adr/README.md)
- [ADR-001 監査用トレーサビリティ](adr/adr-001-audit-retention-and-removal.md)
- [ADR-002 日次 MACD ヒストグラム](adr/adr-002-macd-histogram-indicators.md)
- [ADR-003 R2 blob plane / Supabase control plane](adr/adr-003-r2-supabase-control-blob-split.md)（役割分担は継続）
- [ADR-004 派生指標の時系列基盤](adr/adr-004-derived-indicators-warm-cache.md)（ADR-006 で一部変更）
- [ADR-005 月次新規 Core の非同期補完](adr/adr-005-monthly-new-core-backfill.md)（ADR-006 で廃止）

### 検討候補

[decision-candidates/README.md](decision-candidates/README.md)

### 旧契約

- [exit_codes.md](contracts/exit_codes.md)
- [datetime_normalization.md](contracts/datetime_normalization.md)
- [determinism_and_idempotency.md](contracts/determinism_and_idempotency.md)
- [workflow_preflight_contract.md](contracts/workflow_preflight_contract.md)
- [daily_replay_and_monthly_universe.md](contracts/daily_replay_and_monthly_universe.md)
- [cron_dispatch_watchdog.md](contracts/cron_dispatch_watchdog.md)
- [github_state_to_r2_supabase_mapping.md](contracts/github_state_to_r2_supabase_mapping.md)
- [supabase_control_plane_schema.md](contracts/supabase_control_plane_schema.md)
- [monthly_new_core_backfill.md](contracts/monthly_new_core_backfill.md)
- [monthly_new_core_backfill_cloudflare_cron_dispatch.md](contracts/monthly_new_core_backfill_cloudflare_cron_dispatch.md)
- [derived_orphan_sweep.md](contracts/derived_orphan_sweep.md)

### 旧フェーズと障害記録

- 切替手順: [phase2c](operations/phase2c_r2_only_cutover.md), [phase3](operations/phase3_warm_cache_supabase_cutover.md), [phase4](operations/phase4_cutover.md), [phase4.5](operations/phase4_5_cutover.md)
- ゲート記録: [phase4](operations/phase4_gate_status.yaml), [phase4.5](operations/phase4_5_gate_status.yaml), [adr005](operations/adr005_gate_status.yaml)
- [issue_93_post_phase4_audit.md](operations/issue_93_post_phase4_audit.md)
- [cloudflare_cron_miss_2026-08-26.md](operations/incidents/cloudflare_cron_miss_2026-08-26.md)
- [daily_derived_pooler_504_recovery.md](operations/daily_derived_pooler_504_recovery.md)
- [archive/](archive/)
