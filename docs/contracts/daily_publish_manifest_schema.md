# Daily publish manifest schema (Phase 0 draft)

> **旧契約。** [ADR-006](../adr/adr-006-pipeline-rebuild.md) により [adr006_pipeline.md](adr006_pipeline.md) に置き換えた。

## Purpose

Define the manifest contract when placing daily CSV/XLSX in R2 `published/`.

Phase 0: **schema only**. Generation and writes are Phase 2+.

## Avoid collision with monthly manifest v1

`src/stockradar/utils/manifest.py` (monthly):

- Top-level `schema_version: 1`
- `size_bytes` / `sha256` under **`output`**

Daily publish manifest uses a **separate namespace**:

```json
{
  "manifest_kind": "daily_publish",
  "daily_publish_schema_version": 1
}
```

**Contract:**

- Daily manifests **must** include `manifest_kind: daily_publish`
- Monthly v1 has no `manifest_kind` (unchanged `schema_version: 1`)
- Validators branch on `manifest_kind` (Phase 2 implementation)

## Required fields

| Field | Type | Description |
|-------|------|-------------|
| `manifest_kind` | string | Fixed `"daily_publish"` |
| `daily_publish_schema_version` | integer | Currently `1` |
| `run_id` | string | Workflow run id |
| `workflow` | string | e.g. `daily.yml` |
| `run_date` | string | `YYYY-MM-DD` trading anchor |
| `logical_kind` | string | e.g. `indicators_csv`, `indicators_xlsx` |
| `visibility` | string | `work` or `paid` |
| `object_key` | string | Full R2 key |
| `size_bytes` | integer | Blob size |
| `sha256` | string | Hex SHA256 |
| `content_type` | string | MIME type |
| `inputs` | array | Input blob references |
| `created_at_utc` | string | ISO 8601 UTC |

## Recommended fields (traceability in Phase 0)

| Field | Description |
|-------|-------------|
| `github_run_id` | GitHub compatibility during migration |
| `degraded_reason` | e.g. enriched CSV unused, partial upload failure |
| `publish_status` | `committed`, `pending`, `failed` |
| `supabase_publish_id` | FK to `publish_status` |

## Example

```json
{
  "manifest_kind": "daily_publish",
  "daily_publish_schema_version": 1,
  "run_id": "12345678901",
  "workflow": "daily.yml",
  "run_date": "2026-06-13",
  "logical_kind": "indicators_xlsx",
  "visibility": "paid",
  "object_key": "published/paid/2026-06/2026-06-13/2026-06-13_Daily.xlsx",
  "size_bytes": 1048576,
  "sha256": "abc123",
  "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "inputs": [],
  "created_at_utc": "2026-06-13T06:45:00+00:00",
  "publish_status": "committed"
}
```

## Relation to monthly manifest v1

| Item | Monthly v1 | Daily publish |
|------|------------|---------------|
| Version key | `schema_version` | `daily_publish_schema_version` |
| Kind | implicit | `manifest_kind: daily_publish` |
| hash/size | `output.*` | top-level (one blob per manifest) |
| Phase 0 code | `create_manifest` exists | **not implemented** |

## Observability (Phase 0 scope)

Phase 0 observability is **schema-level traceability** via these fields and Supabase `publish_status`. Runtime dashboards and metrics are Phase 2+.
