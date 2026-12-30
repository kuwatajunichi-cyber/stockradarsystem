-- 指標セットの一覧と、確定済みの日数。
SELECT s.id, s.set_key, s.lifecycle_status, s.set_fingerprint,
       (SELECT count(*) FROM public.metric_set_members m WHERE m.metric_set_version_id = s.id) AS members,
       count(g.id) FILTER (WHERE g.store_profile = 'snapshot_only') AS snapshot_days,
       count(g.id) FILTER (WHERE g.store_profile = 'web_asof') AS bundle_days,
       max(g.trade_date) FILTER (WHERE g.store_profile = 'snapshot_only') AS last_snapshot
FROM public.metric_set_versions s
LEFT JOIN public.derived_generation_runs g ON g.metric_set_version_id = s.id AND g.status = 'committed'
GROUP BY s.id
ORDER BY s.lifecycle_status, s.created_at_utc DESC;
