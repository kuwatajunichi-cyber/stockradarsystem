-- ADR-006 K4: runs の結果 3 状態、理由コード、冪等な開始・終了 RPC。
-- 共通の補助関数もここで定義する。

BEGIN;

-- ---------------------------------------------------------------- 補助
CREATE OR REPLACE FUNCTION public.store__conflict(p_msg text) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  RAISE EXCEPTION USING ERRCODE = 'SR409', MESSAGE = 'storage_conflict: ' || p_msg;
END $$;

CREATE OR REPLACE FUNCTION public.store__fail(p_msg text) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  RAISE EXCEPTION USING ERRCODE = 'SR400', MESSAGE = 'storage_error: ' || p_msg;
END $$;

CREATE OR REPLACE FUNCTION public.store__lock(p_key text) RETURNS void
LANGUAGE sql SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT pg_advisory_xact_lock(hashtextextended('adr006:' || p_key, 0));
$$;

-- 新しい RPC（store_*）を service_role だけに公開し、内部関数（store__*）は誰にも公開しない。
CREATE OR REPLACE FUNCTION public.store__apply_grants() RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE r record;
BEGIN
  FOR r IN
    SELECT p.oid::regprocedure AS sig, p.proname
    FROM pg_proc p
    WHERE p.pronamespace = 'public'::regnamespace
      AND (p.proname LIKE 'store\_%' OR p.proname = 'finalize_run')
  LOOP
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated, service_role', r.sig);
    IF r.proname NOT LIKE 'store\_\_%' THEN
      EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO service_role', r.sig);
    END IF;
  END LOOP;
END $$;

CREATE OR REPLACE FUNCTION public.store__secure_table(p_table text) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', p_table);
  EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC, anon, authenticated, service_role', p_table);
  EXECUTE format('GRANT SELECT ON TABLE public.%I TO service_role', p_table);
END $$;

-- ---------------------------------------------------------------- runs
ALTER TABLE public.runs
  ADD COLUMN IF NOT EXISTS outcome_version integer NOT NULL DEFAULT 1,
  ADD COLUMN IF NOT EXISTS reason_codes text[] NOT NULL DEFAULT '{}',
  ADD COLUMN IF NOT EXISTS run_attempt integer NOT NULL DEFAULT 1,
  ADD COLUMN IF NOT EXISTS mode text,
  ADD COLUMN IF NOT EXISTS slot_id text,
  ADD COLUMN IF NOT EXISTS outcome_detail jsonb NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE public.runs DROP CONSTRAINT IF EXISTS runs_status_check;
ALTER TABLE public.runs ADD CONSTRAINT runs_status_check
  CHECK (status IN ('pending', 'running', 'success', 'degraded', 'failed', 'cancelled'));

-- 試行ごとに別の行を持てるようにする。
ALTER TABLE public.runs DROP CONSTRAINT IF EXISTS runs_workflow_github_run_id_key;
ALTER TABLE public.runs ADD CONSTRAINT runs_workflow_run_attempt_key UNIQUE (workflow, github_run_id, run_attempt);
ALTER TABLE public.runs ADD CONSTRAINT runs_run_attempt_check CHECK (run_attempt >= 1);

UPDATE public.runs
SET reason_codes = CASE
  WHEN degraded_reason IS NOT NULL AND degraded_reason <> '' THEN ARRAY[degraded_reason]
  WHEN status IN ('failed', 'cancelled') THEN ARRAY['legacy_unspecified']
  ELSE '{}'::text[] END
WHERE outcome_version = 1 AND reason_codes = '{}';

ALTER TABLE public.runs ADD CONSTRAINT runs_outcome_v2_check CHECK (
  outcome_version = 1 OR (
    outcome_version = 2
    AND mode IS NOT NULL AND mode <> ''
    AND jsonb_typeof(outcome_detail) = 'object'
    AND (
      (status = 'running' AND finished_at_utc IS NULL)
      OR (status IN ('success', 'degraded', 'failed')
          AND finished_at_utc IS NOT NULL
          AND cardinality(reason_codes) >= 1
          AND array_position(reason_codes, NULL) IS NULL
          AND array_position(reason_codes, '') IS NULL)
    )
  )
);

CREATE INDEX IF NOT EXISTS runs_running_idx ON public.runs (started_at_utc) WHERE status = 'running';
CREATE INDEX IF NOT EXISTS runs_slot_idx ON public.runs (slot_id) WHERE slot_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS runs_started_idx ON public.runs (started_at_utc);

CREATE OR REPLACE FUNCTION public.store__run_json(r public.runs) RETURNS jsonb
LANGUAGE sql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT jsonb_build_object(
    'id', r.id, 'workflow', r.workflow, 'github_run_id', r.github_run_id,
    'attempt', r.run_attempt, 'run_date', r.run_date, 'mode', r.mode, 'slot_id', r.slot_id,
    'status', r.status, 'started_at', r.started_at_utc, 'finished_at', r.finished_at_utc,
    'reasons', to_jsonb(r.reason_codes), 'outcome_version', r.outcome_version);
$$;

