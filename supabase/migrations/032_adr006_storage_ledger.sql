-- ADR-006 K3: 非派生の保存物を 1 つの台帳で管理する。
-- 状態: pending -> committed | orphan, committed -> superseded | purging,
--       superseded -> purging (| committed: 派生の復元のみ), orphan -> purging, purging -> purged

BEGIN;

-- ---------------------------------------------------------------- 共通の遷移規則と削除禁止
CREATE OR REPLACE FUNCTION public.store__transition_ok(p_from text, p_to text, p_allow_restore boolean)
RETURNS boolean LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT CASE p_from
    WHEN 'pending' THEN p_to IN ('committed', 'orphan')
    WHEN 'committed' THEN p_to IN ('superseded', 'purging')
    WHEN 'superseded' THEN p_to = 'purging' OR (p_allow_restore AND p_to = 'committed')
    WHEN 'orphan' THEN p_to = 'purging'
    WHEN 'purging' THEN p_to = 'purged'
    ELSE false END;
$$;

-- 削除は整理 RPC（または撤去スクリプト）がトランザクション内で許可した場合だけ通す。
CREATE OR REPLACE FUNCTION public.store__guard_delete() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
  v_mode text := coalesce(current_setting('stockradar.delete_guard', true), '');
  v_row jsonb;
  v_now timestamptz;
BEGIN
  IF v_mode = 'retire' THEN RETURN OLD; END IF;
  IF v_mode <> 'prune' THEN
    RAISE EXCEPTION USING ERRCODE = 'SR403', MESSAGE = 'direct DELETE is forbidden on ' || TG_TABLE_NAME;
  END IF;
  v_row := to_jsonb(OLD);
  v_now := coalesce(nullif(current_setting('stockradar.prune_now', true), '')::timestamptz, now());
  IF TG_ARGV[0] = 'purged' THEN
    IF coalesce(v_row->>'purge_state', v_row->>'status') IS DISTINCT FROM 'purged'
       OR (v_row->>'purged_at') IS NULL
       OR (v_row->>'purged_at')::timestamptz > v_now - interval '90 days' THEN
      RAISE EXCEPTION USING ERRCODE = 'SR403',
        MESSAGE = 'only rows purged more than 90 days ago can be deleted from ' || TG_TABLE_NAME;
    END IF;
  END IF;
  RETURN OLD;
END $$;

CREATE OR REPLACE FUNCTION public.store__guard_truncate() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  RAISE EXCEPTION USING ERRCODE = 'SR403', MESSAGE = 'TRUNCATE is forbidden on ' || TG_TABLE_NAME;
END $$;

CREATE OR REPLACE FUNCTION public.store__protect(p_table text, p_rule text) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  EXECUTE format('CREATE TRIGGER store_guard_delete BEFORE DELETE ON public.%I FOR EACH ROW EXECUTE FUNCTION public.store__guard_delete(%L)', p_table, p_rule);
  EXECUTE format('CREATE TRIGGER store_guard_truncate BEFORE TRUNCATE ON public.%I FOR EACH STATEMENT EXECUTE FUNCTION public.store__guard_truncate()', p_table);
END $$;

-- ---------------------------------------------------------------- 台帳
CREATE TABLE public.storage_kinds (
  kind text PRIMARY KEY,
  prefix text NOT NULL UNIQUE CHECK (prefix ~ '^[a-z0-9-]+/([a-z0-9-]+/)*$')
);
INSERT INTO public.storage_kinds (kind, prefix) VALUES
  ('price_store', 'cache/ohlc-store-v3/'),
  ('index_store', 'cache/index-store-v2/'),
  ('daily_input', 'derived-inputs/daily/'),
  ('quality', 'quality/daily/'),
  ('history_quality', 'quality/history/'),
  ('universe_daily', 'cache/universe-daily/'),
  ('delisted_list', 'cache/delisted/'),
  ('event_cache', 'cache/events/'),
  ('monthly', 'monthly/'),
  ('monthly_candidate', 'monthly-candidates/'),
  ('published_csv', 'published/csv/'),
  ('published_xlsx', 'published/xlsx/'),
  ('archive', 'archive/originals/'),
  ('legacy_input', 'derived-inputs/snapshots/'),
  ('run_artifact', 'runs/');

