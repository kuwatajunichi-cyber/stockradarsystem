-- Scoped orphan cleanup for derived_object_index (contract: docs/contracts/derived_orphan_sweep.md).
-- Callers pass the exact ids whose R2 objects were already deleted.
-- Only status = 'orphan' rows are touched. An empty array is a no-op preflight probe.
-- The legacy unscoped RPC from 020 stays in place for callers on older revisions.

BEGIN;

CREATE OR REPLACE FUNCTION public.delete_orphan_derived_objects_by_id(p_object_ids uuid[])
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
SET statement_timeout = '60s'
AS $$
DECLARE
  n integer := 0;
BEGIN
  IF p_object_ids IS NULL THEN
    RAISE EXCEPTION 'delete_orphan_derived_objects_by_id: p_object_ids is required';
  END IF;
  IF cardinality(p_object_ids) > 5000 THEN
    RAISE EXCEPTION 'delete_orphan_derived_objects_by_id: at most 5000 ids per call';
  END IF;
  DELETE FROM public.derived_object_index
  WHERE id = ANY (p_object_ids)
    AND status = 'orphan';
  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN n;
END;
$$;

CREATE OR REPLACE FUNCTION public.mark_orphan_derived_objects_purged(p_object_ids uuid[])
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
SET statement_timeout = '60s'
AS $$
DECLARE
  n integer := 0;
BEGIN
  IF p_object_ids IS NULL THEN
    RAISE EXCEPTION 'mark_orphan_derived_objects_purged: p_object_ids is required';
  END IF;
  IF cardinality(p_object_ids) > 5000 THEN
    RAISE EXCEPTION 'mark_orphan_derived_objects_purged: at most 5000 ids per call';
  END IF;
  UPDATE public.derived_object_index
  SET purged_at = now()
  WHERE id = ANY (p_object_ids)
    AND status = 'orphan'
    AND purged_at IS NULL;
  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN n;
END;
$$;

-- Same measure Supabase reports: the sum over all databases in the cluster.
CREATE OR REPLACE FUNCTION public.derived_storage_capacity()
RETURNS jsonb
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
  SELECT jsonb_build_object(
    'database_bytes', (SELECT sum(pg_catalog.pg_database_size(d.datname))::bigint FROM pg_catalog.pg_database d),
    'derived_object_index_bytes', pg_catalog.pg_total_relation_size('public.derived_object_index'::regclass)
  );
$$;

REVOKE ALL ON FUNCTION public.delete_orphan_derived_objects_by_id(uuid[])
  FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.mark_orphan_derived_objects_purged(uuid[])
  FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.derived_storage_capacity()
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.delete_orphan_derived_objects_by_id(uuid[]) TO service_role;
GRANT EXECUTE ON FUNCTION public.mark_orphan_derived_objects_purged(uuid[]) TO service_role;
GRANT EXECUTE ON FUNCTION public.derived_storage_capacity() TO service_role;

COMMIT;

NOTIFY pgrst, 'reload schema';
