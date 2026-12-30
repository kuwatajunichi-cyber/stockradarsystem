-- 直近 30 日の workflow 別の成功率。delivery_rate は縮退も配信できたものとして数える。
SELECT workflow, n_success, n_degraded, n_failed, n_cancelled, n_open, success_rate, delivery_rate
FROM public.ops_runs_success_rate_30d
ORDER BY workflow;
