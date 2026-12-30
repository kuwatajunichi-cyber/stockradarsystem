-- ADR-006 K3: 旧索引を読取専用にし、削除の進行状態だけを別列で持つ。
-- runs からの CASCADE を RESTRICT に変え、直接の書込み権限を剥奪する。

BEGIN;

CREATE OR REPLACE FUNCTION public.store__legacy_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
  v_cols text[] := ARRAY['purge_state', 'purging_at', 'purged_at', 'purge_run_id'];
BEGIN
  IF TG_OP = 'INSERT' THEN
    RAISE EXCEPTION USING ERRCODE = 'SR403', MESSAGE = TG_TABLE_NAME || ' is read-only legacy';
  END IF;
  IF (to_jsonb(NEW) - v_cols) IS DISTINCT FROM (to_jsonb(OLD) - v_cols) THEN
    RAISE EXCEPTION USING ERRCODE = 'SR403', MESSAGE = TG_TABLE_NAME || ' is read-only legacy';
  END IF;
  IF NEW.purge_state IS DISTINCT FROM OLD.purge_state AND NOT coalesce((
       (OLD.purge_state IS NULL AND NEW.purge_state = 'purging')
    OR (OLD.purge_state = 'purging' AND NEW.purge_state = 'purged')), false) THEN
    PERFORM store__fail('illegal legacy purge transition');
  END IF;
  RETURN NEW;
END $$;

DO $$
DECLARE r record; t text;
BEGIN
  FOR r IN
    SELECT conrelid::regclass AS tbl, conname, pg_get_constraintdef(oid) AS def
    FROM pg_constraint
    WHERE contype = 'f' AND confrelid = 'public.runs'::regclass AND confdeltype <> 'r'
  LOOP
    EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', r.tbl, r.conname);
    EXECUTE format('ALTER TABLE %s ADD CONSTRAINT %I %s ON DELETE RESTRICT', r.tbl, r.conname,
                   regexp_replace(r.def, ' ON DELETE (CASCADE|SET NULL|SET DEFAULT|NO ACTION)', ''));
  END LOOP;

  FOREACH t IN ARRAY ARRAY['artifact_index', 'cache_index', 'cache_pointers', 'monthly_snapshots', 'publish_status'] LOOP
    EXECUTE format($f$ALTER TABLE public.%I
      ADD COLUMN purge_state text CHECK (purge_state IN ('purging', 'purged')),
      ADD COLUMN purging_at timestamptz,
      ADD COLUMN purged_at timestamptz,
      ADD COLUMN purge_run_id uuid,
      ADD CONSTRAINT %I CHECK (
        (purge_state IS NULL AND purging_at IS NULL AND purged_at IS NULL)
        OR (purge_state IS NOT NULL AND purge_state = 'purging' AND purging_at IS NOT NULL AND purge_run_id IS NOT NULL AND purged_at IS NULL)
        OR (purge_state IS NOT NULL AND purge_state = 'purged' AND purging_at IS NOT NULL AND purge_run_id IS NOT NULL AND purged_at IS NOT NULL))$f$,
      t, t || '_purge_state');
    EXECUTE format('CREATE TRIGGER store_legacy_guard BEFORE INSERT OR UPDATE ON public.%I FOR EACH ROW EXECUTE FUNCTION public.store__legacy_guard()', t);
    PERFORM public.store__secure_table(t);
    PERFORM public.store__protect(t, 'purged');
  END LOOP;

  FOREACH t IN ARRAY ARRAY['runs', 'latest_derived_observations', 'latest_derived_observations_staging',
      'derived_generation_series_cas', 'series_write_leases', 'adr005_cache_key_leases', 'adr005_runtime_config',
      'monthly_new_core_backfill_requests', 'monthly_new_core_backfill_events', 'monthly_new_core_backfill_outbox',
      'monthly_new_core_series_repairs', 'request_release_links'] LOOP
    PERFORM public.store__secure_table(t);
  END LOOP;
END $$;

