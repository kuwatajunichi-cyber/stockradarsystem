# 実行予定表

<!-- 自動生成。編集しないこと。`config/schedule.yaml` を変更して `python -m stockradar.ops.schedule generate` を実行する。 -->

この文書は `config/schedule.yaml` から生成している。契約は [adr006_ops.md](../contracts/adr006_ops.md) を参照。

自動起動の対象は 2027-01-01 以降の枠。対象日は予定時刻の UTC 日付。

## ジョブ

| ジョブ | 内容 | workflow | UTC | JST | 頻度 | 先行ジョブ（待ち上限） | 自動復旧の期限 | タイムアウト | 排他グループ |
|---|---|---|---|---|---|---|---|---|---|
| `monthly` | 月次ユニバース選定 | `monthly.yml` | 02:00 | 11:00 | 毎月 1 日 | — | 2 営業日 | 150 分 | `stockradar-monthly` |
| `patch` | 日次ユニバース更新 | `daily_universe_patch.yml` | 03:00 | 12:00 | 毎日 | monthly（180 分） | 2 営業日 | 20 分 | `stockradar-patch` |
| `daily` | 日次指標 | `daily.yml` | 06:45 | 15:45 | 毎日 | patch（60 分） | 2 営業日 | 120 分 | `stockradar-daily` |
| `maintenance` | 日次保守 | `maintenance.yml` | 17:30 | 翌日 02:30 | 毎日 | — | 24 時間 | 90 分 | `stockradar-maintenance` |

## 起動と再実行

- Worker は 5 分ごとに動く。各枠の確認期間内は毎回、それ以外は 15 分ごとに GitHub 上の実行を調べる。
- 予定時刻から 24 時間未満は `normal`、以後は `recover` で起動する。
- 失敗した枠は最後の終了から 30 分後に 1 回再起動する。
- 権利落ち日の `daily` は 180 分後と翌朝 08:00（JST）に再起動する。
- ジョブ開始前に取り消された枠は 3 回まで再起動する。
- 予備起動 `fallback_dispatch.yml` は cron `20 1,13 * * *`（UTC）で動き、予定時刻から 30 分以上過ぎた未完了の枠を古い順に 1 件起動する。
- 手動の `recover` は当月と過去 3 か月が対象。
- `maintenance` の予定枠から動く削除処理は `apply`。

確認期間: `monthly` 420 分、`patch` 240 分、`daily` 360 分、`maintenance` 240 分

## 監視（Healthchecks）

| check | 周期 | 猶予 | 送信先の指定 |
|---|---|---|---|
| `stockradar-scheduler` | 15 分 | 30 分 | `HEALTHCHECKS_PING_KEY` |
| `stockradar-monthly` | `0 2 1 * *` UTC | 240 分 | `HEALTHCHECKS_PING_KEY` |
| `stockradar-patch-daily` | `0 3 * * *` UTC | 60 分 | `HEALTHCHECKS_PATCH_PING_URL` |
| `stockradar-daily-indicators` | `45 6 * * *` UTC | 180 分 | `HEALTHCHECKS_DAILY_PING_URL` |
| `stockradar-maintenance` | `30 17 * * *` UTC | 150 分 | `HEALTHCHECKS_PING_KEY` |
| `stockradar-recovery` | 365 日 | 240 分 | `HEALTHCHECKS_PING_KEY` |
| `stockradar-fallback` | `20 1,13 * * *` UTC | 1440 分 | `HEALTHCHECKS_PING_KEY` |
| `stockradar-monthly-degraded` | 365 日 | 60 分 | `HEALTHCHECKS_PING_KEY` |
| `stockradar-patch-degraded` | 365 日 | 60 分 | `HEALTHCHECKS_PING_KEY` |
| `stockradar-daily-degraded` | 365 日 | 60 分 | `HEALTHCHECKS_PING_KEY` |
| `stockradar-maintenance-degraded` | 365 日 | 60 分 | `HEALTHCHECKS_PING_KEY` |

## 保守の確認

- 毎日: 滞留 run の回収（開始から 60 分以上かつ GitHub 上で終了済み）、未実行枠の記録、カレンダー残日数（180 日未満で警告）、期限切れの機能フラグ、監視設定の差分。
- 毎週月曜: 新規登録の無効化確認。
- 毎月 5 日: 90 日を超えて更新のない Issue、手動 workflow の読取確認（`regenerate.yml`、`derived_backfill.yml`）。

## 変更手順

1. `config/schedule.yaml` を編集する。
2. `python -m stockradar.ops.schedule generate` を実行する。
3. Worker を再配備する。
4. `python -m stockradar.ops.healthchecks sync` で差分を確認し、`--apply` で反映する。
