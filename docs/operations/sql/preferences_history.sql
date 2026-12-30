-- 利用者設定の変更履歴。<user_id> を置き換える。
SELECT h.id, h.created_at_utc, h.writer, h.outcome, h.revision, u.revision AS current_revision,
       h.dropped, h.prev_bag, h.result_bag
FROM public.user_preferences_history h
JOIN public.user_preferences u ON u.user_id = h.user_id
WHERE h.user_id = '<user_id>'::uuid
ORDER BY h.id DESC
LIMIT 50;
