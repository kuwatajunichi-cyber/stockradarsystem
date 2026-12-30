# Supabase control plane schema (Phase 3 + Phase 4 + Phase 4.5; Track B pointer only)

> [ADR-006](../adr/adr-006-pipeline-rebuild.md) 以後、[adr006_storage.md](adr006_storage.md) と食い違う部分はそちらを優先する。

## Purpose

Control plane tables reference R2 blob keys. **No blob bodies in Supabase** (ADR-003).

DDL source of truth:

- Phase 3: `supabase/migrations/001_phase3_control_plane.sql`
- Phase 4: `supabase/migrations/002_phase4_control_plane.sql`

Phase 4.5 の metric registry / latest projection は `004` / `005` 以降で実装済み。Phase 5 Track B の `download_grants` DDL は `017_download_grants.sql`。正本は `docs/contracts/signed_url_capability.md` である。本ファイルを Track B 契約の代わりにしない。Track D `derived-web-asof/` object_kind (`web_asof_bundle` / `web_asof_manifest`) is contracted in web_ui_v1.md; git DDL is `025_web_asof_object_kind.sql` (production schema_migrations name remains `020_web_asof_object_kind`). 本ファイルを Track D の代わりにしない。 Track C entitlements/preferences git DDL is `026_entitlements_preferences.sql` (production name remains `021_entitlements_preferences`). 本ファイルを Track C の代わりにしない。

## Tables

| Table | Phase | Role |
|-------|-------|------|
| runs | 3 | Workflow execution anchor (`upsert-run` + `update-run` terminal) |
| artifact_index | 3 | Run artifact -> R2 object_key |
| cache_index | 3 | Warm cache history (fixed + patched) |
| cache_pointers | 3 | Active fixed-cache pointer |
| monthly_snapshots | 4 | Monthly universe snapshot metadata + object_keys JSONB |
| publish_status | 4 | Daily publish committed rows (DB is source of truth) |
| download_grants | 5 Track B | Signed GetObject mint audit. DDL: `017_download_grants.sql` plus unique issued `request_id` in `019_download_grants_issued_request_id.sql`. SSOT: `docs/contracts/signed_url_capability.md` |
| entitlements | 5 Track C | First-live allowlist (`operator` / `internal_beta`). DDL: `026_entitlements_preferences.sql`. Not a user RLS policy. |
| user_preferences | 5 Track C | T-6 namespaced bag. DDL: `026_entitlements_preferences.sql`. Browser must not touch this table. |

## Phase 4.5 tables（DDL: 004/005 以降。本節は実装済みレジストリの説明）

| Logical table | Role | Free-stage retention |
|---------------|------|----------------------|
| metric_definitions | Stable metric identity / type / lifecycle | Definitions are retained |
| metric_versions | Immutable formula / parameters / missing policy | Versions are retained |
| metric_set_versions | Ordered version set / draft-shadow-active-retired | Sets are retained; REST insert draft-only (trigger); lifecycle via RPC |
| metric_set_members | FK-ordered junction (set ↔ metric version) | Members are retained; REST insert draft-set only (trigger) |
| active_metric_set | Single active pointer updated by CAS | One active pointer; service_role SELECT only (mutations via `activate_metric_set_cas`) |
| derived_object_index | Committed R2 snapshot / series metadata | Audit and active objects; snapshots immutable (one committed per object_key) and require SHA256 `layer1_input_fingerprint`; series regeneratable (pending per object_key, prior committed orphaned on commit); REST insert pending-only, commit via RPC |
| latest_derived_observations | Latest values per instrument and active set | Latest row only; service_role SELECT only (mode-aware writes via follow-up RPC at 4.5c) |

Phase 4.5 RPC (service_role only): `commit_derived_object`, `transition_metric_set`, `activate_metric_set_cas`. `activate_metric_set_cas` accepts `shadow` or `retired` sets only (ADR §5 draft→shadow→active).

DDL source of truth:

- Phase 4.5: `supabase/migrations/004_phase45_metric_registry.sql`
- Hardening: `supabase/migrations/005_phase45_metric_registry_hardening.sql`

Phase 4.5 Free stage では全履歴 `derived_observations` を作らない。長期系列の書き手は R2 `derived-snapshots/...` / `derived-series/...`。画面読み口は `derived-web-asof/...`（ADR-004 2026-09-22）。Supabase database 350 MB warning、400 MB cleanup を契約境界とする。

初期 RLS / privilege:

- write / commit / active CAS は `service_role` のみ。
- `anon` / `authenticated` への直接 table write policy は付与しない。
- R2 bucket を直接 public にしない。Track B の mint 契約（private bucket、committed のみ、公開 mint＝未認証禁止）は `docs/contracts/signed_url_capability.md` が正本。`derived-web-asof/` は Track D の画面読み口。利用者別 RLS は Track C。ブラウザから本 schema の表へ直接触れない（BFF + service_role）。

## runs (Phase 4 terminal)

- Start: `upsert-run --status running` (always, including market closed days)
- End: `update-run --status success|failed` via `finalize_run` job
- `degraded_reason=market_closed` when `is_open=False`
- Terminal `failed` must propagate to GHA workflow conclusion `failure` (P1: `finalize_run` exits 1 after successful `update-run`)

## monthly_snapshots

- UNIQUE (`monthly_tag`)
- Table `sha256` must equal `object_keys.core.sha256` (DB CHECK)
- Write path: `monthly_bus_cli commit-snapshot` only (pending -> R2 put x4 -> committed)

## publish_status

- UNIQUE (`run_id`, `logical_kind`) — max 2 rows per daily run
- Write path: `publish_bus_cli commit` only
- R2 manifest is derivative; reconcile via `publish_bus_cli reconcile-manifest`
- **Committed mismatch fail-fast (P1):** if an existing `committed` row disagrees on `sha256`, `size_bytes`, or `object_key`, `commit` returns **exit 2** without R2 put or Supabase mutation. Stage-independent (not gated by `publish_commit_is_fatal`).

## RPC: commit_jpx_url_cache

Fixed cache key `jpx-latest-url`, object key `cache/jpx-url/jpx_latest_url.txt`.

Write path: pending insert -> R2 put -> RPC with `p_history_id` (never NULL on commit path).

## mapping invariants (Phase 4)

```yaml
schema_version: 6
phase3_rollout_stage: "3c"   # must not regress to 3a
phase4_rollout_stage: "4a"|"4b"|"4c"
phase4_5_rollout_stage: "off"|"4.5a"|"4.5b"|"4.5c"
# ADR-005 block: docs Adopted; status=enabled after 2026-09-01 feature_start set (YAML mirror).
# Live Layer 1 cache protocol is immutable_pointer_cas.
adr005:
  status: enabled
  feature_start_release_month: "2026-09"
  live_cache_protocol: immutable_pointer_cas
```

## Related

- docs/adr/adr-003-r2-supabase-control-blob-split.md
- config/github_state_to_r2_supabase_mapping.yaml
- docs/contracts/daily_publish_manifest_schema.md
- docs/adr/adr-004-derived-indicators-warm-cache.md
- docs/adr/adr-005-monthly-new-core-backfill.md
- docs/contracts/signed_url_capability.md
