# daily_universe_patch.yml Cloudflare Cron dispatch contract

> **旧契約。** [ADR-006](../adr/adr-006-pipeline-rebuild.md) により [adr006_ops.md](adr006_ops.md) に置き換えた。

Issue #93: move `daily_universe_patch.yml` scheduled runs from GitHub Actions
`schedule` to Cloudflare Cron Trigger -> Worker -> GitHub `workflow_dispatch`.

Pattern mirrors Phase 1 `daily.yml` cutover
(`docs/contracts/daily_cloudflare_cron_dispatch.md`).

## Launch paths

| Path | Canonical | Notes |
|------|-----------|-------|
| Scheduled (patch) | Cloudflare Cron `0 3 * * *` (UTC) -> Worker -> `workflow_dispatch` | JST 12:00 every day |
| Manual / debug | GitHub UI / `gh workflow run` | unchanged |
| GitHub `schedule` | **disabled (removed)** | prevents double launch + GHA cron delay |

## daily_universe_patch.yml retained contract

- `workflow_dispatch` with **no inputs** (unchanged)
- `concurrency`: group `daily-universe-patch`, `cancel-in-progress: false`
- Jobs: `resolve_trading_day` -> `patch_universe` (when `is_open=True`)
- Phase 3c: `put-patched` + Supabase upsert-run (unchanged)

## schedule -> workflow_dispatch equivalence

Worker dispatch passes **no inputs** (empty body, ref only).

`resolve_trading_day` derives `run_date` from the runner clock at job start,
same as former GitHub `schedule` launch.

There is no replay input on this workflow; manual re-run uses GitHub UI re-run
or `workflow_dispatch` without date override.

## Cron constant

`UNIVERSE_PATCH_CRON = "0 3 * * *"`

Verified in:

- `workers/github-cron-dispatcher/wrangler.toml` `triggers.crons`
- `workers/github-cron-dispatcher/src/constants.js` `UNIVERSE_PATCH_CRON`
- pytest (`test_cloudflare_cron_dispatch_contract.py`) and Worker npm test

Former GitHub schedule baseline: `0 3 * * *` (same wall-clock intent; only the
launcher moves to Cloudflare).

## Relationship to Daily Indicators

| Workflow | Cron (UTC) | JST | Worker route |
|----------|------------|-----|--------------|
| `daily.yml` | `45 6 * * *` | 15:45 | existing Phase 1 |
| `daily_universe_patch.yml` | `0 3 * * *` | 12:00 | this contract |

Patch runs **before** daily indicators so patched universe is available when
`daily.yml` `resolve_core_csv` selects from Supabase/R2.

## Rollback

1. Remove `0 3 * * *` from Cloudflare Worker Cron Trigger (or revert Worker deploy).
2. Restore `daily_universe_patch.yml` schedule: `cron: "0 3 * * *"`.
3. Confirm no duplicate runs in GitHub Actions history.

## Related

- Worker I/O: `docs/operations/cloudflare_github_cron.md`
- Daily cron: `docs/contracts/daily_cloudflare_cron_dispatch.md`
- Phase 1 incident checklist: `docs/operations/incidents/phase1_cron_dispatch_cutover_2026-06.md`
