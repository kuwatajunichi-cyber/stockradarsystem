-- 1 日分の入力と成果物。<day> を YYYY-MM-DD に置き換える。
-- correct の expected には daily_input の digest、restore の expected には web_asof の digest を使う。
WITH p AS (SELECT '<day>'::date AS day),
active AS (SELECT metric_set_version_id AS id FROM public.active_metric_set WHERE pointer_key = 'default')
SELECT o.kind AS item, o.id, o.sha256 AS digest, coalesce(o.meta->>'input_id', '') AS input_id,
       o.committed_at, o.meta AS detail
FROM public.storage_objects o, p
WHERE o.slot = p.day::text AND o.status = 'committed'
UNION ALL
SELECT g.store_profile, g.id, g.store_digest, coalesce(g.input_id::text, ''), g.committed_at_utc,
       jsonb_build_object('mode', g.mode, 'artifact_profile', g.artifact_profile)
FROM public.derived_generation_runs g, p, active
WHERE g.trade_date = p.day AND g.status = 'committed' AND g.metric_set_version_id = active.id
ORDER BY 1;
