-- ADR-006 K3: 単一の削除処理が使う RPC。計画は Python の純関数が作り、ここでは保護条件を再確認して遷移させる。

BEGIN;

CREATE TABLE public.storage_gc_runs (
  id uuid PRIMARY KEY,
  source text NOT NULL CHECK (source IN ('gc', 'cleanup')),
  started_at timestamptz NOT NULL,
  finished_at timestamptz,
  planned integer NOT NULL DEFAULT 0,
  purged integer NOT NULL DEFAULT 0,
  failed integer NOT NULL DEFAULT 0,
  skipped integer NOT NULL DEFAULT 0,
  purged_bytes bigint NOT NULL DEFAULT 0,
  detail jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX storage_gc_runs_started ON public.storage_gc_runs (started_at);
CREATE INDEX storage_objects_input_ref ON public.storage_objects ((meta->>'input_id')) WHERE meta ? 'input_id';

-- 整理した行の集計（無期限）。
CREATE TABLE public.storage_prune_log (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  pruned_at timestamptz NOT NULL,
  table_name text NOT NULL,
  bucket text NOT NULL,
  row_count bigint NOT NULL,
  total_bytes bigint NOT NULL DEFAULT 0
);

CREATE TABLE public.storage_audits (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  measured_at timestamptz NOT NULL,
  total_bytes bigint NOT NULL CHECK (total_bytes >= 0),
  indexed_bytes bigint NOT NULL CHECK (indexed_bytes >= 0),
  unindexed_bytes bigint NOT NULL CHECK (unindexed_bytes >= 0),
  object_count bigint NOT NULL,
  legacy_actual jsonb NOT NULL DEFAULT '{}'::jsonb,  -- 旧索引の記録と実測が違う行 {id: 実測バイト}
  summary jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX storage_audits_measured ON public.storage_audits (measured_at DESC);

-- 承認済みの一回限りの削除。
CREATE TABLE public.storage_cleanup_runs (
  manifest_sha256 text PRIMARY KEY CHECK (manifest_sha256 ~ '^[a-f0-9]{64}$'),
  run_id uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  scope text NOT NULL,
  approved_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz,
  params jsonb NOT NULL DEFAULT '{}'::jsonb,
  result jsonb NOT NULL DEFAULT '{}'::jsonb
);

-- 他領域の表の保持規則。表を追加する migration から行を足せる。
CREATE TABLE public.storage_retention_extra (
  table_name text PRIMARY KEY,
  columns text[] NOT NULL,          -- 時刻（または並び順）の列の候補。最初に見つかった列を使う
  partitions text[],
  days integer CHECK (days >= 1),
  keep integer CHECK (keep >= 1),
  CHECK ((days IS NULL) <> (keep IS NULL)),
  CHECK (keep IS NULL OR partitions IS NOT NULL)
);
INSERT INTO public.storage_retention_extra VALUES
  ('scheduled_slots', ARRAY['scheduled_at', 'slot_start_utc', 'scheduled_at_utc', 'starts_at', 'start_at',
                            'due_at', 'target_date', 'run_date', 'created_at', 'created_at_utc'], NULL, 1825, NULL),
  ('user_preferences_history', ARRAY['id', 'revision', 'created_at_utc', 'created_at', 'recorded_at', 'changed_at'],
   ARRAY['user_id'], NULL, 200);

-- ---------------------------------------------------------------- 参照
-- meta の参照キー。hard は子が生きている間、soft は入力の日の成果物が揃うまで（最長 92 日）保護する。
CREATE OR REPLACE FUNCTION public.store__meta_refs(p_meta jsonb, p_hard boolean) RETURNS text[]
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT coalesce(array_agg(DISTINCT v), '{}') FROM (
    SELECT p_meta->>k v FROM unnest(CASE WHEN p_hard THEN ARRAY['input_id', 'parent_id']
      ELSE ARRAY['price_store_id', 'index_store_id', 'price_store', 'index_store'] END) k
    WHERE jsonb_typeof(p_meta->k) = 'string'
    UNION ALL
    SELECT jsonb_array_elements_text(p_meta->(CASE WHEN p_hard THEN 'refs' ELSE 'soft_refs' END))
    WHERE jsonb_typeof(p_meta->(CASE WHEN p_hard THEN 'refs' ELSE 'soft_refs' END)) = 'array'
  ) s WHERE v ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$';
$$;

-- その入力の日の成果物が揃ったか（pipeline.regenerate.incomplete と同じ考え方）。
-- 訂正入力は同じ入力から作られた成果物を求める。保持期間の外にある成果物は求めない。
CREATE OR REPLACE FUNCTION public.store__day_complete(i public.storage_objects) RETURNS boolean
LANGUAGE plpgsql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
  v_today date := (now() AT TIME ZONE 'Asia/Tokyo')::date;
  v_strict boolean := jsonb_typeof(i.meta->'replaces') IS NOT DISTINCT FROM 'object';
  v_day date;
  v_snap boolean; v_bundle boolean;
BEGIN
  IF i.slot !~ '^\d{4}-\d{2}-\d{2}$' THEN RETURN false; END IF;
  v_day := i.slot::date;
  SELECT coalesce(bool_or(g.store_profile = 'snapshot_only'), false),
         coalesce(bool_or(g.store_profile = 'web_asof'), false)
    INTO v_snap, v_bundle
  FROM derived_generation_runs g
  WHERE g.trade_date = v_day AND g.status = 'committed'
    AND (g.input_id = i.id OR (NOT v_strict AND g.metric_set_version_id::text = i.meta->>'set_id'));
  IF NOT v_snap THEN RETURN false; END IF;
  -- 245 営業日 ≒ 365 暦日。これより古い日はバンドルが作られないことがある。
  IF NOT v_bundle AND v_day > v_today - 350 THEN RETURN false; END IF;
  IF v_day < (date_trunc('month', v_today) - interval '3 months')::date THEN RETURN true; END IF;
  RETURN (SELECT count(DISTINCT o.kind) FROM storage_objects o
          WHERE o.kind IN ('published_csv', 'published_xlsx') AND o.slot = i.slot AND o.status = 'committed'
            AND o.meta->>'input_id' = i.id::text) = 2;
END $$;

CREATE OR REPLACE FUNCTION public.store__marker(p_name text) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT EXISTS (SELECT 1 FROM storage_markers WHERE name = p_name);
$$;

CREATE OR REPLACE FUNCTION public.store_get_markers() RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT coalesce(jsonb_object_agg(name, jsonb_build_object('value', value, 'set_at', set_at)), '{}'::jsonb)
  FROM storage_markers;
$$;

CREATE OR REPLACE FUNCTION public.store_set_marker(p_name text, p_value jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  IF p_name NOT IN ('legacy_migration_complete', 'bundle_shrink') THEN
    PERFORM store__fail('unknown marker ' || coalesce(p_name, 'null'));
  END IF;
  IF p_value IS NULL OR jsonb_typeof(p_value) = 'null' THEN
    IF p_name = 'legacy_migration_complete' THEN PERFORM store__fail('migration marker cannot be cleared'); END IF;
    DELETE FROM storage_markers WHERE name = p_name;
  ELSIF p_name = 'legacy_migration_complete' THEN
    IF NOT EXISTS (SELECT 1 FROM storage_objects WHERE kind = 'price_store' AND status = 'committed')
       OR NOT EXISTS (SELECT 1 FROM storage_objects WHERE kind = 'monthly' AND status = 'committed') THEN
      PERFORM store__conflict('price_store and monthly must be committed before marking migration complete');
    END IF;
    INSERT INTO storage_markers (name, value) VALUES (p_name, p_value) ON CONFLICT (name) DO NOTHING;
  ELSE
    INSERT INTO storage_markers (name, value) VALUES (p_name, p_value)
    ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value, set_at = now();
  END IF;
  RETURN store_get_markers();
END $$;

-- ---------------------------------------------------------------- 一覧
-- 削除計画の入力。p_section: objects | generations | legacy
CREATE OR REPLACE FUNCTION public.store_gc_inventory(p_section text, p_after text, p_limit integer) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
SET statement_timeout = '60s' AS $$
DECLARE
  v_limit integer := least(greatest(coalesce(p_limit, 1000), 1), 10000);
  v_total bigint; v_rows jsonb;
BEGIN
  IF p_section = 'objects' THEN
    SELECT count(*) INTO v_total FROM storage_objects WHERE status <> 'purged';
    SELECT coalesce(jsonb_agg(j ORDER BY id), '[]') INTO v_rows FROM (
      SELECT o.id, jsonb_build_object('id', o.id, 'kind', o.kind, 'slot', o.slot, 'keys', jsonb_build_array(o.object_key),
        'size', o.size_bytes, 'status', o.status, 'created_at', o.created_at, 'committed_at', o.committed_at,
        'ended_at', coalesce(o.superseded_at, o.orphaned_at), 'purging_at', o.purging_at,
        'refs', to_jsonb(store__meta_refs(o.meta, true)), 'soft_refs', to_jsonb(store__meta_refs(o.meta, false)),
        'run_id', o.meta->>'run_id', 'legacy', o.adopted,
        'complete', CASE WHEN o.status = 'committed' AND cardinality(store__meta_refs(o.meta, false)) > 0
                         THEN store__day_complete(o) ELSE true END) j
      FROM storage_objects o
      WHERE o.status <> 'purged' AND (p_after IS NULL OR o.id > p_after::uuid)
      ORDER BY o.id LIMIT v_limit) s;
  ELSIF p_section = 'generations' THEN
    SELECT count(*) INTO v_total FROM derived_generation_runs WHERE status <> 'purged' AND store_profile IS NOT NULL;
    SELECT coalesce(jsonb_agg(j ORDER BY id), '[]') INTO v_rows FROM (
      SELECT g.id, jsonb_build_object('id', g.id, 'kind', g.store_profile, 'slot', g.trade_date,
        'group', g.metric_set_version_id, 'keys', x.keys, 'size', x.size, 'status', g.status,
        'created_at', g.created_at_utc, 'committed_at', coalesce(g.restored_at, g.committed_at_utc),
        'ended_at', coalesce(g.superseded_at, g.failed_at_utc), 'purging_at', g.purging_at,
        'refs', CASE WHEN g.input_id IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(g.input_id) END,
        'run_id', g.source_run_id, 'legacy', g.ledger_version = 1) j
      FROM derived_generation_runs g
      CROSS JOIN LATERAL (
        SELECT coalesce(jsonb_agg(o.object_key ORDER BY o.object_key), '[]') keys, coalesce(sum(o.size_bytes), 0) size
        FROM derived_object_index o
        WHERE o.generation_id = g.id AND o.status = g.status
          AND o.object_kind IN ('snapshot', 'snapshot_manifest', 'web_asof_bundle', 'web_asof_manifest')) x
      WHERE g.status <> 'purged' AND g.store_profile IS NOT NULL AND (p_after IS NULL OR g.id > p_after::uuid)
      ORDER BY g.id LIMIT v_limit) s;
  ELSIF p_section = 'legacy' THEN
    SELECT count(*) INTO v_total FROM store__legacy_rows() l WHERE l.status <> 'purged';
    SELECT coalesce(jsonb_agg(j ORDER BY k), '[]') INTO v_rows FROM (
      SELECT (l.tbl || ':' || l.id) COLLATE "C" k, jsonb_build_object('id', l.tbl || ':' || l.id, 'kind', l.tbl,
        'slot', coalesce(l.target_date::text, ''), 'keys', to_jsonb(l.keys), 'size', l.size_bytes,
        'status', l.status, 'created_at', l.created_at, 'legacy', true, 'blocked', l.blocked) j
      FROM store__legacy_rows() l
      WHERE l.status <> 'purged' AND (p_after IS NULL OR (l.tbl || ':' || l.id) COLLATE "C" > p_after)
      ORDER BY 1 LIMIT v_limit) s;
  ELSE
    PERFORM store__fail('unknown inventory section');
  END IF;
  RETURN jsonb_build_object('total', v_total, 'rows', v_rows);
END $$;

CREATE OR REPLACE FUNCTION public.store_gc_context(p_now timestamptz) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT jsonb_build_object(
    'pins', coalesce((SELECT jsonb_agg(DISTINCT object_id) FROM storage_pins WHERE until > p_now), '[]'),
    'running', store_running_runs(),
    'markers', store_get_markers(),
    'retired_sets', coalesce((SELECT jsonb_object_agg(s.id, greatest(s.created_at_utc,
        coalesce((SELECT a.updated_at_utc FROM active_metric_set a WHERE a.pointer_key = 'default'), s.created_at_utc)))
      FROM metric_set_versions s WHERE s.lifecycle_status = 'retired'), '{}'));
$$;

-- ---------------------------------------------------------------- 遷移
CREATE OR REPLACE FUNCTION public.store_gc_start(p_run_id uuid, p_now timestamptz, p_source text, p_planned integer)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  INSERT INTO storage_gc_runs (id, source, started_at, planned) VALUES (p_run_id, p_source, p_now, p_planned)
  ON CONFLICT (id) DO NOTHING;
  RETURN jsonb_build_object('id', p_run_id);
END $$;

CREATE OR REPLACE FUNCTION public.store_gc_finish(p_run_id uuid, p_now timestamptz, p_result jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  UPDATE storage_gc_runs SET finished_at = p_now,
    purged = coalesce((p_result->>'purged')::int, 0), failed = coalesce((p_result->>'failed')::int, 0),
    skipped = coalesce((p_result->>'skipped')::int, 0), purged_bytes = coalesce((p_result->>'bytes')::bigint, 0),
    detail = coalesce(p_result->'detail', '{}')
  WHERE id = p_run_id;
  IF NOT FOUND THEN PERFORM store__fail('unknown gc run'); END IF;
  RETURN jsonb_build_object('id', p_run_id);
END $$;

-- 期限を過ぎた pending を orphan にする。
CREATE OR REPLACE FUNCTION public.store_gc_expire_pending(p_before timestamptz, p_now timestamptz) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE n integer := 0; m integer := 0; r record;
BEGIN
  FOR r IN SELECT id, kind, slot FROM storage_objects WHERE status = 'pending' AND created_at <= p_before ORDER BY id LOOP
    PERFORM store__lock('obj:' || r.kind || ':' || r.slot);
    UPDATE storage_objects SET status = 'orphan', orphaned_at = p_now, failure_code = 'expired',
      failure_detail = 'pending expired' WHERE id = r.id AND status = 'pending';
    IF FOUND THEN n := n + 1; END IF;
  END LOOP;
  FOR r IN SELECT id, metric_set_version_id s, trade_date d, store_profile p FROM derived_generation_runs
           WHERE status = 'pending' AND created_at_utc <= p_before ORDER BY id LOOP
    PERFORM store__gen_lock(r.s, r.d, r.p);
    PERFORM 1 FROM derived_generation_runs WHERE id = r.id AND status = 'pending' FOR UPDATE;
    IF FOUND THEN
      UPDATE derived_object_index SET status = 'orphan', orphaned_at = p_now WHERE generation_id = r.id AND status = 'pending';
      UPDATE derived_generation_runs SET status = 'orphan', failed_at_utc = p_now, failure_code = 'expired',
        failure_detail = 'pending expired' WHERE id = r.id;
      m := m + 1;
    END IF;
  END LOOP;
  RETURN jsonb_build_object('objects', n, 'generations', m);
END $$;

CREATE OR REPLACE FUNCTION public.store__object_protection(o public.storage_objects, p_now timestamptz) RETURNS text
LANGUAGE plpgsql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  IF EXISTS (SELECT 1 FROM storage_pins WHERE object_id = o.id AND until > p_now) THEN RETURN 'pinned'; END IF;
  IF o.status = 'committed' AND o.kind IN ('price_store', 'index_store', 'delisted_list', 'event_cache') THEN
    RETURN 'current';
  END IF;
  IF o.status = 'committed' AND o.kind = 'monthly' AND o.id IN (
      SELECT id FROM storage_objects WHERE kind = 'monthly' AND status = 'committed' ORDER BY slot DESC LIMIT 2) THEN
    RETURN 'latest';
  END IF;
  IF EXISTS (SELECT 1 FROM derived_generation_runs g WHERE g.input_id = o.id
             AND g.status IN ('pending', 'committed', 'superseded')) THEN RETURN 'referenced'; END IF;
  IF EXISTS (SELECT 1 FROM storage_objects c WHERE c.meta ? 'input_id' AND c.meta->>'input_id' = o.id::text
             AND c.status IN ('pending', 'committed', 'superseded'))
     OR EXISTS (SELECT 1 FROM storage_objects c WHERE (c.meta ? 'parent_id' OR c.meta ? 'refs')
             AND c.status IN ('pending', 'committed', 'superseded')
             AND o.id::text = ANY (store__meta_refs(c.meta, true))) THEN
    RETURN 'referenced';
  END IF;
  IF EXISTS (SELECT 1 FROM storage_objects c WHERE c.status = 'committed'
             AND c.committed_at > p_now - interval '92 days'
             AND o.id::text = ANY (store__meta_refs(c.meta, false))
             AND NOT store__day_complete(c)) THEN
    RETURN 'in_use';
  END IF;
  IF EXISTS (SELECT 1 FROM runs r WHERE r.status = 'running' AND r.started_at_utc > p_now - interval '48 hours'
             AND (r.id::text = o.meta->>'run_id'
                  OR (o.kind = 'run_artifact' AND split_part(o.slot, '/', 1) IN (
                    r.id::text, r.github_run_id::text,
                    regexp_replace(r.workflow, '\.yml$', '') || '-' || r.github_run_id || '-' || r.run_attempt)))) THEN
    RETURN 'running';
  END IF;
  RETURN NULL;
END $$;

-- 生存中の別の行が同じキーを指しているか。
CREATE OR REPLACE FUNCTION public.store__key_shared(p_keys text[], p_self text) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT EXISTS (SELECT 1 FROM storage_objects o WHERE o.object_key = ANY (p_keys) AND o.status <> 'purged'
                 AND o.id::text <> p_self)
      OR EXISTS (SELECT 1 FROM derived_object_index d WHERE d.object_key = ANY (p_keys)
                 AND d.status NOT IN ('purged', 'purging') AND coalesce(d.generation_id::text, d.id::text) <> p_self);
$$;

-- p_items: [{"section": "objects|generations|legacy", "id": "...", "status": 計画時の状態}]
-- 戻り値: {"claimed": [{"section","id","keys"}], "skipped": [{"id","reason"}]}
CREATE OR REPLACE FUNCTION public.store_gc_claim(p_run_id uuid, p_now timestamptz, p_items jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
SET statement_timeout = '60s' AS $$
DECLARE
  e jsonb; v_sec text; v_id text; v_want text; v_reason text; v_keys text[];
  o storage_objects; g derived_generation_runs; l record;
  v_claimed jsonb := '[]'; v_skipped jsonb := '[]';
  v_source text; v_tbl text; v_pk text;
BEGIN
  SELECT source INTO v_source FROM storage_gc_runs WHERE id = p_run_id;
  IF NOT FOUND THEN PERFORM store__fail('unknown gc run'); END IF;
  IF jsonb_array_length(p_items) > 1000 THEN PERFORM store__fail('at most 1000 items per claim'); END IF;
  PERFORM store__lock('gc');

  FOR e IN SELECT * FROM jsonb_array_elements(p_items) LOOP
    v_sec := e->>'section'; v_id := e->>'id'; v_want := e->>'status'; v_reason := NULL; v_keys := '{}';
    IF v_sec = 'objects' THEN
      SELECT * INTO o FROM storage_objects WHERE id = v_id::uuid;
      IF NOT FOUND THEN v_reason := 'missing';
      ELSE
        PERFORM store__lock('obj:' || o.kind || ':' || o.slot);
        SELECT * INTO o FROM storage_objects WHERE id = v_id::uuid FOR UPDATE;
        v_keys := ARRAY[o.object_key::text];
        IF o.status = 'purging' THEN NULL;
        ELSIF o.status <> v_want OR o.status NOT IN ('committed', 'superseded', 'orphan') THEN v_reason := 'changed';
        ELSE
          v_reason := store__object_protection(o, p_now);
          IF v_reason IS NULL AND o.adopted AND EXISTS (
              SELECT 1 FROM store__legacy_rows() x WHERE x.status = 'legacy' AND x.keys && v_keys) THEN
            v_reason := 'shared_key';
          END IF;
          IF v_reason IS NULL THEN
            UPDATE storage_objects SET status = 'purging', purging_at = p_now, purge_run_id = p_run_id WHERE id = o.id;
          END IF;
        END IF;
      END IF;
    ELSIF v_sec = 'generations' THEN
      SELECT * INTO g FROM derived_generation_runs WHERE id = v_id::uuid AND store_profile IS NOT NULL;
      IF NOT FOUND THEN v_reason := 'missing';
      ELSE
        PERFORM store__gen_lock(g.metric_set_version_id, g.trade_date, g.store_profile);
        SELECT * INTO g FROM derived_generation_runs WHERE id = v_id::uuid FOR UPDATE;
        IF g.status <> 'purging' THEN
          IF g.status <> v_want OR g.status NOT IN ('committed', 'superseded', 'orphan') THEN v_reason := 'changed';
          ELSIF EXISTS (SELECT 1 FROM storage_pins WHERE object_id = g.id AND until > p_now) THEN v_reason := 'pinned';
          ELSIF EXISTS (SELECT 1 FROM runs r WHERE r.id = g.source_run_id AND r.status = 'running'
                        AND r.started_at_utc > p_now - interval '48 hours') THEN v_reason := 'running';
          ELSIF g.ledger_version = 1 AND g.store_profile = 'snapshot_only' AND v_source = 'gc'
                AND NOT store__marker('legacy_migration_complete') THEN v_reason := 'legacy_gate';
          ELSE
            SELECT coalesce(array_agg(object_key), '{}') INTO v_keys FROM derived_object_index
            WHERE generation_id = g.id AND status = g.status
              AND object_kind IN ('snapshot', 'snapshot_manifest', 'web_asof_bundle', 'web_asof_manifest');
            IF store__key_shared(v_keys, g.id::text) THEN v_reason := 'shared_key';
            ELSE
              UPDATE derived_object_index SET status = 'purging', purging_at = p_now, purge_run_id = p_run_id
              WHERE generation_id = g.id AND status = g.status
                AND object_kind IN ('snapshot', 'snapshot_manifest', 'web_asof_bundle', 'web_asof_manifest');
              UPDATE derived_generation_runs SET status = 'purging', purging_at = p_now, purge_run_id = p_run_id
              WHERE id = g.id;
            END IF;
          END IF;
        END IF;
        IF v_reason IS NULL THEN
          SELECT coalesce(array_agg(object_key ORDER BY object_key), '{}') INTO v_keys FROM derived_object_index
          WHERE generation_id = g.id AND status = 'purging'
            AND object_kind IN ('snapshot', 'snapshot_manifest', 'web_asof_bundle', 'web_asof_manifest');
        END IF;
      END IF;
    ELSIF v_sec = 'legacy' THEN
      SELECT * INTO l FROM store__legacy_rows() x WHERE x.tbl || ':' || x.id = v_id;
      IF NOT FOUND THEN v_reason := 'missing';
      ELSIF l.status = 'purged' THEN v_reason := 'changed';
      ELSIF l.status = 'legacy' AND v_source = 'gc' AND NOT store__marker('legacy_migration_complete') THEN
        v_reason := 'legacy_gate';
      ELSIF l.status = 'legacy' AND v_source = 'gc' AND l.tbl NOT IN ('artifact_index', 'publish_status') THEN
        v_reason := 'cleanup_only';
      ELSIF store__key_shared(l.keys, '') THEN v_reason := 'shared_key';
      ELSE
        v_tbl := l.tbl; v_pk := CASE WHEN l.tbl = 'cache_pointers' THEN 'cache_key' ELSE 'id' END;
        IF l.status = 'legacy' THEN
          EXECUTE format('UPDATE public.%I SET purge_state = ''purging'', purging_at = $1, purge_run_id = $2 WHERE %I::text = $3',
                         v_tbl, v_pk) USING p_now, p_run_id, l.id;
        END IF;
        -- まだ消さない別の旧行が指すキーは残す。
        SELECT coalesce(array_agg(k), '{}') INTO v_keys FROM unnest(l.keys) k
        WHERE NOT EXISTS (SELECT 1 FROM store__legacy_rows() x WHERE x.status = 'legacy' AND k = ANY (x.keys));
      END IF;
    ELSE
      PERFORM store__fail('unknown section');
    END IF;
    IF v_reason IS NULL THEN
      v_claimed := v_claimed || jsonb_build_array(jsonb_build_object('section', v_sec, 'id', v_id, 'keys', to_jsonb(v_keys)));
    ELSE
      v_skipped := v_skipped || jsonb_build_array(jsonb_build_object('section', v_sec, 'id', v_id, 'reason', v_reason));
    END IF;
  END LOOP;
  RETURN jsonb_build_object('claimed', v_claimed, 'skipped', v_skipped);
END $$;

CREATE OR REPLACE FUNCTION public.store_gc_complete(p_now timestamptz, p_items jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE e jsonb; n integer := 0; c integer; v_tbl text; v_id text;
BEGIN
  FOR e IN SELECT * FROM jsonb_array_elements(p_items) LOOP
    c := 0;
    CASE e->>'section'
    WHEN 'objects' THEN
      UPDATE storage_objects SET status = 'purged', purged_at = p_now WHERE id = (e->>'id')::uuid AND status = 'purging';
      GET DIAGNOSTICS c = ROW_COUNT;
    WHEN 'generations' THEN
      UPDATE derived_object_index SET status = 'purged', purged_at = p_now
      WHERE generation_id = (e->>'id')::uuid AND status = 'purging'
        AND object_kind IN ('snapshot', 'snapshot_manifest', 'web_asof_bundle', 'web_asof_manifest');
      UPDATE derived_generation_runs SET status = 'purged', purged_at = p_now
      WHERE id = (e->>'id')::uuid AND status = 'purging';
      GET DIAGNOSTICS c = ROW_COUNT;
    WHEN 'legacy' THEN
      v_tbl := split_part(e->>'id', ':', 1);
      v_id := substr(e->>'id', length(v_tbl) + 2);
      IF v_tbl NOT IN ('artifact_index', 'cache_index', 'cache_pointers', 'monthly_snapshots', 'publish_status') THEN
        PERFORM store__fail('unknown legacy table');
      END IF;
      EXECUTE format('UPDATE public.%I SET purge_state = ''purged'', purged_at = $1 WHERE %I::text = $2 AND purge_state = ''purging''',
                     v_tbl, CASE WHEN v_tbl = 'cache_pointers' THEN 'cache_key' ELSE 'id' END) USING p_now, v_id;
      GET DIAGNOSTICS c = ROW_COUNT;
    ELSE PERFORM store__fail('unknown section');
    END CASE;
    n := n + c;
  END LOOP;
  RETURN jsonb_build_object('purged', n);
END $$;

-- ---------------------------------------------------------------- 行の整理と DB 保持
-- 子を持つ行を除く条件を外部キーから組み立てる（後から追加された表にも効く）。
CREATE OR REPLACE FUNCTION public.store__no_children(p_table regclass, p_alias text) RETURNS text
LANGUAGE sql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT coalesce(string_agg(format(' AND NOT EXISTS (SELECT 1 FROM %s ch WHERE ch.%I = %s.%I)',
           c.conrelid::regclass, a.attname, p_alias, pa.attname), ''), '')
  FROM pg_constraint c
  JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
  JOIN pg_attribute pa ON pa.attrelid = c.confrelid AND pa.attnum = c.confkey[1]
  WHERE c.contype = 'f' AND c.confrelid = p_table;
$$;

-- p_rules: {"download_grants": 400, "runs": 1826, ...} 下限は DB 側でも守る（延ばすことだけできる）。
CREATE OR REPLACE FUNCTION public.store_prune(p_now timestamptz, p_rules jsonb, p_limit integer DEFAULT 20000)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
SET statement_timeout = '120s' AS $$
DECLARE
  v_out jsonb := '{}';
  v_cut timestamptz := p_now - interval '90 days';
  v_limit integer := least(greatest(coalesce(p_limit, 20000), 1), 50000);
  n bigint; t text; v_days integer; r record; v_cond text; v_ids uuid[]; v_col text; v_part text;
BEGIN
  PERFORM store__lock('gc');
  PERFORM set_config('stockradar.delete_guard', 'prune', true);
  PERFORM set_config('stockradar.prune_now', p_now::text, true);

  DELETE FROM storage_pins WHERE until <= p_now;
  GET DIAGNOSTICS n = ROW_COUNT; v_out := v_out || jsonb_build_object('storage_pins', n);

  -- ミラー記録は親と一緒に消す。
  DELETE FROM mirror_deliveries m USING storage_objects o
  WHERE m.object_id = o.id AND o.status = 'purged' AND o.purged_at <= v_cut;
  EXECUTE 'SELECT coalesce(array_agg(id), ''{}'') FROM (SELECT o.id FROM public.storage_objects o WHERE o.status = ''purged'' AND o.purged_at <= $1'
    || store__no_children('public.storage_objects', 'o') || ' LIMIT ' || v_limit || ') s' INTO v_ids USING v_cut;
  WITH d AS (DELETE FROM storage_objects o WHERE o.id = ANY (v_ids) RETURNING o.kind, o.purge_run_id, o.size_bytes),
  a AS (INSERT INTO storage_prune_log (pruned_at, table_name, bucket, row_count, total_bytes)
        SELECT p_now, 'storage_objects', kind || ':' || coalesce(purge_run_id::text, 'legacy'), count(*), sum(size_bytes)
        FROM d GROUP BY 3 RETURNING row_count)
  SELECT coalesce(sum(row_count), 0) INTO n FROM a;
  v_out := v_out || jsonb_build_object('storage_objects', n);

  WITH d AS (DELETE FROM derived_object_index WHERE id IN (
               SELECT id FROM derived_object_index WHERE status = 'purged' AND purged_at <= v_cut LIMIT v_limit)
             RETURNING object_kind, purge_run_id, size_bytes),
  a AS (INSERT INTO storage_prune_log (pruned_at, table_name, bucket, row_count, total_bytes)
        SELECT p_now, 'derived_object_index', object_kind || ':' || coalesce(purge_run_id::text, 'legacy'),
               count(*), coalesce(sum(size_bytes), 0) FROM d GROUP BY 3 RETURNING row_count)
  SELECT coalesce(sum(row_count), 0) INTO n FROM a;
  v_out := v_out || jsonb_build_object('derived_object_index', n);

  FOREACH t IN ARRAY ARRAY['artifact_index', 'cache_index', 'cache_pointers', 'publish_status', 'monthly_snapshots'] LOOP
    EXECUTE format($q$WITH d AS (DELETE FROM public.%1$I x WHERE x.purge_state = 'purged' AND x.purged_at <= $1 %2$s
                     RETURNING x.purge_run_id),
                   a AS (INSERT INTO public.storage_prune_log (pruned_at, table_name, bucket, row_count)
                     SELECT $2, %1$L, coalesce(purge_run_id::text, 'legacy'), count(*) FROM d GROUP BY 3 RETURNING row_count)
                   SELECT coalesce(sum(row_count), 0) FROM a$q$, t, store__no_children(('public.' || t)::regclass, 'x'))
      INTO n USING v_cut, p_now;
    v_out := v_out || jsonb_build_object(t, n);
  END LOOP;

  -- download_grants: 月・結果・操作ごとの集計を残す。
  v_days := greatest(coalesce((p_rules->>'download_grants')::int, 400), 400);
  WITH d AS (DELETE FROM download_grants WHERE id IN (
               SELECT id FROM download_grants WHERE created_at_utc <= p_now - make_interval(days => v_days) LIMIT v_limit)
             RETURNING created_at_utc, operation, mint_result),
  a AS (INSERT INTO storage_prune_log (pruned_at, table_name, bucket, row_count)
        SELECT p_now, 'download_grants', to_char(created_at_utc AT TIME ZONE 'UTC', 'YYYY-MM') || ':' || operation || ':' || mint_result,
               count(*) FROM d GROUP BY 3 RETURNING row_count)
  SELECT coalesce(sum(row_count), 0) INTO n FROM a;
  v_out := v_out || jsonb_build_object('download_grants', n);

  -- 世代と実行の記録（5 年、子が残る間は保護）。
  FOR r IN SELECT * FROM (VALUES
      ('derived_generation_runs', 'created_at_utc', 1825, ' AND x.status IN (''purged'', ''orphan'')'),
      ('runs', 'started_at_utc', 1825, ' AND x.status NOT IN (''running'', ''pending'')'),
      ('storage_gc_runs', 'started_at', 1825, ''),
      ('storage_audits', 'measured_at', 1825, '')) v(tbl, col, floor_days, cond) LOOP
    v_days := greatest(coalesce((p_rules->>r.tbl)::int, r.floor_days), r.floor_days);
    EXECUTE format($q$WITH d AS (DELETE FROM public.%1$I x WHERE x.%2$I <= $1 %3$s %4$s RETURNING x.%2$I ts),
                   a AS (INSERT INTO public.storage_prune_log (pruned_at, table_name, bucket, row_count)
                     SELECT $2, %1$L, to_char(ts AT TIME ZONE 'UTC', 'YYYY-MM'), count(*) FROM d GROUP BY 3 RETURNING row_count)
                   SELECT coalesce(sum(row_count), 0) FROM a$q$,
                   r.tbl, r.col, r.cond, store__no_children(('public.' || r.tbl)::regclass, 'x'))
      INTO n USING p_now - make_interval(days => v_days), p_now;
    v_out := v_out || jsonb_build_object(r.tbl, n);
  END LOOP;

  -- 他領域の表。storage_retention_extra に登録され、表と列が存在する場合だけ適用する。
  FOR r IN SELECT * FROM storage_retention_extra ORDER BY table_name LOOP
    t := r.table_name;
    IF to_regclass(format('public.%I', t)) IS NULL THEN
      v_out := v_out || jsonb_build_object(t, 'absent'); CONTINUE;
    END IF;
    SELECT c INTO v_col FROM unnest(r.columns) WITH ORDINALITY u(c, i)
    WHERE EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = to_regclass(format('public.%I', t))
                  AND a.attname = c AND a.attnum > 0 AND NOT a.attisdropped) ORDER BY i LIMIT 1;
    v_part := NULL;
    IF r.keep IS NOT NULL THEN
      SELECT c INTO v_part FROM unnest(r.partitions) WITH ORDINALITY u(c, i)
      WHERE EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = to_regclass(format('public.%I', t))
                    AND a.attname = c AND a.attnum > 0 AND NOT a.attisdropped) ORDER BY i LIMIT 1;
    END IF;
    IF v_col IS NULL OR (r.keep IS NOT NULL AND v_part IS NULL) THEN
      v_out := v_out || jsonb_build_object(t, 'column_missing'); CONTINUE;
    END IF;
    v_cond := store__no_children(to_regclass(format('public.%I', t)), 'x');
    BEGIN
      IF r.keep IS NOT NULL THEN
        EXECUTE format('DELETE FROM public.%1$I x WHERE x.ctid IN (SELECT ctid FROM (SELECT ctid, row_number() OVER (PARTITION BY %2$I ORDER BY %3$I DESC) rn FROM public.%1$I) s WHERE rn > $1) %4$s',
                       t, v_part, v_col, v_cond) USING greatest(coalesce((p_rules->>t)::int, r.keep), r.keep);
      ELSE
        EXECUTE format('DELETE FROM public.%1$I x WHERE x.%2$I::timestamptz <= $1 %3$s', t, v_col, v_cond)
          USING p_now - make_interval(days => greatest(coalesce((p_rules->>t)::int, r.days), r.days));
      END IF;
      GET DIAGNOSTICS n = ROW_COUNT;
    EXCEPTION WHEN OTHERS THEN
      v_out := v_out || jsonb_build_object(t, 'error: ' || left(SQLERRM, 200)); CONTINUE;
    END;
    IF n > 0 THEN
      INSERT INTO storage_prune_log (pruned_at, table_name, bucket, row_count) VALUES (p_now, t, 'retention', n);
    END IF;
    v_out := v_out || jsonb_build_object(t, n);
  END LOOP;

  PERFORM set_config('stockradar.delete_guard', '', true);
  RETURN v_out;
END $$;

SELECT public.store__secure_table(t) FROM unnest(ARRAY[
  'storage_gc_runs', 'storage_prune_log', 'storage_audits', 'storage_cleanup_runs', 'storage_retention_extra']) t;
SELECT public.store__protect('storage_prune_log', 'never');
SELECT public.store__apply_grants();

COMMIT;