CREATE TABLE public.storage_objects (
  id uuid PRIMARY KEY,
  kind text NOT NULL REFERENCES public.storage_kinds(kind) ON DELETE RESTRICT,
  slot text COLLATE "C" NOT NULL CHECK (slot <> '' AND slot NOT LIKE '/%' AND position('..' in slot) = 0),
  object_key text COLLATE "C" NOT NULL UNIQUE,
  sha256 text NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
  size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
  status text NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'committed', 'superseded', 'orphan', 'purging', 'purged')),
  meta jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(meta) = 'object'),
  expected_sha256 text,
  idempotency_key text CHECK (idempotency_key IS NULL OR idempotency_key <> ''),
  adopted boolean NOT NULL DEFAULT false,
  superseded_by uuid,
  failure_code text,
  failure_detail text CHECK (failure_detail IS NULL OR length(failure_detail) <= 1000),
  created_at timestamptz NOT NULL DEFAULT now(),
  committed_at timestamptz,
  superseded_at timestamptz,
  orphaned_at timestamptz,
  purging_at timestamptz,
  purged_at timestamptz,
  purge_run_id uuid,
  CONSTRAINT storage_objects_ts CHECK (
    (status <> 'committed' OR committed_at IS NOT NULL)
    AND (status <> 'superseded' OR (committed_at IS NOT NULL AND superseded_at IS NOT NULL))
    AND (status <> 'orphan' OR (orphaned_at IS NOT NULL AND failure_code IS NOT NULL))
    AND (status NOT IN ('purging', 'purged') OR (purging_at IS NOT NULL AND purge_run_id IS NOT NULL))
    AND (status <> 'purged' OR purged_at IS NOT NULL)
  )
);
CREATE UNIQUE INDEX storage_objects_one_committed ON public.storage_objects (kind, slot) WHERE status = 'committed';
-- 失敗した試行のキーは再利用できる。
CREATE UNIQUE INDEX storage_objects_idem ON public.storage_objects (idempotency_key)
  WHERE idempotency_key IS NOT NULL AND status IN ('pending', 'committed', 'superseded');
CREATE INDEX storage_objects_gc ON public.storage_objects (status, created_at) WHERE status <> 'committed';

CREATE OR REPLACE FUNCTION public.store__objects_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE v_prefix text;
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'pending' THEN PERFORM store__fail('storage_objects insert must be pending'); END IF;
    SELECT prefix INTO v_prefix FROM storage_kinds WHERE kind = NEW.kind;
    IF v_prefix IS NULL OR left(NEW.object_key, length(v_prefix)) <> v_prefix OR position('..' in NEW.object_key) > 0 THEN
      PERFORM store__fail('object key outside registered prefix for ' || NEW.kind);
    END IF;
    RETURN NEW;
  END IF;
  IF (NEW.id, NEW.kind, NEW.slot, NEW.object_key, NEW.sha256, NEW.size_bytes, NEW.meta, NEW.created_at,
      NEW.expected_sha256, NEW.idempotency_key)
     IS DISTINCT FROM
     (OLD.id, OLD.kind, OLD.slot, OLD.object_key, OLD.sha256, OLD.size_bytes, OLD.meta, OLD.created_at,
      OLD.expected_sha256, OLD.idempotency_key) THEN
    PERFORM store__fail('storage_objects content is immutable');
  END IF;
  IF NEW.status <> OLD.status AND NOT store__transition_ok(OLD.status, NEW.status, false) THEN
    PERFORM store__fail(format('illegal transition %s -> %s', OLD.status, NEW.status));
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER storage_objects_guard BEFORE INSERT OR UPDATE ON public.storage_objects
  FOR EACH ROW EXECUTE FUNCTION public.store__objects_guard();

-- ---------------------------------------------------------------- 保全指定
CREATE TABLE public.storage_pins (
  object_id uuid NOT NULL,  -- storage_objects.id または derived_generation_runs.id（RPC で検査）
  holder text NOT NULL CHECK (holder <> ''),
  until timestamptz NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (object_id, holder)
);
CREATE INDEX storage_pins_holder ON public.storage_pins (holder);

-- ---------------------------------------------------------------- ミラー配布
CREATE TABLE public.mirror_deliveries (
  object_id uuid NOT NULL REFERENCES public.storage_objects(id) ON DELETE RESTRICT,
  target text NOT NULL CHECK (target <> ''),
  ok boolean NOT NULL,
  detail text NOT NULL DEFAULT '',
  attempts integer NOT NULL DEFAULT 1,
  first_attempt_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  delivered_at timestamptz,
  PRIMARY KEY (object_id, target)
);
CREATE INDEX mirror_deliveries_failed ON public.mirror_deliveries (updated_at) WHERE NOT ok;

