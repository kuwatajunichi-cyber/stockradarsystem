# daily.yml Cloudflare Cron dispatch contract (Phase 1)

> **旧契約。** [ADR-006](../adr/adr-006-pipeline-rebuild.md) により [adr006_ops.md](adr006_ops.md) に置き換えた。

Issue #93 Phase 1: daily.yml scheduled runs move from GitHub Actions schedule
to Cloudflare Cron Trigger -> Worker -> GitHub workflow_dispatch.

## Launch paths

| Path | Canonical (Phase 1+) | Notes |
|------|----------------------|-------|
| Scheduled (daily) | Cloudflare Cron 45 6 * * * (UTC) -> Worker -> workflow_dispatch | JST 15:45 every day |
| Manual replay / debug | GitHub UI / gh workflow run workflow_dispatch | unchanged |
| GitHub schedule | disabled on daily/patch/monthly (removed) | prevents double launch. Miss detection is `cron_dispatch_watchdog.yml` |

## daily.yml retained contract

- workflow_dispatch inputs (unchanged): run_date (default empty), skip_publish, force_index
- concurrency: group daily-indicators, cancel-in-progress false
- artifact/cache/publish jobs: unchanged in Phase 1

## schedule -> workflow_dispatch equivalence

Worker normal dispatch does NOT pass run_date (empty inputs).
validate_daily_dispatch_run_date.validate_input("") returns (False, None) -> is_replay=false,
equivalent to former schedule launch.

Ref: src/stockradar/jobs/validate_daily_dispatch_run_date.py

## Cron constant

DAILY_CRON = "45 6 * * *"

Verified in:
- workers/github-cron-dispatcher/wrangler.toml triggers.crons
- workers/github-cron-dispatcher/src/constants.js DAILY_CRON
- pytest and Worker npm test

Former GitHub schedule baseline: 37 6 * * 1-5 (weekdays only; superseded by daily Cloudflare cron).

## Other workflows

Phase 1 leaves `monthly.yml` / cleanup schedules on GitHub Actions `schedule`.

`daily_universe_patch.yml` moved to Cloudflare Cron — see
`docs/contracts/daily_universe_patch_cloudflare_cron_dispatch.md`.

## Rollback

1. Disable Cloudflare Worker Cron Trigger.
2. Restore daily.yml schedule: cron "37 6 * * 1-5".
3. Confirm no double runs in GitHub Actions history.

## Related

- Worker I/O: docs/operations/cloudflare_github_cron.md
- Replay: docs/contracts/daily_replay_and_monthly_universe.md
