# Run artifact manifest schema (Phase 2)

> **旧契約。** [ADR-006](../adr/adr-006-pipeline-rebuild.md) により [adr006_pipeline.md](adr006_pipeline.md) に置き換えた。

## Purpose

Manifest contract for GitHub Actions run-internal artifact bus objects in R2 `runs/daily/{run_id}/...`.

Separate from:

- monthly manifest v1 (`schema_version: 1`, `output.*`) in `src/stockradar/utils/manifest.py`
- daily publish manifest (`manifest_kind: daily_publish`) in `docs/contracts/daily_publish_manifest_schema.md`

## Required fields

| Field | Type | Description |
|-------|------|-------------|
| `manifest_kind` | string | Fixed `"run_artifact"` |
| `run_artifact_schema_version` | integer | Currently `1` |
| `source_name` | string | GitHub artifact name (e.g. `daily-core-csv-123`) |
| `logical_object_key` | string | R2 logical blob key without `R2_BASE_PREFIX` |
| `size_bytes` | integer | Blob size |
| `sha256` | string | Hex SHA256 of blob |
| `content_type` | string | MIME type |
| `optional` | boolean | Whether missing blob is allowed downstream |
| `created_at_utc` | string | ISO 8601 UTC |

## Recommended fields

| Field | Description |
|-------|-------------|
| `github_run_id` | GitHub workflow run id |
| `workflow` | e.g. `daily.yml` |
| `run_date` | Trading anchor `YYYY-MM-DD` |
| `entry_id` | Mapping entry id from `config/github_state_to_r2_supabase_mapping.yaml` |
| `degraded_reason` | Optional degradation note |

## Manifest storage

- Blob: `runs/daily/{run_id}/artifacts/...`
- Manifest: `runs/daily/{run_id}/manifests/{entry_slug}.json`
- Manifest stores **logical** keys only; `R2_BASE_PREFIX` is applied at adapter boundary.

## Validation

- SHA256 verification uses `compute_sha256` from `src/stockradar/utils/manifest.py`.
- R2/S3 ETag must not be treated as SHA256.
- `HEAD` is for existence/size only; integrity requires `GET` + manifest sha256.

## Replay safety

- `runs/daily/{run_id}/...` is unique per workflow run (no active pointer).
- Job re-run within the same run overwrites the same key; manifest sha256 is authoritative.

## Phase 2c (current)

- Daily run-internal handoff uses this manifest on R2 only; GitHub Actions artifact upload/download is not used on the consumer or producer path.
- `source_name` retains the legacy GitHub artifact name token for traceability (e.g. `daily-core-csv-{run_id}`).
