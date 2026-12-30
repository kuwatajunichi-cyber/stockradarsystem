-- ADR-006 K3: 承認済み一覧による一回限りの削除と撤去の準備。

BEGIN;

-- 撤去対象の試験用セット（固定）。
CREATE OR REPLACE FUNCTION public.store__test_sets() RETURNS uuid[]
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT ARRAY['11111111-2222-3333-4444-555555555555', '22222222-3333-4444-5555-666666666666']::uuid[];
$$;

CREATE OR REPLACE FUNCTION public.store_cleanup_approve(p_sha256 text, p_scope text, p_params jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE v storage_cleanup_runs;
BEGIN
  IF p_scope NOT IN ('old_caches', 'unindexed_series', 'legacy_rows', 'legacy_objects', 'retirement',
                     'mark_migrated') THEN
    PERFORM store__fail('unknown cleanup scope');
  END IF;
  -- 旧キャッシュは移行で取り込むので、移行完了の印を必須にする。
  IF p_scope IN ('old_caches', 'legacy_rows', 'legacy_objects', 'retirement') AND NOT store__marker('legacy_migration_complete') THEN
    PERFORM store__conflict('legacy migration is not complete');
  END IF;
  IF p_scope IN ('unindexed_series', 'retirement') AND coalesce(p_params->>'backup_sha256', '') !~ '^[a-f0-9]{64}$' THEN
    PERFORM store__conflict('verified backup required');
  END IF;
  INSERT INTO storage_cleanup_runs (manifest_sha256, scope, params)
  VALUES (p_sha256, p_scope, coalesce(p_params, '{}')) ON CONFLICT (manifest_sha256) DO NOTHING;
  SELECT * INTO v FROM storage_cleanup_runs WHERE manifest_sha256 = p_sha256;
  IF v.scope <> p_scope THEN PERFORM store__conflict('manifest scope mismatch'); END IF;
  INSERT INTO storage_gc_runs (id, source, started_at, planned)
  VALUES (v.run_id, 'cleanup', now(), coalesce((p_params->>'count')::int, 0)) ON CONFLICT (id) DO NOTHING;
  RETURN to_jsonb(v);
END $$;

CREATE OR REPLACE FUNCTION public.store_cleanup_finish(p_sha256 text, p_result jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE v storage_cleanup_runs;
BEGIN
  UPDATE storage_cleanup_runs SET finished_at = now(), result = coalesce(p_result, '{}')
  WHERE manifest_sha256 = p_sha256 RETURNING * INTO v;
  IF NOT FOUND THEN PERFORM store__fail('unknown cleanup manifest'); END IF;
  RETURN to_jsonb(v);
END $$;

-- 渡したキーのうち、いずれかの索引（全状態）が持つものを返す。
CREATE OR REPLACE FUNCTION public.store_indexed_keys(p_keys jsonb) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  WITH k AS MATERIALIZED (SELECT jsonb_array_elements_text(p_keys) key)
  SELECT coalesce(jsonb_agg(DISTINCT key), '[]') FROM (
    SELECT d.object_key key FROM derived_object_index d JOIN k ON k.key = d.object_key
    UNION ALL SELECT o.object_key FROM storage_objects o JOIN k ON k.key = o.object_key
    UNION ALL SELECT x FROM store__legacy_rows() l, unnest(l.keys) x JOIN k ON k.key = x) s;
$$;

-- 指定 prefix の下で索引（全状態）が持つキーと状態。
CREATE OR REPLACE FUNCTION public.store_prefix_keys(p_prefix text, p_after uuid, p_limit integer) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  WITH f AS NOT MATERIALIZED (
    SELECT d.id, d.object_key, d.status, d.object_kind FROM derived_object_index d
    WHERE left(d.object_key, length(p_prefix)) = p_prefix)
  SELECT jsonb_build_object('total', (SELECT count(*) FROM f), 'rows', coalesce((
    SELECT jsonb_agg(jsonb_build_array(id, object_key, status, object_kind) ORDER BY id)
    FROM (SELECT * FROM f WHERE p_after IS NULL OR id > p_after ORDER BY id
          LIMIT least(greatest(coalesce(p_limit, 5000), 1), 10000)) s), '[]'));
$$;

-- 撤去対象の派生行。
CREATE OR REPLACE FUNCTION public.store_retire_candidates(p_after uuid, p_limit integer) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  WITH f AS NOT MATERIALIZED (
    SELECT d.id, d.object_key, d.size_bytes, d.byte_sha256, d.status FROM derived_object_index d
    WHERE d.status <> 'purged' AND (
      d.object_kind IN ('series', 'series_manifest', 'series_seed_delta', 'series_repair_delta')
      OR d.metric_set_version_id = ANY (store__test_sets()))
  )
  SELECT jsonb_build_object('total', (SELECT count(*) FROM f), 'rows', coalesce((
    SELECT jsonb_agg(jsonb_build_object('id', id, 'key', object_key, 'size', coalesce(size_bytes, 0),
                                        'sha256', byte_sha256, 'status', status) ORDER BY id)
    FROM (SELECT * FROM f WHERE p_after IS NULL OR id > p_after ORDER BY id
          LIMIT least(greatest(coalesce(p_limit, 5000), 1), 10000)) s), '[]'));
$$;

CREATE OR REPLACE FUNCTION public.store__retire_run(p_sha256 text) RETURNS uuid
LANGUAGE plpgsql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE v uuid;
BEGIN
  SELECT run_id INTO v FROM storage_cleanup_runs WHERE manifest_sha256 = p_sha256 AND scope = 'retirement';
  IF v IS NULL THEN PERFORM store__conflict('retirement manifest not approved'); END IF;
  IF EXISTS (SELECT 1 FROM metric_set_versions WHERE id = ANY (store__test_sets()) AND lifecycle_status = 'active') THEN
    PERFORM store__conflict('test set is active');
  END IF;
  RETURN v;
END $$;

CREATE OR REPLACE FUNCTION public.store_retire_claim(p_sha256 text, p_ids jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
SET statement_timeout = '60s' AS $$
DECLARE v_run uuid := store__retire_run(p_sha256); v_ids uuid[]; v_out jsonb;
BEGIN
  SELECT array_agg(x::uuid) INTO v_ids FROM jsonb_array_elements_text(p_ids) x;
  IF coalesce(cardinality(v_ids), 0) > 5000 THEN PERFORM store__fail('at most 5000 ids'); END IF;
  IF EXISTS (SELECT 1 FROM derived_object_index d WHERE d.id = ANY (v_ids)
             AND d.object_kind IN ('snapshot', 'snapshot_manifest', 'web_asof_bundle', 'web_asof_manifest')
             AND NOT d.metric_set_version_id = ANY (store__test_sets())) THEN
    PERFORM store__conflict('row is not a retirement target');
  END IF;
  IF EXISTS (SELECT 1 FROM derived_object_index d JOIN storage_pins p ON p.object_id = d.generation_id
             WHERE d.id = ANY (v_ids) AND p.until > now()) THEN
    PERFORM store__conflict('retirement target is pinned');
  END IF;
  IF EXISTS (SELECT 1 FROM derived_object_index d JOIN derived_object_index x ON x.object_key = d.object_key
             WHERE d.id = ANY (v_ids) AND x.id <> d.id AND x.status <> 'purged'
               AND x.object_kind IN ('snapshot', 'snapshot_manifest', 'web_asof_bundle', 'web_asof_manifest')
               AND NOT x.metric_set_version_id = ANY (store__test_sets())) THEN
    PERFORM store__conflict('retirement target shares a key with a live object');
  END IF;
  UPDATE derived_object_index SET status = 'purging', purging_at = now(), purge_run_id = v_run
  WHERE id = ANY (v_ids) AND status IN ('committed', 'superseded', 'orphan');
  UPDATE derived_generation_runs SET status = 'purging', purging_at = now(), purge_run_id = v_run
  WHERE metric_set_version_id = ANY (store__test_sets()) AND status IN ('committed', 'superseded', 'orphan')
    AND id IN (SELECT generation_id FROM derived_object_index WHERE id = ANY (v_ids));
  SELECT coalesce(jsonb_agg(jsonb_build_object('id', id, 'key', object_key)), '[]') INTO v_out
  FROM derived_object_index WHERE id = ANY (v_ids) AND status = 'purging';
  RETURN v_out;
END $$;

CREATE OR REPLACE FUNCTION public.store_retire_complete(p_sha256 text, p_ids jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
SET statement_timeout = '60s' AS $$
DECLARE v_ids uuid[]; n integer;
BEGIN
  PERFORM store__retire_run(p_sha256);
  SELECT array_agg(x::uuid) INTO v_ids FROM jsonb_array_elements_text(p_ids) x;
  UPDATE derived_object_index SET status = 'purged', purged_at = now()
  WHERE id = ANY (v_ids) AND status = 'purging'
    AND (object_kind IN ('series', 'series_manifest', 'series_seed_delta', 'series_repair_delta')
         OR metric_set_version_id = ANY (store__test_sets()));
  GET DIAGNOSTICS n = ROW_COUNT;
  UPDATE derived_generation_runs g SET status = 'purged', purged_at = now()
  WHERE g.metric_set_version_id = ANY (store__test_sets()) AND g.status = 'purging'
    AND NOT EXISTS (SELECT 1 FROM derived_object_index d WHERE d.generation_id = g.id AND d.status <> 'purged');
  RETURN jsonb_build_object('purged', n);
END $$;

-- 撤去で消える表の退避用。
CREATE OR REPLACE FUNCTION public.store_retire_tables() RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE t text; n bigint; v jsonb := '{}';
BEGIN
  FOREACH t IN ARRAY ARRAY['latest_derived_observations', 'latest_derived_observations_staging',
      'derived_generation_series_cas', 'series_write_leases', 'adr005_cache_key_leases', 'adr005_runtime_config',
      'monthly_new_core_backfill_requests', 'monthly_new_core_backfill_events', 'monthly_new_core_backfill_outbox',
      'monthly_new_core_series_repairs', 'request_release_links'] LOOP
    IF to_regclass('public.' || t) IS NOT NULL THEN
      EXECUTE format('SELECT count(*) FROM public.%I', t) INTO n;
      v := v || jsonb_build_object(t, n);
    END IF;
  END LOOP;
  RETURN v;
END $$;

SELECT public.store__apply_grants();

COMMIT;
NOTIFY pgrst, 'reload schema';
