-- ADR-006 K3: 照合と容量集計。

BEGIN;

-- 索引が所有する全キー。p_section: objects | derived | legacy
CREATE OR REPLACE FUNCTION public.store_audit_keys(p_section text, p_after text, p_limit integer) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
SET statement_timeout = '60s' AS $$
DECLARE
  v_limit integer := least(greatest(coalesce(p_limit, 5000), 1), 20000);
  v_total bigint; v_rows jsonb;
BEGIN
  IF p_section = 'objects' THEN
    SELECT count(*) INTO v_total FROM storage_objects WHERE status <> 'purged';
    SELECT coalesce(jsonb_agg(jsonb_build_array(id, object_key, size_bytes, status, 'managed') ORDER BY id), '[]')
    INTO v_rows FROM (SELECT * FROM storage_objects WHERE status <> 'purged'
      AND (p_after IS NULL OR id > p_after::uuid) ORDER BY id LIMIT v_limit) s;
  ELSIF p_section = 'derived' THEN
    SELECT count(*) INTO v_total FROM derived_object_index WHERE status <> 'purged';
    SELECT coalesce(jsonb_agg(jsonb_build_array(id, object_key, size_bytes, status,
      CASE WHEN object_kind IN ('snapshot', 'snapshot_manifest', 'web_asof_bundle', 'web_asof_manifest')
           THEN 'managed' ELSE 'legacy' END) ORDER BY id), '[]')
    INTO v_rows FROM (SELECT id, object_key, size_bytes, status, object_kind FROM derived_object_index
      WHERE status <> 'purged' AND (p_after IS NULL OR id > p_after::uuid) ORDER BY id LIMIT v_limit) s;
  ELSIF p_section = 'legacy' THEN
    SELECT count(*) INTO v_total FROM store__legacy_rows() l WHERE l.status <> 'purged';
    SELECT coalesce(jsonb_agg(jsonb_build_array(k, to_jsonb(keys), size_bytes, status, 'legacy') ORDER BY k), '[]')
    INTO v_rows FROM (SELECT (l.tbl || ':' || l.id) COLLATE "C" k, l.keys, l.size_bytes, l.status
      FROM store__legacy_rows() l WHERE l.status <> 'purged'
      AND (p_after IS NULL OR (l.tbl || ':' || l.id) COLLATE "C" > p_after) ORDER BY 1 LIMIT v_limit) s;
  ELSE
    PERFORM store__fail('unknown audit section');
  END IF;
  RETURN jsonb_build_object('total', v_total, 'rows', v_rows);
END $$;

-- 旧索引には実体のない行があるので、直近の実測値があればそれで置き換える。
CREATE OR REPLACE FUNCTION public.store__indexed_bytes(p_legacy jsonb DEFAULT '{}'::jsonb) RETURNS bigint
LANGUAGE sql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT (coalesce((SELECT sum(size_bytes) FROM storage_objects WHERE status <> 'purged'), 0)
        + coalesce((SELECT sum(size_bytes) FROM derived_object_index WHERE status <> 'purged'), 0)
        + coalesce((SELECT sum(sz) FROM (
            SELECT keys[1] k, max(coalesce((p_legacy->>(tbl || ':' || id))::bigint, size_bytes)) sz
            FROM store__legacy_rows() WHERE status <> 'purged' GROUP BY 1) l), 0))::bigint;
$$;

CREATE OR REPLACE FUNCTION public.store_record_audit(
  p_now timestamptz, p_total bigint, p_unindexed bigint, p_count bigint, p_summary jsonb,
  p_legacy jsonb DEFAULT '{}'::jsonb
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE v_id bigint;
BEGIN
  INSERT INTO storage_audits (measured_at, total_bytes, indexed_bytes, unindexed_bytes, object_count, summary,
                              legacy_actual)
  VALUES (p_now, p_total, store__indexed_bytes(coalesce(p_legacy, '{}')), p_unindexed, p_count,
          coalesce(p_summary, '{}'), coalesce(p_legacy, '{}'))
  RETURNING id INTO v_id;
  RETURN jsonb_build_object('id', v_id);
END $$;

CREATE OR REPLACE FUNCTION public.store_capacity() RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT jsonb_build_object(
    'indexed_bytes', store__indexed_bytes(coalesce(
      (SELECT legacy_actual FROM storage_audits ORDER BY measured_at DESC, id DESC LIMIT 1), '{}')),
    'database_bytes', pg_database_size(current_database()),
    'audit', (SELECT jsonb_build_object('measured_at', measured_at, 'total_bytes', total_bytes,
                'indexed_bytes', indexed_bytes, 'unindexed_bytes', unindexed_bytes)
              FROM storage_audits ORDER BY measured_at DESC, id DESC LIMIT 1),
    -- 旧キャッシュの一回限りの削除が済むまで（X31）。旧キャッシュが無い環境では常に false。
    'old_caches_pending', EXISTS (
        SELECT 1 FROM cache_index c WHERE c.purge_state IS NULL
          AND (c.object_key LIKE 'cache/ohlc-store-zip-v2/objects/%' OR c.object_key LIKE 'cache/index-store-zip-v1/objects/%'))
      AND NOT EXISTS (SELECT 1 FROM storage_cleanup_runs WHERE scope = 'old_caches' AND finished_at IS NOT NULL),
    'markers', store_get_markers());
$$;

SELECT public.store__apply_grants();

COMMIT;
