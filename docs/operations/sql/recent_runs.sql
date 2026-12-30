-- 直近 14 日の実行結果。失敗と縮退の詳細は outcome_detail に入る。
SELECT started_at_utc, workflow, run_date, mode, status, reason_codes, slot_id, github_run_id,
       round(extract(epoch FROM finished_at_utc - started_at_utc)) AS seconds, outcome_detail
FROM public.runs
WHERE started_at_utc >= now() - interval '14 days'
ORDER BY started_at_utc DESC
LIMIT 200;
