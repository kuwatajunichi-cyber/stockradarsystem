-- 復元できる旧バンドル。<day> を YYYY-MM-DD に置き換える。
-- restore の generation に id、expected に current_digest を渡す。
SELECT old.id, old.committed_at_utc, old.superseded_at, old.input_id, cur.store_digest AS current_digest
FROM public.derived_generation_runs old
JOIN public.active_metric_set a ON a.pointer_key = 'default' AND a.metric_set_version_id = old.metric_set_version_id
JOIN public.derived_generation_runs cur
  ON cur.metric_set_version_id = old.metric_set_version_id AND cur.trade_date = old.trade_date
 AND cur.store_profile = old.store_profile AND cur.status = 'committed'
WHERE old.trade_date = '<day>'::date AND old.store_profile = 'web_asof' AND old.status = 'superseded'
ORDER BY old.superseded_at DESC;
