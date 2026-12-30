-- web_rollback_grants.sql を取り消し、新しい BFF の権限に戻す。
REVOKE INSERT, UPDATE ON public.user_preferences FROM service_role;