CREATE OR REPLACE FUNCTION public.store_start_run(
  p_workflow text, p_github_run_id bigint, p_attempt integer, p_run_date date,
  p_mode text, p_slot_id text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE v public.runs;
BEGIN
  IF coalesce(p_workflow, '') = '' OR p_github_run_id IS NULL OR coalesce(p_mode, '') = ''
     OR p_attempt IS NULL OR p_attempt < 1 THEN
    PERFORM store__fail('invalid run parameters');
  END IF;
  INSERT INTO runs (workflow, github_run_id, run_attempt, run_date, mode, slot_id, status, outcome_version)
  VALUES (p_workflow, p_github_run_id, p_attempt, p_run_date, p_mode, p_slot_id, 'running', 2)
  ON CONFLICT (workflow, github_run_id, run_attempt) DO NOTHING
  RETURNING * INTO v;
  IF v.id IS NULL THEN
    SELECT * INTO v FROM runs
    WHERE workflow = p_workflow AND github_run_id = p_github_run_id AND run_attempt = p_attempt;
    IF v.outcome_version <> 2 OR v.run_date IS DISTINCT FROM p_run_date
       OR v.mode IS DISTINCT FROM p_mode OR v.slot_id IS DISTINCT FROM p_slot_id THEN
      PERFORM store__conflict('run identity reused with different parameters');
    END IF;
  END IF;
  RETURN store__run_json(v);
END $$;

CREATE OR REPLACE FUNCTION public.finalize_run(
  p_run_id uuid, p_status text, p_reason_codes jsonb, p_detail jsonb DEFAULT '{}'::jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
  v public.runs;
  v_codes text[];
BEGIN
  IF p_status IS NULL OR p_status NOT IN ('success', 'degraded', 'failed') THEN
    PERFORM store__fail('invalid run status');
  END IF;
  IF p_reason_codes IS NULL OR jsonb_typeof(p_reason_codes) <> 'array' OR jsonb_array_length(p_reason_codes) = 0 THEN
    PERFORM store__fail('reason codes required');
  END IF;
  SELECT array_agg(c ORDER BY n) INTO v_codes FROM jsonb_array_elements_text(p_reason_codes) WITH ORDINALITY t(c, n);
  IF EXISTS (SELECT 1 FROM unnest(v_codes) c WHERE c IS NULL OR c !~ '^[a-z0-9_]+$') THEN
    PERFORM store__fail('invalid reason code');
  END IF;
  SELECT * INTO v FROM runs WHERE id = p_run_id FOR UPDATE;
  IF NOT FOUND THEN PERFORM store__fail('unknown run ' || coalesce(p_run_id::text, 'null')); END IF;
  IF v.status NOT IN ('running', 'pending') THEN
    IF v.status = p_status AND v.reason_codes = v_codes THEN
      RETURN store__run_json(v);
    END IF;
    PERFORM store__conflict('run already finished');
  END IF;
  UPDATE runs SET
    status = p_status,
    reason_codes = v_codes,
    outcome_detail = coalesce(p_detail, '{}'::jsonb),
    finished_at_utc = now(),
    degraded_reason = CASE WHEN v_codes[1] = 'ok' THEN NULL ELSE v_codes[1] END
  WHERE id = p_run_id
  RETURNING * INTO v;
  RETURN store__run_json(v);
END $$;

CREATE OR REPLACE FUNCTION public.store_running_runs() RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT coalesce(jsonb_agg(store__run_json(r) ORDER BY r.started_at_utc, r.id), '[]'::jsonb)
  FROM runs r WHERE r.status = 'running';
$$;

-- ---------------------------------------------------------------- 運用ビュー（既存列を保ち末尾に追加）
CREATE OR REPLACE VIEW public.ops_runs_by_day
WITH (security_invoker = true) AS
SELECT
  workflow,
  run_date,
  status,
  count(*)::bigint AS run_count,
  min(started_at_utc) AS first_started_at_utc,
  max(finished_at_utc) AS last_finished_at_utc,
  coalesce((
    SELECT array_agg(DISTINCT c ORDER BY c)
    FROM public.runs r2, unnest(r2.reason_codes) c
    WHERE r2.workflow = r.workflow AND r2.run_date IS NOT DISTINCT FROM r.run_date AND r2.status = r.status
  ), '{}'::text[]) AS reason_codes,
  max(run_attempt) AS max_run_attempt,
  array_remove(array_agg(DISTINCT mode ORDER BY mode), NULL) AS modes
FROM public.runs r
GROUP BY workflow, run_date, status;

CREATE OR REPLACE VIEW public.ops_runs_success_rate_30d
WITH (security_invoker = true) AS
SELECT
  workflow,
  count(*) FILTER (WHERE status = 'success')::bigint AS n_success,
  count(*) FILTER (WHERE status = 'failed')::bigint AS n_failed,
  count(*) FILTER (WHERE status = 'cancelled')::bigint AS n_cancelled,
  count(*) FILTER (WHERE status IN ('success', 'degraded', 'failed', 'cancelled'))::bigint AS n_terminal,
  count(*) FILTER (WHERE status IN ('pending', 'running'))::bigint AS n_open,
  round(count(*) FILTER (WHERE status = 'success')::numeric
        / nullif(count(*) FILTER (WHERE status IN ('success', 'degraded', 'failed', 'cancelled')), 0)::numeric, 4)
    AS success_rate,
  count(*) FILTER (WHERE status = 'degraded')::bigint AS n_degraded,
  round(count(*) FILTER (WHERE status IN ('success', 'degraded'))::numeric
        / nullif(count(*) FILTER (WHERE status IN ('success', 'degraded', 'failed', 'cancelled')), 0)::numeric, 4)
    AS delivery_rate
FROM public.runs
WHERE started_at_utc >= now() - interval '30 days'
GROUP BY workflow;

REVOKE ALL ON TABLE public.ops_runs_by_day FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON TABLE public.ops_runs_success_rate_30d FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON TABLE public.ops_runs_by_day TO service_role;
GRANT SELECT ON TABLE public.ops_runs_success_rate_30d TO service_role;

SELECT public.store__apply_grants();

COMMIT;
