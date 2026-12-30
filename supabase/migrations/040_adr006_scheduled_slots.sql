-- ADR-006 K4: 予定枠（scheduled_slots）と確保・終了・未実行記録・一覧の RPC。
-- 契約: docs/contracts/adr006_ops.md
-- 状態: due -> claimed -> success | degraded | failed。failed と missed は新しい実行で再び claimed にできる。
-- 期限を過ぎた due / failed と、確保期限も切れた claimed は missed になる。
-- 枠の定義（時刻・期限）は config/schedule.yaml から Python が計算して渡す。
-- 単独で適用できるよう、他の migration の関数には依存しない。

BEGIN;

CREATE TABLE IF NOT EXISTS public.scheduled_slots (
  slot_id text PRIMARY KEY,
  job text NOT NULL CHECK (job ~ '^[a-z][a-z0-9_]*$'),
  workflow text NOT NULL CHECK (workflow <> ''),
  target_date date NOT NULL,
  scheduled_at timestamptz NOT NULL,
  deadline_at timestamptz NOT NULL,
  lease_seconds integer NOT NULL CHECK (lease_seconds > 0),
  status text NOT NULL DEFAULT 'due'
    CHECK (status IN ('due', 'claimed', 'success', 'degraded', 'failed', 'missed')),
  attempt_no integer NOT NULL DEFAULT 0 CHECK (attempt_no >= 0),
  github_run_id bigint,
  mode text CHECK (mode IN ('normal', 'recover')),
  claimed_at timestamptz,
  lease_expires_at timestamptz,
  finished_at timestamptz,
  reason_codes text[] NOT NULL DEFAULT '{}',
  missed_at timestamptz,
  missed_reported_at timestamptz,
  -- 過去の試行 [{attempt_no, github_run_id, status, reason_codes, claimed_at, finished_at}]
  history jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(history) = 'array'),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT scheduled_slots_id_check CHECK (
    slot_id ~ '^[a-z][a-z0-9_]*:[0-9]{4}-[0-9]{2}-[0-9]{2}$'
    AND split_part(slot_id, ':', 1) = job
    AND make_date(substr(split_part(slot_id, ':', 2), 1, 4)::int, substr(split_part(slot_id, ':', 2), 6, 2)::int,
                  substr(split_part(slot_id, ':', 2), 9, 2)::int) = target_date),
  CONSTRAINT scheduled_slots_deadline_check CHECK (deadline_at > scheduled_at),
  CONSTRAINT scheduled_slots_claim_check CHECK (
    status = 'due' OR status = 'missed'
    OR (github_run_id IS NOT NULL AND attempt_no >= 1 AND claimed_at IS NOT NULL)),
  CONSTRAINT scheduled_slots_lease_check CHECK (status <> 'claimed' OR lease_expires_at IS NOT NULL),
  CONSTRAINT scheduled_slots_reason_check CHECK (
    status NOT IN ('success', 'degraded', 'failed')
    OR (finished_at IS NOT NULL AND cardinality(reason_codes) >= 1)),
  CONSTRAINT scheduled_slots_job_date_key UNIQUE (job, target_date)
);

CREATE INDEX IF NOT EXISTS scheduled_slots_open_idx ON public.scheduled_slots (deadline_at)
  WHERE status IN ('due', 'claimed', 'failed');
CREATE INDEX IF NOT EXISTS scheduled_slots_sched_idx ON public.scheduled_slots (scheduled_at, slot_id);
CREATE INDEX IF NOT EXISTS scheduled_slots_unreported_idx ON public.scheduled_slots (missed_at)
  WHERE missed_at IS NOT NULL AND missed_reported_at IS NULL;

ALTER TABLE public.scheduled_slots ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.scheduled_slots FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON TABLE public.scheduled_slots TO service_role;

-- ---------------------------------------------------------------- 内部関数
CREATE OR REPLACE FUNCTION public.ops__fail(p_msg text) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  RAISE EXCEPTION USING ERRCODE = 'SR400', MESSAGE = 'storage_error: ' || p_msg;
END $$;

CREATE OR REPLACE FUNCTION public.ops__conflict(p_msg text) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  RAISE EXCEPTION USING ERRCODE = 'SR409', MESSAGE = 'storage_conflict: ' || p_msg;
END $$;

