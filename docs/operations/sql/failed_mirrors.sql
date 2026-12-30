-- 現行の正本のうち、配布に失敗しているミラー。
SELECT o.kind, o.slot, m.target, m.attempts, m.first_attempt_at, m.updated_at, m.detail
FROM public.mirror_deliveries m
JOIN public.storage_objects o ON o.id = m.object_id
WHERE NOT m.ok AND o.status = 'committed'
ORDER BY o.slot DESC, o.kind, m.target;
