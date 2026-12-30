-- 切替前の BFF へ戻すときだけ実行する。旧 BFF が使う直接書込みの権限を戻す。
GRANT INSERT, UPDATE ON public.user_preferences TO service_role;