CREATE OR REPLACE FUNCTION public.ops__slot_json(s public.scheduled_slots) RETURNS jsonb
LANGUAGE sql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT jsonb_build_object(
    'slot_id', s.slot_id, 'job', s.job, 'workflow', s.workflow, 'target_date', s.target_date,
    'scheduled_at', s.scheduled_at, 'deadline_at', s.deadline_at, 'status', s.status,
    'attempt_no', s.attempt_no, 'github_run_id', s.github_run_id, 'mode', s.mode,
    'claimed_at', s.claimed_at, 'lease_expires_at', s.lease_expires_at, 'finished_at', s.finished_at,
    'reason_codes', to_jsonb(s.reason_codes), 'missed_at', s.missed_at, 'history', s.history);
$$;

CREATE OR REPLACE FUNCTION public.ops__history_entry(s public.scheduled_slots, p_now timestamptz) RETURNS jsonb
LANGUAGE sql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT CASE WHEN s.attempt_no = 0 THEN s.history ELSE s.history || jsonb_build_array(jsonb_build_object(
    'attempt_no', s.attempt_no, 'github_run_id', s.github_run_id,
    'status', CASE WHEN s.status = 'claimed' THEN 'failed' ELSE s.status END,
    'reason_codes', CASE WHEN s.status = 'claimed' THEN '["stale_run"]'::jsonb ELSE to_jsonb(s.reason_codes) END,
    'claimed_at', s.claimed_at, 'finished_at', coalesce(s.finished_at, p_now))) END;
$$;

-- 書込みを直列化する。呼出しは 1 日に数十回なので単一ロックで足り、デッドロックを避けられる。
CREATE OR REPLACE FUNCTION public.ops__lock() RETURNS void
LANGUAGE sql SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT pg_advisory_xact_lock(hashtextextended('adr006:ops:scheduled_slots', 0));
$$;

CREATE OR REPLACE FUNCTION public.ops__register(p_slots jsonb, p_now timestamptz) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  IF p_slots IS NULL OR jsonb_typeof(p_slots) <> 'array' THEN
    PERFORM ops__fail('slots must be an array');
  END IF;
  IF jsonb_array_length(p_slots) > 2000 THEN
    PERFORM ops__fail('too many slots');
  END IF;
  INSERT INTO scheduled_slots (slot_id, job, workflow, target_date, scheduled_at, deadline_at, lease_seconds,
                               created_at, updated_at)
  SELECT e->>'slot_id', e->>'job', e->>'workflow', (e->>'target_date')::date, (e->>'scheduled_at')::timestamptz,
         (e->>'deadline_at')::timestamptz, (e->>'lease_seconds')::integer, p_now, p_now
  FROM jsonb_array_elements(p_slots) e
  ON CONFLICT (slot_id) DO NOTHING;
END $$;

CREATE OR REPLACE FUNCTION public.ops__expire(p_now timestamptz) RETURNS void
LANGUAGE sql SET search_path = pg_catalog, public, pg_temp AS $$
  UPDATE scheduled_slots SET
    reason_codes = CASE WHEN status = 'claimed' THEN ARRAY['slot_missed', 'stale_run']
                        ELSE array_prepend('slot_missed', array_remove(reason_codes, 'slot_missed')) END,
    finished_at = CASE WHEN status = 'claimed' THEN p_now ELSE finished_at END,
    status = 'missed', lease_expires_at = NULL,
    missed_at = coalesce(missed_at, p_now), updated_at = p_now
  WHERE deadline_at <= p_now
    AND (status IN ('due', 'failed') OR (status = 'claimed' AND lease_expires_at <= p_now));
$$;

CREATE OR REPLACE FUNCTION public.ops__claim_result(s public.scheduled_slots, p_claimed boolean, p_reason text,
                                                    p_wait bigint DEFAULT NULL) RETURNS jsonb
LANGUAGE sql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT jsonb_build_object('claimed', p_claimed, 'reason', p_reason, 'wait_for_run', p_wait,
                            'slot', ops__slot_json(s));
$$;

