-- ADR-006 K8: 署名 URL 発行の利用者ごとの 1 日上限。
-- 上限判定と記録を同じトランザクションで行う。超過時は行を増やさない。

BEGIN;

CREATE INDEX IF NOT EXISTS download_grants_actor_created
  ON public.download_grants (actor_ref, created_at_utc DESC);

CREATE OR REPLACE FUNCTION public.record_download_grant(
  p_grant JSONB,
  p_daily_limit INTEGER DEFAULT 500
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
  v_actor TEXT := p_grant ->> 'actor_ref';
  v_count INTEGER;
  v_row public.download_grants%ROWTYPE;
BEGIN
  IF p_grant IS NULL OR jsonb_typeof(p_grant) <> 'object' OR coalesce(v_actor, '') = ''
     OR p_daily_limit IS NULL OR p_daily_limit < 1 OR p_daily_limit > 10000 THEN
    RAISE EXCEPTION 'record_download_grant: invalid arguments' USING ERRCODE = '22023';
  END IF;

  PERFORM pg_advisory_xact_lock(hashtextextended('download_grants:' || v_actor, 0));
  SELECT count(*) INTO v_count FROM (
    SELECT 1 FROM public.download_grants
    WHERE actor_ref = v_actor AND created_at_utc > now() - interval '24 hours'
    LIMIT p_daily_limit
  ) recent;
  IF v_count >= p_daily_limit THEN
    RETURN jsonb_build_object('status', 'quota_exceeded');
  END IF;

  INSERT INTO public.download_grants (
    id, created_at_utc, request_id, object_key, source_table, source_id, sha256,
    actor_ref, operation, ttl_seconds, expires_at_utc, mint_result, reason_code
  ) VALUES (
    coalesce((p_grant ->> 'id')::uuid, gen_random_uuid()), now(),
    p_grant ->> 'request_id', coalesce(p_grant ->> 'object_key', ''),
    p_grant ->> 'source_table', p_grant ->> 'source_id', p_grant ->> 'sha256',
    v_actor, p_grant ->> 'operation', (p_grant ->> 'ttl_seconds')::integer,
    (p_grant ->> 'expires_at_utc')::timestamptz, p_grant ->> 'mint_result', p_grant ->> 'reason_code'
  ) RETURNING * INTO v_row;

  RETURN jsonb_build_object('status', 'recorded', 'grant', to_jsonb(v_row));
END;
$$;

REVOKE ALL ON FUNCTION public.record_download_grant(JSONB, INTEGER) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_download_grant(JSONB, INTEGER) TO service_role;

COMMIT;
