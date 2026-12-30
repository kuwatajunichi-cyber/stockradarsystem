-- 台帳上の使用量（種類・状態別）。台帳外を含む実測は storage_audits を見る。
SELECT kind AS item, status, count(*) AS objects, round(sum(size_bytes) / 1e6, 1) AS megabytes
FROM public.storage_objects
WHERE status <> 'purged'
GROUP BY kind, status
UNION ALL
SELECT 'derived:' || object_kind, status, count(*), round(coalesce(sum(size_bytes), 0) / 1e6, 1)
FROM public.derived_object_index
WHERE status <> 'purged'
GROUP BY object_kind, status
ORDER BY megabytes DESC;