-- ---------------------------------------------------------------- RPC
CREATE OR REPLACE FUNCTION public.ops_claim_slot(
  p_slot jsonb, p_workflow text, p_github_run_id bigint, p_attempt integer, p_ref text,
  p_mode text DEFAULT 'normal', p_expected jsonb DEFAULT '[]'::jsonb, p_now timestamptz DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
  v_now timestamptz := coalesce(p_now, now());
  v public.scheduled_slots;
BEGIN
  IF p_slot IS NULL OR jsonb_typeof(p_slot) <> 'object' OR p_github_run_id IS NULL OR p_github_run_id <= 0
     OR p_attempt IS NULL OR p_attempt < 1 OR p_mode IS NULL OR p_mode NOT IN ('normal', 'recover') THEN
    PERFORM ops__fail('invalid claim parameters');
  END IF;
  IF p_workflow IS DISTINCT FROM p_slot->>'workflow' THEN
    PERFORM ops__fail('workflow does not match slot');
  END IF;
  IF p_ref IS NULL OR p_ref NOT IN ('refs/heads/main', 'main') THEN
    RETURN jsonb_build_object('claimed', false, 'reason', 'ref_not_allowed', 'wait_for_run', NULL, 'slot', NULL);
  END IF;
  IF p_attempt > 1 THEN
    RETURN jsonb_build_object('claimed', false, 'reason', 'rerun_rejected', 'wait_for_run', NULL, 'slot', NULL);
  END IF;

  PERFORM ops__lock();
  PERFORM ops__register(coalesce(p_expected, '[]'::jsonb), v_now);
  PERFORM ops__register(jsonb_build_array(p_slot), v_now);
  PERFORM ops__expire(v_now);
  SELECT * INTO v FROM scheduled_slots WHERE slot_id = p_slot->>'slot_id' FOR UPDATE;

  IF v.status IN ('success', 'degraded') THEN
    RETURN ops__claim_result(v, false, 'already_complete');
  END IF;
  IF v.status = 'claimed' THEN
    IF v.github_run_id = p_github_run_id THEN
      RETURN ops__claim_result(v, true, 'claimed');
    END IF;
    IF v.lease_expires_at > v_now THEN
      RETURN ops__claim_result(v, false, 'held', v.github_run_id);
    END IF;
  END IF;
  IF v.github_run_id = p_github_run_id
     OR v.history @> jsonb_build_array(jsonb_build_object('github_run_id', p_github_run_id)) THEN
    RETURN ops__claim_result(v, false, 'rerun_rejected');
  END IF;

  UPDATE scheduled_slots s SET
    history = ops__history_entry(v, v_now),
    status = 'claimed', attempt_no = v.attempt_no + 1, github_run_id = p_github_run_id, mode = p_mode,
    claimed_at = v_now,
    lease_seconds = (p_slot->>'lease_seconds')::integer,
    lease_expires_at = v_now + make_interval(secs => (p_slot->>'lease_seconds')::integer),
    finished_at = NULL, reason_codes = '{}', updated_at = v_now
  WHERE s.slot_id = v.slot_id
  RETURNING * INTO v;
  RETURN ops__claim_result(v, true, 'claimed');
END $$;

CREATE OR REPLACE FUNCTION public.ops_finish_slot(
  p_slot_id text, p_github_run_id bigint, p_status text, p_reason_codes jsonb,
  p_now timestamptz DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
  v_now timestamptz := coalesce(p_now, now());
  v public.scheduled_slots;
  v_codes text[];
BEGIN
  IF p_status IS NULL OR p_status NOT IN ('success', 'degraded', 'failed') THEN
    PERFORM ops__fail('invalid slot status');
  END IF;
  IF p_reason_codes IS NULL OR jsonb_typeof(p_reason_codes) <> 'array' OR jsonb_array_length(p_reason_codes) = 0 THEN
    PERFORM ops__fail('reason codes required');
  END IF;
  SELECT array_agg(c ORDER BY n) INTO v_codes FROM jsonb_array_elements_text(p_reason_codes) WITH ORDINALITY t(c, n);
  IF EXISTS (SELECT 1 FROM unnest(v_codes) c WHERE c IS NULL OR c !~ '^[a-z0-9_]+$') THEN
    PERFORM ops__fail('invalid reason code');
  END IF;
  PERFORM ops__lock();
  SELECT * INTO v FROM scheduled_slots WHERE slot_id = p_slot_id FOR UPDATE;
  IF NOT FOUND THEN PERFORM ops__fail('unknown slot ' || coalesce(p_slot_id, 'null')); END IF;
  IF v.github_run_id IS DISTINCT FROM p_github_run_id OR p_github_run_id IS NULL THEN
    PERFORM ops__conflict('slot is held by another run');
  END IF;
  -- 確保期限切れで missed になった後に届いた、同じ実行の結果は受け入れる。
  IF v.status <> 'claimed' AND NOT (v.status = 'missed' AND 'stale_run' = ANY (v.reason_codes)) THEN
    IF v.status = p_status AND v.reason_codes = v_codes THEN
      RETURN ops__slot_json(v);
    END IF;
    IF v.status = 'missed' AND p_status = 'failed' AND v.reason_codes[2:] = v_codes THEN
      RETURN ops__slot_json(v);
    END IF;
    PERFORM ops__conflict('slot already finished');
  END IF;
  UPDATE scheduled_slots SET status = p_status, reason_codes = v_codes, finished_at = v_now,
    lease_expires_at = NULL, updated_at = v_now
  WHERE slot_id = p_slot_id
  RETURNING * INTO v;
  RETURN ops__slot_json(v);
END $$;

-- 枠を登録して期限切れを missed にし、まだ報告していない missed を返す。
-- p_ack=false は登録と失効だけを行い、報告を保守処理に残す。
CREATE OR REPLACE FUNCTION public.ops_mark_missed(
  p_expected jsonb, p_now timestamptz DEFAULT NULL, p_ack boolean DEFAULT true
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
  v_now timestamptz := coalesce(p_now, now());
  v_out jsonb;
BEGIN
  PERFORM ops__lock();
  PERFORM ops__register(p_expected, v_now);
  PERFORM ops__expire(v_now);
  IF NOT coalesce(p_ack, true) THEN
    RETURN '[]'::jsonb;
  END IF;
  WITH acked AS (
    UPDATE scheduled_slots SET missed_reported_at = v_now, updated_at = v_now
    WHERE missed_at IS NOT NULL AND missed_reported_at IS NULL
    RETURNING *
  )
  SELECT coalesce(jsonb_agg(ops__slot_json(a::scheduled_slots) ORDER BY a.scheduled_at, a.slot_id), '[]'::jsonb)
  INTO v_out FROM acked a;
  RETURN v_out;
END $$;

-- {total, slots}。p_after は前ページ末尾の {scheduled_at, slot_id}。
CREATE OR REPLACE FUNCTION public.ops_list_slots(
  p_statuses jsonb DEFAULT NULL, p_job text DEFAULT NULL, p_since timestamptz DEFAULT NULL,
  p_slot_id text DEFAULT NULL, p_limit integer DEFAULT 500, p_after jsonb DEFAULT NULL
) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  WITH f AS (
    SELECT s.* FROM scheduled_slots s
    WHERE (p_statuses IS NULL OR jsonb_typeof(p_statuses) = 'null' OR p_statuses ? s.status)
      AND (p_job IS NULL OR s.job = p_job)
      AND (p_since IS NULL OR s.scheduled_at >= p_since)
      AND (p_slot_id IS NULL OR s.slot_id = p_slot_id)
  ), page AS (
    SELECT f.* FROM f
    WHERE p_after IS NULL OR jsonb_typeof(p_after) = 'null'
       OR (f.scheduled_at, f.slot_id COLLATE "C") > ((p_after->>'scheduled_at')::timestamptz,
                                                     (p_after->>'slot_id') COLLATE "C")
    ORDER BY f.scheduled_at, f.slot_id COLLATE "C"
    LIMIT greatest(1, least(coalesce(p_limit, 500), 1000))
  )
  SELECT jsonb_build_object(
    'total', (SELECT count(*) FROM f),
    'slots', coalesce((SELECT jsonb_agg(ops__slot_json(page::scheduled_slots)
                                        ORDER BY page.scheduled_at, page.slot_id COLLATE "C") FROM page), '[]'::jsonb));
$$;

DO $$
DECLARE r record;
BEGIN
  FOR r IN
    SELECT p.oid::regprocedure AS sig, p.proname FROM pg_proc p
    WHERE p.pronamespace = 'public'::regnamespace AND p.proname LIKE 'ops\_%'
  LOOP
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated, service_role', r.sig);
    IF r.proname NOT LIKE 'ops\_\_%' THEN
      EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO service_role', r.sig);
    END IF;
  END LOOP;
END $$;

COMMIT;

NOTIFY pgrst, 'reload schema';
