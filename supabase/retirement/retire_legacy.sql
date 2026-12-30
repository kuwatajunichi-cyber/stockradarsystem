-- ADR-006 一回限りの撤去（自動適用の対象外。所有者権限で 1 回だけ実行する）。
--
-- 前提: `python -m stockradar.store.cleanup` で scope=retirement の一覧を作り、退避・照合・承認・
--       実体削除まで終えていること（storage_cleanup_runs に完了記録がある）。
-- 内容: 旧系列の行、latest / staging / CAS / lease / MNC の表と旧 RPC、試験用セットを撤去し、
--       metric_set_versions.set_fingerprint に一意制約を付ける。
-- 条件を満たさなければ全体を取り消す。再実行しても何も壊さない。

BEGIN;

DO $$
DECLARE
  v_run public.storage_cleanup_runs;
  v_sets uuid[] := public.store__test_sets();
  t text;
  n bigint;
  r record;
BEGIN
  IF NOT EXISTS (SELECT 1 FROM public.storage_markers WHERE name = 'legacy_migration_complete') THEN
    RAISE EXCEPTION 'retirement refused: legacy migration is not complete';
  END IF;
  SELECT * INTO v_run FROM public.storage_cleanup_runs
  WHERE scope = 'retirement' AND finished_at IS NOT NULL
    AND coalesce(params->>'backup_sha256', '') ~ '^[a-f0-9]{64}$'
  ORDER BY finished_at DESC LIMIT 1;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'retirement refused: no finished retirement cleanup with verified backup';
  END IF;
  IF EXISTS (SELECT 1 FROM public.derived_object_index
             WHERE status <> 'purged' AND (
               object_kind IN ('series', 'series_manifest', 'series_seed_delta', 'series_repair_delta')
               OR metric_set_version_id = ANY (v_sets))) THEN
    RAISE EXCEPTION 'retirement refused: target objects are not purged';
  END IF;
  IF EXISTS (SELECT 1 FROM public.metric_set_versions WHERE id = ANY (v_sets) AND lifecycle_status = 'active')
     OR EXISTS (SELECT 1 FROM public.active_metric_set WHERE metric_set_version_id = ANY (v_sets)) THEN
    RAISE EXCEPTION 'retirement refused: test set is active';
  END IF;
  IF EXISTS (SELECT 1 FROM public.derived_generation_runs WHERE status = 'pending') THEN
    RAISE EXCEPTION 'retirement refused: pending generations exist';
  END IF;

  PERFORM set_config('stockradar.delete_guard', 'retire', true);

  -- 旧 RPC
  FOR r IN
    SELECT p.oid::regprocedure AS sig FROM pg_proc p
    WHERE p.pronamespace = 'public'::regnamespace AND p.proname = ANY (ARRAY[
      'commit_fixed_cache', 'commit_jpx_url_cache', 'commit_cache_pointer_cas',
      'commit_derived_object', 'begin_derived_generation', 'register_pending_derived_object',
      'register_pending_derived_objects', 'mark_derived_object_uploaded', 'mark_derived_objects_uploaded',
      'heartbeat_derived_generation', 'commit_derived_generation', 'mark_derived_generation_failed',
      'list_stale_derived_generations', 'mark_orphan_object_purged', 'mark_orphan_derived_objects_purged',
      'stage_latest_derived_observations', 'set_pending_generation_object_set_digest',
      'commit_monthly_snapshot_with_backfill_request', 'commit_trade_date_progress', 'commit_series_repair',
      'claim_mnc_outbox', 'reconcile_mnc_outbox', 'heartbeat_mnc_outbox', 'mark_mnc_outbox_dispatched',
      'fail_mnc_outbox', 'finish_mnc_outbox_chunk', 'get_adr005_feature_start_release_month',
      'list_committed_monthly_snapshot_rows'])
  LOOP
    EXECUTE format('DROP FUNCTION %s', r.sig);
  END LOOP;
  DROP TRIGGER IF EXISTS derived_object_request_id_from_generation ON public.derived_object_index;
  DROP FUNCTION IF EXISTS public.set_derived_object_request_id();

  -- request_id 列は監査用に残し、外部キーだけ外す。
  FOR r IN
    SELECT conrelid::regclass tbl, conname FROM pg_constraint
    WHERE contype = 'f' AND confrelid = to_regclass('public.monthly_new_core_backfill_requests')
      AND conrelid IN ('public.derived_object_index'::regclass, 'public.derived_generation_runs'::regclass)
  LOOP
    EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', r.tbl, r.conname);
  END LOOP;

  FOREACH t IN ARRAY ARRAY['latest_derived_observations', 'latest_derived_observations_staging',
      'derived_generation_series_cas', 'series_write_leases', 'adr005_cache_key_leases', 'adr005_runtime_config',
      'request_release_links', 'monthly_new_core_series_repairs', 'monthly_new_core_backfill_events',
      'monthly_new_core_backfill_outbox', 'monthly_new_core_backfill_requests'] LOOP
    IF to_regclass('public.' || t) IS NOT NULL THEN
      EXECUTE format('SELECT count(*) FROM public.%I', t) INTO n;
      IF n IS DISTINCT FROM (v_run.params->'tables'->>t)::bigint THEN
        RAISE EXCEPTION 'retirement refused: % has % rows but backup recorded %', t, n, v_run.params->'tables'->>t;
      END IF;
      INSERT INTO public.storage_prune_log (pruned_at, table_name, bucket, row_count)
      VALUES (now(), t, 'retirement:' || v_run.manifest_sha256, n);
      EXECUTE format('DROP TABLE public.%I', t);
    END IF;
  END LOOP;

  WITH d AS (
    DELETE FROM public.derived_object_index
    WHERE object_kind IN ('series', 'series_manifest', 'series_seed_delta', 'series_repair_delta')
       OR metric_set_version_id = ANY (v_sets)
    RETURNING object_kind, size_bytes)
  INSERT INTO public.storage_prune_log (pruned_at, table_name, bucket, row_count, total_bytes)
  SELECT now(), 'derived_object_index', 'retirement:' || object_kind, count(*), coalesce(sum(size_bytes), 0)
  FROM d GROUP BY object_kind;

  DELETE FROM public.storage_pins WHERE object_id IN (
    SELECT id FROM public.derived_generation_runs
    WHERE metric_set_version_id = ANY (v_sets) OR artifact_profile = 'series_only');
  WITH d AS (
    DELETE FROM public.derived_generation_runs g
    WHERE (g.metric_set_version_id = ANY (v_sets) OR g.artifact_profile = 'series_only')
      AND NOT EXISTS (SELECT 1 FROM public.derived_object_index o WHERE o.generation_id = g.id)
    RETURNING 1)
  INSERT INTO public.storage_prune_log (pruned_at, table_name, bucket, row_count)
  SELECT now(), 'derived_generation_runs', 'retirement', count(*) FROM d HAVING count(*) > 0;

  DELETE FROM public.metric_set_members WHERE metric_set_version_id = ANY (v_sets);
  DELETE FROM public.metric_set_versions WHERE id = ANY (v_sets);

  PERFORM set_config('stockradar.delete_guard', '', true);
  INSERT INTO public.storage_markers (name, value)
  VALUES ('legacy_retired', jsonb_build_object('manifest_sha256', v_run.manifest_sha256))
  ON CONFLICT (name) DO NOTHING;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS metric_set_versions_fingerprint_key ON public.metric_set_versions (set_fingerprint);
ALTER TABLE public.metric_set_versions DROP CONSTRAINT IF EXISTS metric_set_versions_fingerprint_real;
ALTER TABLE public.metric_set_versions ADD CONSTRAINT metric_set_versions_fingerprint_real
  CHECK (set_fingerprint !~ '^(.)\1{63}$');

-- 撤去用の RPC は役目を終えたので消す。
DROP FUNCTION IF EXISTS public.store_retire_claim(text, jsonb);
DROP FUNCTION IF EXISTS public.store_retire_complete(text, jsonb);
DROP FUNCTION IF EXISTS public.store__retire_run(text);
DROP FUNCTION IF EXISTS public.store_retire_candidates(uuid, integer);
DROP FUNCTION IF EXISTS public.store_retire_tables();

COMMIT;
NOTIFY pgrst, 'reload schema';
