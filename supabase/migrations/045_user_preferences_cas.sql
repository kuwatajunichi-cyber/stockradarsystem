-- ADR-006 K8: 利用者設定の版番号付き確定と変更履歴。
-- 書込み口は commit_user_preferences だけ。service_role の直接書込みは外す。
-- P0 継承: RLS 有効、PUBLIC/anon/authenticated から剥奪、利用者ポリシーなし。

BEGIN;

ALTER TABLE public.user_preferences
  ADD COLUMN IF NOT EXISTS revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
  ADD COLUMN IF NOT EXISTS ops_protocol_since TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS public.user_preferences_history (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES auth.users (id),
  created_at_utc TIMESTAMPTZ NOT NULL DEFAULT now(),
  op_batch_id UUID NOT NULL,
  writer TEXT NOT NULL CHECK (writer IN ('ops', 'legacy')),
  outcome TEXT NOT NULL CHECK (outcome IN ('applied', 'legacy_rejected')),
  revision BIGINT NOT NULL CHECK (revision >= 0),
  -- applied: 変更前の内容。legacy_rejected: その時点の内容。
  prev_bag JSONB NOT NULL CHECK (jsonb_typeof(prev_bag) = 'object'),
  -- applied: 確定後の内容（再送時に返す）。legacy_rejected: 反映しなかった内容。
  result_bag JSONB NOT NULL CHECK (jsonb_typeof(result_bag) = 'object'),
  dropped JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(dropped) = 'array'),
  acknowledged_at_utc TIMESTAMPTZ,
  CONSTRAINT user_preferences_history_batch_unique UNIQUE (user_id, op_batch_id),
  CONSTRAINT user_preferences_history_size CHECK (
    octet_length(prev_bag::text) <= 65536 AND octet_length(result_bag::text) <= 65536
  )
);

CREATE INDEX IF NOT EXISTS user_preferences_history_user_idx
  ON public.user_preferences_history (user_id, id DESC);

ALTER TABLE public.user_preferences_history ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.user_preferences_history FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON TABLE public.user_preferences_history TO service_role;
REVOKE ALL ON SEQUENCE public.user_preferences_history_id_seq FROM PUBLIC, anon, authenticated, service_role;

REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.user_preferences FROM service_role;
GRANT SELECT ON TABLE public.user_preferences TO service_role;

-- 不変条件の検査。問題がなければ NULL、あれば理由を返す。
CREATE OR REPLACE FUNCTION public.user_preferences_violation(p_bag JSONB)
RETURNS TEXT
LANGUAGE plpgsql
IMMUTABLE
SET search_path = ''
AS $$
DECLARE
  v_lists JSONB;
  v_list JSONB;
  v_code JSONB;
  v_ids TEXT[] := '{}';
  v_codes TEXT[];
  v_total INT := 0;
  v_name TEXT;