-- ---------------------------------------------------------------- 制御用の記録
CREATE TABLE public.storage_markers (
  name text PRIMARY KEY,
  value jsonb NOT NULL DEFAULT '{}'::jsonb,
  set_at timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------- RPC
CREATE OR REPLACE FUNCTION public.store__object_json(o public.storage_objects) RETURNS jsonb
LANGUAGE sql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT jsonb_build_object('id', o.id, 'kind', o.kind, 'slot', o.slot, 'key', o.object_key,
    'sha256', o.sha256, 'size', o.size_bytes, 'status', o.status, 'meta', o.meta,
    'created_at', o.created_at, 'committed_at', o.committed_at);
$$;

-- rules.check_put と同じ判定。
CREATE OR REPLACE FUNCTION public.store__check_put(p_current text, p_new text, p_expected text) RETURNS text
LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  IF p_current IS NOT NULL AND p_current = p_new THEN RETURN 'noop'; END IF;
  IF p_expected IS NULL THEN
    IF p_current IS NOT NULL THEN PERFORM store__conflict('slot already committed with different content'); END IF;
    RETURN 'create';
  END IF;
  IF p_current IS DISTINCT FROM p_expected THEN PERFORM store__conflict('expected digest mismatch'); END IF;
  RETURN 'replace';
END $$;

CREATE OR REPLACE FUNCTION public.store_get_object(p_kind text, p_slot text) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT store__object_json(o) FROM storage_objects o
  WHERE o.kind = p_kind AND o.slot = p_slot AND o.status = 'committed';
$$;

CREATE OR REPLACE FUNCTION public.store_get_object_by_id(p_id uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT store__object_json(o) FROM storage_objects o WHERE o.id = p_id;
$$;

CREATE OR REPLACE FUNCTION public.store_list_objects(
  p_kind text, p_start text, p_end text, p_after text, p_limit integer
) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  WITH f AS NOT MATERIALIZED (
    SELECT o.* FROM storage_objects o
    WHERE o.kind = p_kind AND o.status = 'committed'
      AND (p_start IS NULL OR o.slot >= p_start) AND (p_end IS NULL OR o.slot <= p_end)
  ), page AS (
    SELECT f.* FROM f WHERE p_after IS NULL OR f.slot > p_after
    ORDER BY f.slot LIMIT least(greatest(coalesce(p_limit, 500), 1), 5000)
  )
  SELECT jsonb_build_object(
    'total', (SELECT count(*) FROM f),
    'rows', coalesce((SELECT jsonb_agg(store__object_json(page::storage_objects) ORDER BY page.slot) FROM page), '[]'::jsonb));
$$;

CREATE OR REPLACE FUNCTION public.store_begin_object(
  p_id uuid, p_kind text, p_slot text, p_key text, p_sha256 text, p_size bigint,
  p_meta jsonb, p_expected text, p_idempotency_key text, p_adopt boolean DEFAULT false
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
  v public.storage_objects;
  cur public.storage_objects;
BEGIN
  IF NOT EXISTS (SELECT 1 FROM storage_kinds WHERE kind = p_kind) THEN
    PERFORM store__fail('unregistered storage kind: ' || coalesce(p_kind, 'null'));
  END IF;
  IF p_idempotency_key IS NOT NULL THEN PERFORM store__lock('idem:' || p_idempotency_key); END IF;
  PERFORM store__lock('obj:' || p_kind || ':' || p_slot);

  -- 同じ要求の再送
  SELECT * INTO v FROM storage_objects WHERE id = p_id;
  IF FOUND THEN
    IF (v.kind, v.slot, v.sha256) IS DISTINCT FROM (p_kind, p_slot, p_sha256) THEN
      PERFORM store__conflict('object id reused');
    END IF;
    RETURN jsonb_build_object('action', CASE WHEN v.status = 'pending' THEN 'write' ELSE 'existing' END,
                              'object', store__object_json(v));
  END IF;

  IF p_idempotency_key IS NOT NULL THEN
    SELECT * INTO v FROM storage_objects
    WHERE idempotency_key = p_idempotency_key AND status IN ('pending', 'committed', 'superseded') FOR UPDATE;
    IF FOUND THEN
      IF (v.kind, v.slot) IS DISTINCT FROM (p_kind, p_slot) THEN
        PERFORM store__conflict('idempotency key reused for another slot');
      END IF;
      IF v.status <> 'pending' THEN
        RETURN jsonb_build_object('action', 'existing', 'object', store__object_json(v));
      END IF;
      IF v.sha256 = p_sha256 AND v.expected_sha256 IS NOT DISTINCT FROM p_expected THEN
        RETURN jsonb_build_object('action', 'write', 'object', store__object_json(v));
      END IF;
      -- 中断した前回の試行を閉じ、新しい内容でやり直す。
      UPDATE storage_objects SET status = 'orphan', orphaned_at = now(),
        failure_code = 'abandoned', failure_detail = 'replaced by retry with same idempotency key'
      WHERE id = v.id;
    END IF;
  END IF;

  SELECT * INTO cur FROM storage_objects WHERE kind = p_kind AND slot = p_slot AND status = 'committed';
  IF store__check_put(cur.sha256, p_sha256, p_expected) = 'noop' THEN
    RETURN jsonb_build_object('action', 'existing', 'object', store__object_json(cur));
  END IF;

  IF EXISTS (SELECT 1 FROM storage_objects WHERE object_key = p_key) THEN
    PERFORM store__conflict('object key already registered: ' || p_key);
  END IF;
  IF p_adopt AND EXISTS (SELECT 1 FROM derived_object_index WHERE object_key = p_key) THEN
    PERFORM store__conflict('object key owned by derived index');
  END IF;

  INSERT INTO storage_objects (id, kind, slot, object_key, sha256, size_bytes, meta, expected_sha256,
                               idempotency_key, adopted)
  VALUES (p_id, p_kind, p_slot, p_key, p_sha256, p_size, coalesce(p_meta, '{}'::jsonb), p_expected,
          p_idempotency_key, coalesce(p_adopt, false))
  RETURNING * INTO v;
  RETURN jsonb_build_object('action', 'write', 'object', store__object_json(v));
END $$;

CREATE OR REPLACE FUNCTION public.store_commit_object(p_id uuid) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
  v public.storage_objects;
  cur public.storage_objects;
  v_action text;
BEGIN
  SELECT * INTO v FROM storage_objects WHERE id = p_id;
  IF NOT FOUND THEN PERFORM store__fail('unknown object ' || coalesce(p_id::text, 'null')); END IF;
  PERFORM store__lock('obj:' || v.kind || ':' || v.slot);
  SELECT * INTO v FROM storage_objects WHERE id = p_id FOR UPDATE;

  IF v.committed_at IS NOT NULL THEN
    RETURN jsonb_build_object('action', 'committed', 'object', store__object_json(v));
  END IF;
  SELECT * INTO cur FROM storage_objects WHERE kind = v.kind AND slot = v.slot AND status = 'committed' FOR UPDATE;
  IF v.status = 'orphan' AND v.failure_code = 'duplicate' AND cur.sha256 = v.sha256 THEN
    RETURN jsonb_build_object('action', 'existing', 'object', store__object_json(cur));
  END IF;
  IF v.status <> 'pending' THEN PERFORM store__conflict('object is no longer pending: ' || v.status); END IF;
  v_action := store__check_put(cur.sha256, v.sha256, v.expected_sha256);
  IF v_action = 'noop' THEN
    UPDATE storage_objects SET status = 'orphan', orphaned_at = now(),
      failure_code = 'duplicate', failure_detail = 'identical content committed concurrently'
    WHERE id = v.id;
    RETURN jsonb_build_object('action', 'existing', 'object', store__object_json(cur));
  END IF;
  IF v_action = 'replace' THEN
    UPDATE storage_objects SET status = 'superseded', superseded_at = now(), superseded_by = v.id WHERE id = cur.id;
  END IF;
  UPDATE storage_objects SET status = 'committed', committed_at = now() WHERE id = v.id RETURNING * INTO v;
  RETURN jsonb_build_object('action', 'committed', 'object', store__object_json(v));
END $$;

-- commit と同じロックを取る。確定済みなら何も変えずにその事実を返す。
CREATE OR REPLACE FUNCTION public.store_abort_object(p_id uuid, p_code text, p_detail text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE v public.storage_objects;
BEGIN
  SELECT * INTO v FROM storage_objects WHERE id = p_id;
  IF NOT FOUND THEN RETURN jsonb_build_object('action', 'absent', 'object', NULL); END IF;
  PERFORM store__lock('obj:' || v.kind || ':' || v.slot);
  SELECT * INTO v FROM storage_objects WHERE id = p_id FOR UPDATE;
  IF v.committed_at IS NOT NULL THEN
    RETURN jsonb_build_object('action', 'committed', 'object', store__object_json(v));
  END IF;
  IF v.status = 'pending' THEN
    UPDATE storage_objects SET status = 'orphan', orphaned_at = now(),
      failure_code = coalesce(nullif(p_code, ''), 'aborted'), failure_detail = left(p_detail, 1000)
    WHERE id = p_id RETURNING * INTO v;
  END IF;
  RETURN jsonb_build_object('action', 'aborted', 'object', store__object_json(v));
END $$;

CREATE OR REPLACE FUNCTION public.store_pin(p_id uuid, p_holder text, p_until timestamptz) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE v_status text;
BEGIN
  IF coalesce(p_holder, '') = '' OR p_until IS NULL THEN PERFORM store__fail('invalid pin'); END IF;
  SELECT status INTO v_status FROM storage_objects WHERE id = p_id FOR SHARE;
  IF NOT FOUND THEN
    SELECT status INTO v_status FROM derived_generation_runs WHERE id = p_id FOR SHARE;
    IF NOT FOUND THEN PERFORM store__fail('unknown object ' || coalesce(p_id::text, 'null')); END IF;
  END IF;
  IF v_status IN ('purging', 'purged') THEN PERFORM store__conflict('object is being purged'); END IF;
  INSERT INTO storage_pins (object_id, holder, until) VALUES (p_id, p_holder, p_until)
  ON CONFLICT (object_id, holder) DO UPDATE SET until = EXCLUDED.until;
  RETURN jsonb_build_object('ok', true);
END $$;

CREATE OR REPLACE FUNCTION public.store_unpin(p_holder text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE n integer;
BEGIN
  DELETE FROM storage_pins WHERE holder = p_holder;
  GET DIAGNOSTICS n = ROW_COUNT;
  RETURN jsonb_build_object('removed', n);
END $$;

CREATE OR REPLACE FUNCTION public.store_record_mirror(p_id uuid, p_target text, p_ok boolean, p_detail text)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  IF coalesce(p_target, '') = '' OR p_ok IS NULL THEN PERFORM store__fail('invalid mirror record'); END IF;
  IF NOT EXISTS (SELECT 1 FROM storage_objects WHERE id = p_id) THEN
    PERFORM store__fail('unknown object ' || coalesce(p_id::text, 'null'));
  END IF;
  INSERT INTO mirror_deliveries AS m (object_id, target, ok, detail, delivered_at)
  VALUES (p_id, p_target, p_ok, left(coalesce(p_detail, ''), 1000), CASE WHEN p_ok THEN now() END)
  ON CONFLICT (object_id, target) DO UPDATE SET
    ok = EXCLUDED.ok, detail = EXCLUDED.detail, attempts = m.attempts + 1, updated_at = now(),
    delivered_at = CASE WHEN EXCLUDED.ok THEN now() ELSE m.delivered_at END;
  RETURN jsonb_build_object('ok', true);
END $$;

CREATE OR REPLACE FUNCTION public.store_mirrors(p_id uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT coalesce(jsonb_object_agg(target, ok), '{}'::jsonb) FROM mirror_deliveries WHERE object_id = p_id;
$$;

CREATE OR REPLACE FUNCTION public.store_failed_mirrors() RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT coalesce(jsonb_agg(jsonb_build_object('object_id', m.object_id, 'target', m.target)
                            ORDER BY o.slot, m.object_id, m.target), '[]'::jsonb)
  FROM mirror_deliveries m JOIN storage_objects o ON o.id = m.object_id
  WHERE NOT m.ok AND o.status = 'committed';
$$;

SELECT public.store__secure_table(t) FROM unnest(ARRAY[
  'storage_kinds', 'storage_objects', 'storage_pins', 'mirror_deliveries', 'storage_markers']) t;
SELECT public.store__protect('storage_objects', 'purged');
SELECT public.store__protect('runs', 'guarded');
SELECT public.store__apply_grants();

COMMIT;