-- 旧索引の各行と、その行が所有する実体キー。
CREATE OR REPLACE FUNCTION public.store__legacy_rows()
RETURNS TABLE (tbl text, id text, keys text[], size_bytes bigint, target_date date, created_at timestamptz,
               status text, purge_run_id uuid, blocked boolean)
LANGUAGE plpgsql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE v_mnc boolean := to_regclass('public.monthly_new_core_backfill_requests') IS NOT NULL;
BEGIN
  RETURN QUERY
  SELECT 'artifact_index'::text, a.id::text,
    ARRAY[a.object_key] || CASE WHEN a.object_key ~ '^runs/.+/artifacts/[^/]+/[^/]+$'
      THEN ARRAY[regexp_replace(a.object_key, '/artifacts/([^/]+)/[^/]+$', '/manifests/\1.json')]
      ELSE '{}'::text[] END,
    coalesce(a.size_bytes, 0), r.run_date, coalesce(a.committed_at_utc, r.started_at_utc),
    coalesce(a.purge_state, 'legacy'), a.purge_run_id, false
  FROM artifact_index a JOIN runs r ON r.id = a.run_id
  UNION ALL
  SELECT 'publish_status', p.id::text, ARRAY[p.object_key, p.manifest_object_key], p.size_bytes, p.run_date,
    p.created_at_utc, coalesce(p.purge_state, 'legacy'), p.purge_run_id, false
  FROM publish_status p
  UNION ALL
  SELECT 'cache_index', c.id::text,
    CASE WHEN c.object_key IS NOT NULL THEN ARRAY[c.object_key] ELSE coalesce((
      SELECT array_agg(e.value->>'object_key' ORDER BY e.key) FROM jsonb_each(c.object_keys) e
      WHERE jsonb_typeof(e.value) = 'object' AND e.value ? 'object_key'), '{}') END,
    coalesce(c.size_bytes, 0), substring(c.cache_key from '(\d{4}-\d{2}-\d{2})$')::date,
    c.created_at_utc, coalesce(c.purge_state, 'legacy'), c.purge_run_id, false
  FROM cache_index c
  UNION ALL
  SELECT 'cache_pointers', cp.cache_key, ARRAY[cp.object_key], cp.size_bytes, NULL::date,
    cp.committed_at_utc, coalesce(cp.purge_state, 'legacy'), cp.purge_run_id, false
  FROM cache_pointers cp;

  IF v_mnc THEN
    RETURN QUERY EXECUTE $q$
      SELECT 'monthly_snapshots'::text, m.id::text,
        coalesce((SELECT array_agg(e.value->>'object_key' ORDER BY e.key) FROM jsonb_each(m.object_keys) e
                  WHERE jsonb_typeof(e.value) = 'object' AND e.value ? 'object_key'), '{}'),
        coalesce((SELECT sum((e.value->>'size_bytes')::bigint) FROM jsonb_each(m.object_keys) e
                  WHERE jsonb_typeof(e.value) = 'object'), 0)::bigint,
        m.snapshot_date, m.created_at_utc, coalesce(m.purge_state, 'legacy'), m.purge_run_id,
        EXISTS (SELECT 1 FROM public.monthly_new_core_backfill_requests q WHERE q.monthly_snapshot_id = m.id)
      FROM public.monthly_snapshots m$q$;
  ELSE
    RETURN QUERY
    SELECT 'monthly_snapshots'::text, m.id::text,
      coalesce((SELECT array_agg(e.value->>'object_key' ORDER BY e.key) FROM jsonb_each(m.object_keys) e
                WHERE jsonb_typeof(e.value) = 'object' AND e.value ? 'object_key'), '{}'),
      coalesce((SELECT sum((e.value->>'size_bytes')::bigint) FROM jsonb_each(m.object_keys) e
                WHERE jsonb_typeof(e.value) = 'object'), 0)::bigint,
      m.snapshot_date, m.created_at_utc, coalesce(m.purge_state, 'legacy'), m.purge_run_id, false
    FROM monthly_snapshots m;
  END IF;
END $$;

SELECT public.store__apply_grants();

COMMIT;