BEGIN
  IF p_bag IS NULL OR jsonb_typeof(p_bag) <> 'object' THEN
    RETURN 'bag_not_object';
  END IF;
  IF jsonb_typeof(p_bag -> 'favorites') IS DISTINCT FROM 'object' THEN
    RETURN 'favorites_missing';
  END IF;
  v_lists := p_bag -> 'favorites' -> 'lists';
  IF jsonb_typeof(v_lists) IS DISTINCT FROM 'array' OR jsonb_array_length(v_lists) = 0 THEN
    RETURN 'favorites_lists_empty';
  END IF;
  IF jsonb_array_length(v_lists) > 12 THEN
    RETURN 'too_many_lists';
  END IF;
  IF p_bag ? 'display' AND jsonb_typeof(p_bag -> 'display') <> 'object' THEN
    RETURN 'display_not_object';
  END IF;
  FOR v_list IN SELECT value FROM jsonb_array_elements(v_lists) LOOP
    IF jsonb_typeof(v_list) <> 'object' THEN
      RETURN 'list_not_object';
    END IF;
    IF jsonb_typeof(v_list -> 'id') IS DISTINCT FROM 'string'
       OR (v_list ->> 'id') !~ '^[A-Za-z0-9_-]{1,64}$' THEN
      RETURN 'list_id_invalid';
    END IF;
    IF (v_list ->> 'id') = ANY (v_ids) THEN
      RETURN 'list_id_duplicate';
    END IF;
    v_ids := v_ids || (v_list ->> 'id');
    v_name := v_list ->> 'name';
    IF jsonb_typeof(v_list -> 'name') IS DISTINCT FROM 'string'
       OR char_length(btrim(v_name)) = 0 OR char_length(v_name) > 20 THEN
      RETURN 'list_name_invalid';
    END IF;
    IF jsonb_typeof(v_list -> 'codes') IS DISTINCT FROM 'array' THEN
      RETURN 'list_codes_invalid';
    END IF;
    IF jsonb_array_length(v_list -> 'codes') > 500 THEN
      RETURN 'too_many_codes';
    END IF;
    v_codes := '{}';
    FOR v_code IN SELECT value FROM jsonb_array_elements(v_list -> 'codes') LOOP
      IF jsonb_typeof(v_code) <> 'string' OR (v_code #>> '{}') !~ '^[0-9A-Za-z]{4,16}$' THEN
        RETURN 'code_invalid';
      END IF;
      v_codes := v_codes || (v_code #>> '{}');
    END LOOP;
    IF cardinality(v_codes) <> (SELECT count(DISTINCT c) FROM unnest(v_codes) c) THEN
      RETURN 'code_duplicate';
    END IF;
    v_total := v_total + cardinality(v_codes);
  END LOOP;
  IF v_total > 1500 THEN
    RETURN 'too_many_memberships';
  END IF;
  RETURN NULL;
END;
$$;

-- 現在の内容、未確認の旧方式拒否、（指定時）同じ op_batch_id の前回結果を返す。
CREATE OR REPLACE FUNCTION public.get_user_preferences(
  p_user_id UUID,
  p_op_batch_id UUID DEFAULT NULL
) RETURNS JSONB
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
  v_row public.user_preferences%ROWTYPE;
  v_hist public.user_preferences_history%ROWTYPE;
  v_notice public.user_preferences_history%ROWTYPE;
  v_out JSONB;
BEGIN
  SELECT * INTO v_row FROM public.user_preferences WHERE user_id = p_user_id;
  v_out := jsonb_build_object(
    'exists', FOUND,
    'schema_version', coalesce(v_row.schema_version, 1),
    'revision', coalesce(v_row.revision, 0),
    'bag', coalesce(v_row.bag, '{}'::jsonb),
    'ops_protocol', v_row.ops_protocol_since IS NOT NULL,
    'legacy_notice', NULL,
    'replay', NULL
  );
  SELECT * INTO v_notice FROM public.user_preferences_history
  WHERE user_id = p_user_id AND outcome = 'legacy_rejected' AND acknowledged_at_utc IS NULL
  ORDER BY id DESC LIMIT 1;
  IF FOUND THEN
    v_out := v_out || jsonb_build_object('legacy_notice', jsonb_build_object(
      'id', v_notice.id, 'created_at_utc', v_notice.created_at_utc, 'bag', v_notice.result_bag));
  END IF;
  IF p_op_batch_id IS NOT NULL THEN
    SELECT * INTO v_hist FROM public.user_preferences_history
    WHERE user_id = p_user_id AND op_batch_id = p_op_batch_id;
    IF FOUND THEN
      v_out := v_out || jsonb_build_object('replay', jsonb_build_object(
        'status', CASE v_hist.outcome WHEN 'applied' THEN 'applied' ELSE 'client_upgrade_required' END,
        'replayed', true,
        'schema_version', coalesce(v_row.schema_version, 1),
        'revision', v_hist.revision,
        'bag', CASE v_hist.outcome WHEN 'applied' THEN v_hist.result_bag ELSE v_hist.prev_bag END,
        'dropped', v_hist.dropped));
    END IF;
  END IF;
  RETURN v_out;
END;
$$;

-- 版番号を照合して確定する。結果は status で返す。
-- applied | conflict | client_upgrade_required | too_large | invalid
CREATE OR REPLACE FUNCTION public.commit_user_preferences(
  p_user_id UUID,
  p_expected_revision BIGINT,
  p_op_batch_id UUID,
  p_new_bag JSONB,
  p_writer TEXT DEFAULT 'ops',
  p_dropped JSONB DEFAULT '[]'::jsonb
) RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
  v_row public.user_preferences%ROWTYPE;
  v_hist public.user_preferences_history%ROWTYPE;
  v_violation TEXT;
  v_bag JSONB;
  v_codes JSONB;
  v_dropped JSONB := coalesce(p_dropped, '[]'::jsonb);
BEGIN
  IF p_user_id IS NULL OR p_op_batch_id IS NULL OR p_expected_revision IS NULL
     OR p_writer IS NULL OR p_writer NOT IN ('ops', 'legacy')
     OR jsonb_typeof(v_dropped) <> 'array' THEN
    RAISE EXCEPTION 'commit_user_preferences: invalid arguments' USING ERRCODE = '22023';
  END IF;

  -- 行がまだない場合も含め、利用者ごとに直列化する。
  PERFORM pg_advisory_xact_lock(hashtextextended('user_preferences:' || p_user_id::text, 0));
  SELECT * INTO v_row FROM public.user_preferences WHERE user_id = p_user_id FOR UPDATE;
  IF NOT FOUND THEN
    v_row.user_id := p_user_id;
    v_row.schema_version := 1;
    v_row.bag := '{}'::jsonb;
    v_row.revision := 0;
    v_row.ops_protocol_since := NULL;
  END IF;

  SELECT * INTO v_hist FROM public.user_preferences_history
  WHERE user_id = p_user_id AND op_batch_id = p_op_batch_id;
  IF FOUND THEN
    RETURN jsonb_build_object(
      'status', CASE v_hist.outcome WHEN 'applied' THEN 'applied' ELSE 'client_upgrade_required' END,
      'replayed', true,
      'schema_version', v_row.schema_version,
      'revision', v_hist.revision,
      'bag', CASE v_hist.outcome WHEN 'applied' THEN v_hist.result_bag ELSE v_hist.prev_bag END,
      'dropped', v_hist.dropped);
  END IF;

  IF p_new_bag IS NOT NULL AND octet_length(p_new_bag::text) > 65536 THEN
    RETURN jsonb_build_object('status', 'too_large');
  END IF;
  v_violation := public.user_preferences_violation(p_new_bag);
  IF v_violation IS NOT NULL THEN
    RETURN jsonb_build_object('status', 'invalid', 'reason', v_violation);
  END IF;

  SELECT coalesce(jsonb_agg(c ORDER BY c COLLATE "C"), '[]'::jsonb) INTO v_codes
  FROM (
    SELECT DISTINCT code #>> '{}' AS c
    FROM jsonb_array_elements(p_new_bag -> 'favorites' -> 'lists') l,
         jsonb_array_elements(l -> 'codes') code
  ) u;
  v_bag := jsonb_set(p_new_bag, '{favorites,codes}', v_codes);
  IF octet_length(v_bag::text) > 65536 THEN
    RETURN jsonb_build_object('status', 'too_large');
  END IF;

  IF p_writer = 'legacy' AND v_row.ops_protocol_since IS NOT NULL THEN
    -- 同じ内容の連投で履歴を埋めない。
    SELECT * INTO v_hist FROM public.user_preferences_history
    WHERE user_id = p_user_id AND outcome = 'legacy_rejected'
    ORDER BY id DESC LIMIT 1;
    IF NOT FOUND OR v_hist.result_bag <> v_bag THEN
      INSERT INTO public.user_preferences_history
        (user_id, op_batch_id, writer, outcome, revision, prev_bag, result_bag)
      VALUES (p_user_id, p_op_batch_id, 'legacy', 'legacy_rejected', v_row.revision, v_row.bag, v_bag);
      DELETE FROM public.user_preferences_history
      WHERE user_id = p_user_id AND id IN (
        SELECT id FROM public.user_preferences_history
        WHERE user_id = p_user_id ORDER BY id DESC OFFSET 200);
    END IF;
    RETURN jsonb_build_object('status', 'client_upgrade_required', 'revision', v_row.revision);
  END IF;

  IF v_row.revision <> p_expected_revision THEN
    RETURN jsonb_build_object(
      'status', 'conflict', 'schema_version', v_row.schema_version,
      'revision', v_row.revision, 'bag', v_row.bag,
      'ops_protocol', v_row.ops_protocol_since IS NOT NULL);
  END IF;

  INSERT INTO public.user_preferences AS up (user_id, schema_version, bag, updated_at_utc, revision, ops_protocol_since)
  VALUES (p_user_id, v_row.schema_version, v_bag, now(), v_row.revision + 1,
          CASE WHEN p_writer = 'ops' THEN now() END)
  ON CONFLICT (user_id) DO UPDATE SET
    bag = EXCLUDED.bag,
    updated_at_utc = EXCLUDED.updated_at_utc,
    revision = EXCLUDED.revision,
    ops_protocol_since = coalesce(up.ops_protocol_since, EXCLUDED.ops_protocol_since);

  INSERT INTO public.user_preferences_history
    (user_id, op_batch_id, writer, outcome, revision, prev_bag, result_bag, dropped)
  VALUES (p_user_id, p_op_batch_id, p_writer, 'applied', v_row.revision + 1, v_row.bag, v_bag, v_dropped);

  DELETE FROM public.user_preferences_history
  WHERE user_id = p_user_id AND id IN (
    SELECT id FROM public.user_preferences_history
    WHERE user_id = p_user_id ORDER BY id DESC OFFSET 200);

  RETURN jsonb_build_object(
    'status', 'applied', 'replayed', false, 'schema_version', v_row.schema_version,
    'revision', v_row.revision + 1, 'bag', v_bag, 'dropped', v_dropped);
END;
$$;

CREATE OR REPLACE FUNCTION public.ack_user_preferences_notice(p_user_id UUID, p_notice_id BIGINT)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
  v_n INT;
BEGIN
  UPDATE public.user_preferences_history
  SET acknowledged_at_utc = now()
  WHERE user_id = p_user_id AND outcome = 'legacy_rejected'
    AND id <= p_notice_id AND acknowledged_at_utc IS NULL;
  GET DIAGNOSTICS v_n = ROW_COUNT;
  RETURN jsonb_build_object('acknowledged', v_n);
END;
$$;

REVOKE ALL ON FUNCTION public.user_preferences_violation(JSONB) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.get_user_preferences(UUID, UUID) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.commit_user_preferences(UUID, BIGINT, UUID, JSONB, TEXT, JSONB) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.ack_user_preferences_notice(UUID, BIGINT) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.user_preferences_violation(JSONB) TO service_role;
GRANT EXECUTE ON FUNCTION public.get_user_preferences(UUID, UUID) TO service_role;
GRANT EXECUTE ON FUNCTION public.commit_user_preferences(UUID, BIGINT, UUID, JSONB, TEXT, JSONB) TO service_role;
GRANT EXECUTE ON FUNCTION public.ack_user_preferences_notice(UUID, BIGINT) TO service_role;

COMMIT;
