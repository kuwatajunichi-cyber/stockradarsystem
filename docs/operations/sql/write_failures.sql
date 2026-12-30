-- 直近 14 日に確定できなかった書込みと、1 時間以上 pending のままの書込み。
SELECT coalesce(orphaned_at, created_at) AS at, kind AS item, slot, status, failure_code, failure_detail, id
FROM public.storage_objects
WHERE created_at >= now() - interval '14 days'
  AND (failure_code IS NOT NULL OR (status = 'pending' AND created_at < now() - interval '1 hour'))
UNION ALL
SELECT coalesce(failed_at_utc, created_at_utc), coalesce(store_profile, artifact_profile), trade_date::text,
       status, failure_code, failure_detail, id
FROM public.derived_generation_runs
WHERE created_at_utc >= now() - interval '14 days'
  AND (failure_code IS NOT NULL OR (status = 'pending' AND created_at_utc < now() - interval '1 hour'))
ORDER BY at DESC
LIMIT 200;
