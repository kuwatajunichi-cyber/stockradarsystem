-- 直近 30 日で完了していない予定枠と、縮退で終わった予定枠。
SELECT slot_id, status, attempt_no, mode, reason_codes, github_run_id, deadline_at, lease_expires_at, history
FROM public.scheduled_slots
WHERE scheduled_at >= now() - interval '30 days'
  AND status <> 'success'
ORDER BY scheduled_at DESC;
