-- ADR-006 K2/K3: 派生世代の書込み許可表、ライフサイクル、旧世代の正規化。
-- 読み手（BFF）は従来どおり derived_object_index の committed 行だけを見る。

BEGIN;

-- ---------------------------------------------------------------- 旧削除 RPC の廃止と旧書込み RPC の停止
DROP FUNCTION IF EXISTS public.delete_orphan_derived_objects(integer);
DROP FUNCTION IF EXISTS public.delete_orphan_derived_objects_by_id(uuid[]);

DO $$
DECLARE r record;
BEGIN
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
      'fail_mnc_outbox', 'finish_mnc_outbox_chunk'])
  LOOP
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated, service_role', r.sig);
  END LOOP;
END $$;

-- ---------------------------------------------------------------- 許可表（rules.WRITE_POLICY / PROFILE_PARTS と一致）
CREATE TABLE public.derived_write_policy (
  profile text NOT NULL,
  mode text NOT NULL,
  lifecycle text NOT NULL CHECK (lifecycle IN ('active', 'shadow')),
  PRIMARY KEY (profile, mode)
);
INSERT INTO public.derived_write_policy VALUES
  ('snapshot_only', 'normal', 'active'),
  ('snapshot_only', 'reconcile', 'active'),
  ('snapshot_only', 'backfill', 'shadow'),
  ('web_asof', 'normal', 'active'),
  ('web_asof', 'reconcile', 'active');

CREATE TABLE public.derived_profile_parts (
  profile text NOT NULL,
  object_kind text NOT NULL,
  benchmark text NOT NULL DEFAULT '',
  PRIMARY KEY (profile, object_kind, benchmark)
);
INSERT INTO public.derived_profile_parts VALUES
  ('snapshot_only', 'snapshot', ''),
  ('snapshot_only', 'snapshot_manifest', ''),
  ('web_asof', 'web_asof_bundle', 'topix'),
  ('web_asof', 'web_asof_bundle', 'nikkei'),
  ('web_asof', 'web_asof_manifest', '');

CREATE OR REPLACE FUNCTION public.store__managed_kinds() RETURNS text[]
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT ARRAY['snapshot', 'snapshot_manifest', 'web_asof_bundle', 'web_asof_manifest'];
$$;

-- rules.generation_digest と同じ値（正準 JSON の sha256）。
CREATE OR REPLACE FUNCTION public.store__parts_digest(p_parts jsonb) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT encode(sha256(convert_to('[' || coalesce(string_agg(
      '["' || k || '","' || b || '","' || d || '"]', ',' ORDER BY k COLLATE "C", b COLLATE "C", d COLLATE "C"), '')
      || ']', 'UTF8')), 'hex')
  FROM (SELECT e->>'object_kind' k, coalesce(e->>'benchmark', '') b, e->>'logical_digest' d
        FROM jsonb_array_elements(p_parts) e) s;
$$;

-- ---------------------------------------------------------------- 列と制約
ALTER TABLE public.derived_generation_runs
  ADD COLUMN ledger_version integer NOT NULL DEFAULT 1,
  ADD COLUMN store_profile text CHECK (store_profile IN ('snapshot_only', 'web_asof')),
  ADD COLUMN store_digest text CHECK (store_digest IS NULL OR store_digest ~ '^[a-f0-9]{64}$'),
  ADD COLUMN idempotency_key text,
  ADD COLUMN input_id uuid REFERENCES public.storage_objects(id) ON DELETE RESTRICT,
  ADD COLUMN input_fingerprint text,
  ADD COLUMN failure_code text,
  ADD COLUMN failure_detail text CHECK (failure_detail IS NULL OR length(failure_detail) <= 1000),
  ADD COLUMN superseded_at timestamptz,
  ADD COLUMN superseded_by uuid,
  ADD COLUMN restored_at timestamptz,
  ADD COLUMN purging_at timestamptz,
  ADD COLUMN purged_at timestamptz,
  ADD COLUMN purge_run_id uuid;

ALTER TABLE public.derived_object_index
  ADD COLUMN superseded_at timestamptz,
  ADD COLUMN orphaned_at timestamptz,
  ADD COLUMN purging_at timestamptz,
  ADD COLUMN purge_run_id uuid;

ALTER TABLE public.derived_generation_runs DROP CONSTRAINT IF EXISTS derived_generation_runs_status_check;
ALTER TABLE public.derived_generation_runs DROP CONSTRAINT IF EXISTS derived_generation_committed_ts;
ALTER TABLE public.derived_object_index DROP CONSTRAINT IF EXISTS derived_object_index_status_check;
ALTER TABLE public.derived_object_index DROP CONSTRAINT IF EXISTS derived_object_committed_ts;

-- ---------------------------------------------------------------- 既存行の正規化
-- 世代に属さない旧 snapshot 等があれば世代を補う（本番では 0 件）。
DO $$
DECLARE r record; v_id uuid;
BEGIN
  FOR r IN
    SELECT metric_set_version_id s, trade_date d,
           CASE WHEN object_kind LIKE 'web_asof%' THEN 'web_asof' ELSE 'snapshot_only' END p,
           min(created_at_utc) c, max(committed_at_utc) m
    FROM derived_object_index
    WHERE generation_id IS NULL AND status = 'committed' AND object_kind = ANY (store__managed_kinds())
    GROUP BY 1, 2, 3
  LOOP
    INSERT INTO derived_generation_runs (metric_set_version_id, trade_date, mode, artifact_profile,
      repository, workflow, github_run_id, writer_workflow, status, created_at_utc, committed_at_utc)
    VALUES (r.s, r.d, 'normal', r.p, 'legacy', 'adr006-adopt-' || r.p, 0, 'adr006-migration', 'committed', r.c, r.m)
    RETURNING id INTO v_id;
    UPDATE derived_object_index SET generation_id = v_id
    WHERE generation_id IS NULL AND status = 'committed' AND metric_set_version_id = r.s AND trade_date = r.d
      AND object_kind IN (SELECT object_kind FROM derived_profile_parts WHERE profile = r.p);
  END LOOP;
END $$;

UPDATE public.derived_generation_runs SET store_profile = CASE
  WHEN artifact_profile = 'web_asof' THEN 'web_asof'
  WHEN artifact_profile IN ('snapshot_only', 'snapshot_series', 'snapshot_series_latest') THEN 'snapshot_only'
END;

-- 029 より前の旧経路が benchmark を記録しなかった行を、キーから補う。
UPDATE public.derived_object_index SET benchmark = substring(object_key from '/benchmark=(topix|nikkei)/')
WHERE object_kind = 'web_asof_bundle' AND benchmark IS NULL AND status <> 'committed'
  AND object_key ~ '/benchmark=(topix|nikkei)/';

-- 削除済みの旧行
UPDATE public.derived_object_index SET status = 'purged', purging_at = purged_at
WHERE purged_at IS NOT NULL AND status <> 'committed';

-- 旧 commit が orphan にした置換済みの行は superseded に直す。
UPDATE public.derived_object_index o SET
  status = 'superseded',
  superseded_at = coalesce((
    SELECT min(n.committed_at_utc) FROM public.derived_object_index n
    WHERE n.metric_set_version_id = o.metric_set_version_id AND n.trade_date = o.trade_date
      AND n.object_kind = o.object_kind AND n.committed_at_utc > o.committed_at_utc), o.committed_at_utc)
WHERE o.status = 'orphan' AND o.committed_at_utc IS NOT NULL AND o.object_kind = ANY (public.store__managed_kinds());

UPDATE public.derived_object_index SET superseded_at = coalesce(committed_at_utc, created_at_utc)
WHERE status = 'superseded' AND superseded_at IS NULL;

-- 旧経路で中断した pending は今後確定できないので閉じる。
UPDATE public.derived_object_index SET status = 'orphan', orphaned_at = now() WHERE status = 'pending';
UPDATE public.derived_object_index SET orphaned_at = created_at_utc WHERE status = 'orphan' AND orphaned_at IS NULL;

UPDATE public.derived_generation_runs SET
  status = 'orphan',
  failed_at_utc = coalesce(failed_at_utc, now()),
  failure_code = CASE WHEN status = 'pending' THEN 'abandoned' ELSE 'legacy_unspecified' END
WHERE status IN ('failed', 'pending');

-- 世代の状態は主たる実体（snapshot / bundle）から決める。
WITH agg AS (
  SELECT g.id,
    bool_or(o.status = 'committed' AND o.object_kind IN ('snapshot', 'web_asof_bundle')) AS live,
    bool_or(o.status = 'superseded' AND o.object_kind IN ('snapshot', 'web_asof_bundle')) AS sup,
    max(o.superseded_at) AS sup_at,
    max(o.purged_at) AS purged
  FROM public.derived_generation_runs g
  LEFT JOIN public.derived_object_index o
    ON o.generation_id = g.id AND o.object_kind = ANY (public.store__managed_kinds())
  WHERE g.status = 'committed' AND g.store_profile IS NOT NULL
  GROUP BY g.id
)
UPDATE public.derived_generation_runs g SET
  status = CASE WHEN agg.live THEN 'committed' WHEN agg.sup THEN 'superseded' ELSE 'purged' END,
  superseded_at = CASE WHEN NOT coalesce(agg.live, false) AND agg.sup THEN agg.sup_at END,
  purging_at = CASE WHEN NOT coalesce(agg.live, false) AND NOT coalesce(agg.sup, false)
                    THEN coalesce(agg.purged, g.updated_at_utc) END,
  purged_at = CASE WHEN NOT coalesce(agg.live, false) AND NOT coalesce(agg.sup, false)
                   THEN coalesce(agg.purged, g.updated_at_utc) END
FROM agg WHERE agg.id = g.id;

-- 同じ座標に複数の生存世代が残る場合（想定外）は最新だけを残す。
WITH ranked AS (
  SELECT id, row_number() OVER (PARTITION BY metric_set_version_id, trade_date, store_profile
                                ORDER BY committed_at_utc DESC, id DESC) rn
  FROM public.derived_generation_runs WHERE status = 'committed' AND store_profile IS NOT NULL
)
UPDATE public.derived_generation_runs g SET status = 'superseded', superseded_at = now()
FROM ranked WHERE ranked.id = g.id AND ranked.rn > 1;

-- 世代と食い違う付随行を揃える。
UPDATE public.derived_object_index o SET status = 'superseded', superseded_at = coalesce(g.superseded_at, now())
FROM public.derived_generation_runs g
WHERE o.generation_id = g.id AND o.status = 'committed' AND g.status IN ('superseded', 'purged')
  AND o.object_kind = ANY (public.store__managed_kinds());
UPDATE public.derived_generation_runs g SET status = 'superseded', superseded_at = now(), purging_at = NULL, purged_at = NULL
WHERE g.status = 'purged' AND EXISTS (
  SELECT 1 FROM public.derived_object_index o WHERE o.generation_id = g.id AND o.status = 'superseded'
    AND o.object_kind = ANY (public.store__managed_kinds()));

UPDATE public.derived_generation_runs g SET store_digest = (
  SELECT public.store__parts_digest(jsonb_agg(jsonb_build_object(
    'object_kind', o.object_kind, 'benchmark', o.benchmark, 'logical_digest', o.logical_digest)))
  FROM public.derived_object_index o
  WHERE o.generation_id = g.id AND o.status = g.status AND o.object_kind = ANY (public.store__managed_kinds()))
WHERE g.store_profile IS NOT NULL AND g.status IN ('committed', 'superseded');

ALTER TABLE public.derived_generation_runs ADD CONSTRAINT derived_generation_runs_status_check
  CHECK (status IN ('pending', 'committed', 'superseded', 'orphan', 'purging', 'purged'));
ALTER TABLE public.derived_generation_runs ADD CONSTRAINT derived_generation_committed_ts CHECK (
  (status <> 'committed' OR committed_at_utc IS NOT NULL)
  AND (status <> 'superseded' OR (committed_at_utc IS NOT NULL AND superseded_at IS NOT NULL))
  AND (status <> 'orphan' OR (failed_at_utc IS NOT NULL AND failure_code IS NOT NULL))
  AND (status NOT IN ('purging', 'purged') OR purging_at IS NOT NULL)
  AND (status <> 'purged' OR purged_at IS NOT NULL)
  AND (store_profile IS NULL OR status NOT IN ('pending', 'committed', 'superseded') OR store_digest IS NOT NULL)
);
ALTER TABLE public.derived_generation_runs ADD CONSTRAINT derived_generation_v2_check CHECK (
  ledger_version = 1 OR (ledger_version = 2 AND store_profile IS NOT NULL AND idempotency_key IS NOT NULL)
);
ALTER TABLE public.derived_object_index ADD CONSTRAINT derived_object_index_status_check
  CHECK (status IN ('pending', 'committed', 'superseded', 'orphan', 'purging', 'purged'));
ALTER TABLE public.derived_object_index ADD CONSTRAINT derived_object_committed_ts CHECK (
  (status NOT IN ('committed', 'superseded') OR committed_at_utc IS NOT NULL)
  AND (status <> 'superseded' OR superseded_at IS NOT NULL)
  AND (status <> 'orphan' OR orphaned_at IS NOT NULL)
  AND (status NOT IN ('purging', 'purged') OR purging_at IS NOT NULL)
  AND (status <> 'purged' OR purged_at IS NOT NULL)
);

-- 旧来の実行単位の一意性は旧行だけに残す（同じ実行での snapshot と bundle、再試行を許す）。
DROP INDEX IF EXISTS public.derived_generation_runs_source_identity;
CREATE UNIQUE INDEX derived_generation_runs_source_identity
  ON public.derived_generation_runs (repository, workflow, github_run_id, metric_set_version_id, trade_date, mode)
  WHERE ledger_version = 1;
CREATE UNIQUE INDEX derived_generation_one_committed
  ON public.derived_generation_runs (metric_set_version_id, store_profile, trade_date)
  WHERE status = 'committed' AND store_profile IS NOT NULL;
CREATE UNIQUE INDEX derived_generation_idem ON public.derived_generation_runs (idempotency_key)
  WHERE idempotency_key IS NOT NULL AND status IN ('pending', 'committed', 'superseded');
CREATE INDEX derived_generation_input ON public.derived_generation_runs (input_id) WHERE input_id IS NOT NULL;
CREATE INDEX derived_generation_gc ON public.derived_generation_runs (status) WHERE status <> 'committed';
CREATE INDEX derived_object_index_key ON public.derived_object_index (object_key);
CREATE INDEX derived_object_index_managed ON public.derived_object_index (generation_id)
  WHERE object_kind IN ('snapshot', 'snapshot_manifest', 'web_asof_bundle', 'web_asof_manifest');

-- ---------------------------------------------------------------- 遷移トリガー
CREATE OR REPLACE FUNCTION public.store__generation_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'pending' OR NEW.ledger_version <> 2 THEN
      PERFORM store__fail('generations must be inserted as pending through store_begin_generation');
    END IF;
    RETURN NEW;
  END IF;
  IF (NEW.id, NEW.metric_set_version_id, NEW.trade_date, NEW.mode, NEW.artifact_profile, NEW.store_profile,
      NEW.store_digest, NEW.input_id, NEW.idempotency_key, NEW.expected_old_digest, NEW.ledger_version)
     IS DISTINCT FROM
     (OLD.id, OLD.metric_set_version_id, OLD.trade_date, OLD.mode, OLD.artifact_profile, OLD.store_profile,
      OLD.store_digest, OLD.input_id, OLD.idempotency_key, OLD.expected_old_digest, OLD.ledger_version) THEN
    PERFORM store__fail('generation identity is immutable');
  END IF;
  IF NEW.status <> OLD.status AND NOT store__transition_ok(OLD.status, NEW.status, true) THEN
    PERFORM store__fail(format('illegal generation transition %s -> %s', OLD.status, NEW.status));
  END IF;
  NEW.updated_at_utc := now();
  RETURN NEW;
END $$;
CREATE TRIGGER derived_generation_guard BEFORE INSERT OR UPDATE ON public.derived_generation_runs
  FOR EACH ROW EXECUTE FUNCTION public.store__generation_guard();

CREATE OR REPLACE FUNCTION public.store__derived_object_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  IF (NEW.id, NEW.object_kind, NEW.metric_set_version_id, NEW.trade_date, NEW.benchmark, NEW.object_key,
      NEW.logical_digest, NEW.generation_id)
     IS DISTINCT FROM
     (OLD.id, OLD.object_kind, OLD.metric_set_version_id, OLD.trade_date, OLD.benchmark, OLD.object_key,
      OLD.logical_digest, OLD.generation_id)
     OR (OLD.byte_sha256 IS NOT NULL AND NEW.byte_sha256 IS DISTINCT FROM OLD.byte_sha256)
     OR (OLD.size_bytes IS NOT NULL AND NEW.size_bytes IS DISTINCT FROM OLD.size_bytes) THEN
    PERFORM store__fail('derived object content is immutable');
  END IF;
  IF NEW.status <> OLD.status AND NOT store__transition_ok(OLD.status, NEW.status, true) THEN
    PERFORM store__fail(format('illegal derived object transition %s -> %s', OLD.status, NEW.status));
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER derived_object_guard BEFORE UPDATE ON public.derived_object_index
  FOR EACH ROW EXECUTE FUNCTION public.store__derived_object_guard();

-- ---------------------------------------------------------------- 読取
CREATE OR REPLACE FUNCTION public.store__generation_json(g public.derived_generation_runs) RETURNS jsonb
LANGUAGE sql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT jsonb_build_object('id', g.id, 'set_id', g.metric_set_version_id, 'trade_date', g.trade_date,
    'profile', g.store_profile, 'digest', g.store_digest, 'status', g.status, 'input_id', g.input_id,
    'objects', coalesce((
      SELECT jsonb_agg(jsonb_build_object('object_kind', o.object_kind, 'benchmark', o.benchmark,
               'key', o.object_key, 'sha256', o.byte_sha256, 'size', o.size_bytes,
               'logical_digest', o.logical_digest)
             ORDER BY o.object_kind COLLATE "C", coalesce(o.benchmark, '') COLLATE "C")
      FROM derived_object_index o
      WHERE o.generation_id = g.id
        AND o.object_kind IN ('snapshot', 'snapshot_manifest', 'web_asof_bundle', 'web_asof_manifest')
        AND (g.ledger_version = 2 OR o.status = g.status)), '[]'::jsonb));
$$;

CREATE OR REPLACE FUNCTION public.store__set_json(s public.metric_set_versions) RETURNS jsonb
LANGUAGE sql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT jsonb_build_object('id', s.id, 'set_key', s.set_key, 'fingerprint', s.set_fingerprint,
                            'lifecycle', s.lifecycle_status);
$$;

CREATE OR REPLACE FUNCTION public.store_active_set() RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT store__set_json(s) FROM active_metric_set a JOIN metric_set_versions s ON s.id = a.metric_set_version_id
  WHERE a.pointer_key = 'default' AND s.lifecycle_status = 'active';
$$;

CREATE OR REPLACE FUNCTION public.store_metric_set(p_set_id uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT store__set_json(s) FROM metric_set_versions s WHERE s.id = p_set_id;
$$;

CREATE OR REPLACE FUNCTION public.store_generation(p_set_id uuid, p_day date, p_profile text) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT store__generation_json(g) FROM derived_generation_runs g
  WHERE g.metric_set_version_id = p_set_id AND g.trade_date = p_day AND g.store_profile = p_profile
    AND g.status = 'committed';
$$;

CREATE OR REPLACE FUNCTION public.store_generation_by_id(p_id uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT store__generation_json(g) FROM derived_generation_runs g WHERE g.id = p_id AND g.store_profile IS NOT NULL;
$$;

CREATE OR REPLACE FUNCTION public.store_generations(p_set_id uuid, p_profile text, p_after date, p_limit integer)
RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
  WITH f AS NOT MATERIALIZED (
    SELECT g.* FROM derived_generation_runs g
    WHERE g.metric_set_version_id = p_set_id AND g.store_profile = p_profile AND g.status = 'committed'
  ), page AS (
    SELECT f.* FROM f WHERE p_after IS NULL OR f.trade_date > p_after
    ORDER BY f.trade_date LIMIT least(greatest(coalesce(p_limit, 500), 1), 5000)
  )
  SELECT jsonb_build_object(
    'total', (SELECT count(*) FROM f),
    'rows', coalesce((SELECT jsonb_agg(store__generation_json(page::derived_generation_runs) ORDER BY page.trade_date)
                      FROM page), '[]'::jsonb));
$$;

-- ---------------------------------------------------------------- 書込み
-- セットの切替と直列化するため共有ロックを取る。
CREATE OR REPLACE FUNCTION public.store__check_policy(p_set_id uuid, p_profile text, p_mode text) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE v_life text; v_need text;
BEGIN
  PERFORM 1 FROM active_metric_set WHERE pointer_key = 'default' FOR SHARE;
  SELECT lifecycle_status INTO v_life FROM metric_set_versions WHERE id = p_set_id FOR SHARE;
  IF NOT FOUND THEN PERFORM store__fail('unknown metric set ' || coalesce(p_set_id::text, 'null')); END IF;
  SELECT lifecycle INTO v_need FROM derived_write_policy WHERE profile = p_profile AND mode = p_mode;
  IF v_need IS NULL OR v_need <> v_life THEN
    PERFORM store__conflict(format('write not allowed: %s/%s/%s', p_profile, p_mode, v_life));
  END IF;
  IF v_need = 'active' AND NOT EXISTS (
      SELECT 1 FROM active_metric_set WHERE pointer_key = 'default' AND metric_set_version_id = p_set_id) THEN
    PERFORM store__conflict('metric set is not the active pointer');
  END IF;
END $$;

CREATE OR REPLACE FUNCTION public.store__check_parts(p_profile text, p_parts jsonb) RETURNS void
LANGUAGE plpgsql STABLE SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE v_have text; v_want text;
BEGIN
  SELECT string_agg((e->>'object_kind') || '/' || coalesce(e->>'benchmark', ''), ','
                    ORDER BY ((e->>'object_kind') || '/' || coalesce(e->>'benchmark', '')) COLLATE "C")
    INTO v_have FROM jsonb_array_elements(p_parts) e;
  SELECT string_agg(object_kind || '/' || benchmark, ',' ORDER BY (object_kind || '/' || benchmark) COLLATE "C")
    INTO v_want FROM derived_profile_parts WHERE profile = p_profile;
  IF v_have IS NULL OR v_have IS DISTINCT FROM v_want THEN
    PERFORM store__conflict('unexpected parts for ' || p_profile);
  END IF;
END $$;

CREATE OR REPLACE FUNCTION public.store__check_input(p_input uuid) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE v_status text;
BEGIN
  IF p_input IS NULL THEN RETURN; END IF;
  SELECT status INTO v_status FROM storage_objects WHERE id = p_input FOR SHARE;
  IF NOT FOUND THEN PERFORM store__fail('unknown input ' || p_input::text); END IF;
  IF v_status <> 'committed' THEN PERFORM store__conflict('input is not committed: ' || v_status); END IF;
END $$;

CREATE OR REPLACE FUNCTION public.store__gen_lock(p_set uuid, p_day date, p_profile text) RETURNS void
LANGUAGE sql SET search_path = pg_catalog, public, pg_temp AS $$
  SELECT store__lock('gen:' || p_set::text || ':' || to_char(p_day, 'YYYY-MM-DD') || ':' || coalesce(p_profile, ''));
$$;

CREATE OR REPLACE FUNCTION public.store__gen_orphan(p_id uuid, p_code text, p_detail text) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  UPDATE derived_object_index SET status = 'orphan', orphaned_at = now()
  WHERE generation_id = p_id AND status = 'pending';
  UPDATE derived_generation_runs SET status = 'orphan', failed_at_utc = now(),
    failure_code = coalesce(nullif(p_code, ''), 'aborted'), failure_detail = left(p_detail, 1000)
  WHERE id = p_id AND status = 'pending';
END $$;

CREATE OR REPLACE FUNCTION public.store__gen_supersede(p_id uuid, p_by uuid) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
  UPDATE derived_object_index SET status = 'superseded', superseded_at = now()
  WHERE generation_id = p_id AND status = 'committed'
    AND object_kind IN ('snapshot', 'snapshot_manifest', 'web_asof_bundle', 'web_asof_manifest');
  UPDATE derived_generation_runs SET status = 'superseded', superseded_at = now(), superseded_by = p_by
  WHERE id = p_id AND status = 'committed';
END $$;

CREATE OR REPLACE FUNCTION public.store_begin_generation(
  p_id uuid, p_set_id uuid, p_day date, p_profile text, p_mode text, p_parts jsonb, p_digest text,
  p_input_fingerprint text, p_input_id uuid, p_idempotency_key text, p_expected text,
  p_source jsonb DEFAULT '{}'::jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
  v public.derived_generation_runs;
  cur public.derived_generation_runs;
  e jsonb;
  v_digest text;
  v_prefix text;
  v_wf text := coalesce(nullif(p_source->>'workflow', ''), 'store');
BEGIN
  IF coalesce(p_idempotency_key, '') = '' OR p_day IS NULL OR p_id IS NULL THEN
    PERFORM store__fail('idempotency key, id and day are required');
  END IF;
  PERFORM store__lock('gidem:' || p_idempotency_key);
  PERFORM store__gen_lock(p_set_id, p_day, p_profile);

  SELECT * INTO v FROM derived_generation_runs WHERE id = p_id;
  IF FOUND THEN
    RETURN jsonb_build_object('action', CASE WHEN v.status = 'pending' THEN 'write' ELSE 'existing' END,
                              'generation', store__generation_json(v));
  END IF;

  SELECT * INTO v FROM derived_generation_runs
  WHERE idempotency_key = p_idempotency_key AND status IN ('pending', 'committed', 'superseded') FOR UPDATE;
  IF FOUND THEN
    IF (v.metric_set_version_id, v.trade_date, v.store_profile) IS DISTINCT FROM (p_set_id, p_day, p_profile) THEN
      PERFORM store__conflict('idempotency key reused for another generation');
    END IF;
    IF v.status <> 'pending' THEN
      RETURN jsonb_build_object('action', 'existing', 'generation', store__generation_json(v));
    END IF;
    IF v.store_digest = p_digest AND v.mode = p_mode AND v.expected_old_digest IS NOT DISTINCT FROM p_expected
       AND v.input_id IS NOT DISTINCT FROM p_input_id
       AND (SELECT array_agg(object_key ORDER BY object_key COLLATE "C") FROM derived_object_index WHERE generation_id = v.id)
         = (SELECT array_agg(replace(x->>'key', p_id::text, v.id::text) ORDER BY replace(x->>'key', p_id::text, v.id::text) COLLATE "C")
            FROM jsonb_array_elements(p_parts) x) THEN
      RETURN jsonb_build_object('action', 'write', 'generation', store__generation_json(v));
    END IF;
    PERFORM store__gen_orphan(v.id, 'abandoned', 'replaced by retry with same idempotency key');
  END IF;

  PERFORM store__check_policy(p_set_id, p_profile, p_mode);
  IF p_parts IS NULL OR jsonb_typeof(p_parts) <> 'array' THEN PERFORM store__fail('parts required'); END IF;
  PERFORM store__check_parts(p_profile, p_parts);
  IF (p_mode = 'reconcile') <> (p_expected IS NOT NULL) THEN
    PERFORM store__conflict('expected digest is required for reconcile and forbidden otherwise');
  END IF;
  IF p_input_fingerprint IS NULL OR p_input_fingerprint !~ '^[a-f0-9]{64}$' THEN
    PERFORM store__fail('input_fingerprint must be 64 hex chars');
  END IF;
  v_prefix := CASE p_profile WHEN 'web_asof' THEN 'derived-web-asof/' ELSE 'derived-snapshots/' END
              || 'metric-set=' || p_set_id::text || '/';
  FOR e IN SELECT * FROM jsonb_array_elements(p_parts) LOOP
    IF coalesce(e->>'logical_digest', '') !~ '^[a-f0-9]{64}$' OR coalesce(e->>'sha256', '') !~ '^[a-f0-9]{64}$'
       OR coalesce((e->>'size')::bigint, 0) <= 0 THEN
      PERFORM store__fail('invalid part digest or size');
    END IF;
    IF left(coalesce(e->>'key', ''), length(v_prefix)) <> v_prefix
       OR position('/generation=' || p_id::text || '/' in e->>'key') = 0
       OR position('sha256=' || (e->>'sha256') in e->>'key') = 0
       OR position('=' || to_char(p_day, 'YYYY-MM-DD') || '/' in e->>'key') = 0 THEN
      PERFORM store__fail('invalid part key');
    END IF;
  END LOOP;
  v_digest := store__parts_digest(p_parts);
  IF v_digest IS DISTINCT FROM p_digest THEN PERFORM store__fail('generation digest mismatch'); END IF;

  SELECT * INTO cur FROM derived_generation_runs
  WHERE metric_set_version_id = p_set_id AND trade_date = p_day AND store_profile = p_profile AND status = 'committed';
  IF store__check_put(cur.store_digest, v_digest, p_expected) = 'noop' THEN
    RETURN jsonb_build_object('action', 'existing', 'generation', store__generation_json(cur));
  END IF;
  PERFORM store__check_input(p_input_id);

  INSERT INTO derived_generation_runs (id, metric_set_version_id, trade_date, mode, artifact_profile,
    expected_old_digest, declared_new_digest, expected_object_count, repository, workflow, github_run_id,
    run_attempt, writer_workflow, source_run_id, status, heartbeat_at,
    ledger_version, store_profile, store_digest, idempotency_key, input_id, input_fingerprint)
  VALUES (p_id, p_set_id, p_day, p_mode, p_profile, p_expected, v_digest, jsonb_array_length(p_parts),
    coalesce(nullif(p_source->>'repository', ''), 'local'), v_wf, coalesce((p_source->>'github_run_id')::bigint, 0),
    coalesce((p_source->>'run_attempt')::int, 1), v_wf, nullif(p_source->>'run_id', '')::uuid, 'pending', now(),
    2, p_profile, v_digest, p_idempotency_key, p_input_id, p_input_fingerprint)
  RETURNING * INTO v;

  INSERT INTO derived_object_index (object_kind, metric_set_version_id, trade_date, benchmark, object_key,
    logical_digest, byte_sha256, size_bytes, layer1_input_fingerprint, source_run_id, writer_workflow,
    generation_id, status)
  SELECT x->>'object_kind', p_set_id, p_day, nullif(x->>'benchmark', ''), x->>'key', x->>'logical_digest',
         x->>'sha256', (x->>'size')::bigint, p_input_fingerprint, v.source_run_id, v_wf, p_id, 'pending'
  FROM jsonb_array_elements(p_parts) x;

  RETURN jsonb_build_object('action', 'write', 'generation', store__generation_json(v));
END $$;

-- p_uploaded: 書込みを確認した {key: sha256}
CREATE OR REPLACE FUNCTION public.store_commit_generation(p_id uuid, p_uploaded jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
  v public.derived_generation_runs;
  cur public.derived_generation_runs;
  v_action text;
  v_parts jsonb;
BEGIN
  SELECT * INTO v FROM derived_generation_runs WHERE id = p_id AND ledger_version = 2;
  IF NOT FOUND THEN PERFORM store__fail('unknown generation ' || coalesce(p_id::text, 'null')); END IF;
  PERFORM store__gen_lock(v.metric_set_version_id, v.trade_date, v.store_profile);
  SELECT * INTO v FROM derived_generation_runs WHERE id = p_id FOR UPDATE;
  IF v.committed_at_utc IS NOT NULL THEN
    RETURN jsonb_build_object('action', 'committed', 'generation', store__generation_json(v));
  END IF;
  SELECT * INTO cur FROM derived_generation_runs
  WHERE metric_set_version_id = v.metric_set_version_id AND trade_date = v.trade_date
    AND store_profile = v.store_profile AND status = 'committed' FOR UPDATE;
  IF v.status = 'orphan' AND v.failure_code = 'duplicate' AND cur.store_digest = v.store_digest THEN
    RETURN jsonb_build_object('action', 'existing', 'generation', store__generation_json(cur));
  END IF;
  IF v.status <> 'pending' THEN PERFORM store__conflict('generation is no longer pending: ' || v.status); END IF;

  PERFORM store__check_policy(v.metric_set_version_id, v.store_profile, v.mode);
  SELECT jsonb_agg(jsonb_build_object('object_kind', object_kind, 'benchmark', benchmark,
                                      'logical_digest', logical_digest))
    INTO v_parts FROM derived_object_index WHERE generation_id = p_id AND status = 'pending';
  PERFORM store__check_parts(v.store_profile, coalesce(v_parts, '[]'::jsonb));
  IF store__parts_digest(v_parts) <> v.store_digest THEN PERFORM store__fail('generation digest mismatch'); END IF;
  IF EXISTS (SELECT 1 FROM derived_object_index WHERE generation_id = p_id
             AND (p_uploaded->>object_key) IS DISTINCT FROM byte_sha256) THEN
    PERFORM store__fail('not all objects uploaded');
  END IF;

  v_action := store__check_put(cur.store_digest, v.store_digest, v.expected_old_digest);
  IF v_action = 'noop' THEN
    PERFORM store__gen_orphan(v.id, 'duplicate', 'identical content committed concurrently');
    RETURN jsonb_build_object('action', 'existing', 'generation', store__generation_json(cur));
  END IF;
  PERFORM store__check_input(v.input_id);
  IF v_action = 'replace' THEN PERFORM store__gen_supersede(cur.id, v.id); END IF;
  UPDATE derived_object_index SET status = 'committed', committed_at_utc = now(), upload_verified_at = now()
  WHERE generation_id = p_id AND status = 'pending';
  UPDATE derived_generation_runs SET status = 'committed', committed_at_utc = now(), new_digest = store_digest
  WHERE id = p_id RETURNING * INTO v;
  RETURN jsonb_build_object('action', 'committed', 'generation', store__generation_json(v));
END $$;

CREATE OR REPLACE FUNCTION public.store_abort_generation(p_id uuid, p_code text, p_detail text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE v public.derived_generation_runs;
BEGIN
  SELECT * INTO v FROM derived_generation_runs WHERE id = p_id AND ledger_version = 2;
  IF NOT FOUND THEN RETURN jsonb_build_object('action', 'absent', 'generation', NULL); END IF;
  PERFORM store__gen_lock(v.metric_set_version_id, v.trade_date, v.store_profile);
  SELECT * INTO v FROM derived_generation_runs WHERE id = p_id FOR UPDATE;
  IF v.committed_at_utc IS NOT NULL THEN
    RETURN jsonb_build_object('action', 'committed', 'generation', store__generation_json(v));
  END IF;
  PERFORM store__gen_orphan(p_id, p_code, p_detail);
  SELECT * INTO v FROM derived_generation_runs WHERE id = p_id;
  RETURN jsonb_build_object('action', 'aborted', 'generation', store__generation_json(v));
END $$;

CREATE OR REPLACE FUNCTION public.store_restore_generation(p_id uuid, p_expected text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
  v public.derived_generation_runs;
  cur public.derived_generation_runs;
  v_life text;
BEGIN
  SELECT * INTO v FROM derived_generation_runs WHERE id = p_id AND store_profile IS NOT NULL;
  IF NOT FOUND THEN PERFORM store__fail('unknown generation ' || coalesce(p_id::text, 'null')); END IF;
  PERFORM store__gen_lock(v.metric_set_version_id, v.trade_date, v.store_profile);
  SELECT * INTO v FROM derived_generation_runs WHERE id = p_id FOR UPDATE;
  -- 応答消失後の再送
  IF v.status = 'committed' AND v.restored_at IS NOT NULL AND EXISTS (
      SELECT 1 FROM derived_generation_runs o WHERE o.superseded_by = v.id AND o.status = 'superseded'
        AND o.store_digest = p_expected AND o.superseded_at = v.restored_at) THEN
    RETURN store__generation_json(v);
  END IF;
  SELECT * INTO cur FROM derived_generation_runs
  WHERE metric_set_version_id = v.metric_set_version_id AND trade_date = v.trade_date
    AND store_profile = v.store_profile AND status = 'committed' FOR UPDATE;
  IF v.status <> 'superseded' OR cur.id IS NULL OR cur.store_digest IS DISTINCT FROM p_expected THEN
    PERFORM store__conflict('cannot restore generation');
  END IF;
  PERFORM 1 FROM active_metric_set WHERE pointer_key = 'default' FOR SHARE;
  SELECT lifecycle_status INTO v_life FROM metric_set_versions WHERE id = v.metric_set_version_id FOR SHARE;
  IF v_life NOT IN ('active', 'shadow') THEN
    PERFORM store__conflict('cannot restore generation of ' || v_life || ' set');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM derived_object_index WHERE generation_id = v.id AND status = 'superseded'
                 AND object_kind IN ('snapshot', 'web_asof_bundle')) THEN
    PERFORM store__conflict('cannot restore generation without objects');
  END IF;
  PERFORM store__gen_supersede(cur.id, v.id);
  UPDATE derived_object_index SET status = 'committed', superseded_at = NULL, committed_at_utc = now()
  WHERE generation_id = v.id AND status = 'superseded'
    AND object_kind IN ('snapshot', 'snapshot_manifest', 'web_asof_bundle', 'web_asof_manifest');
  UPDATE derived_generation_runs SET status = 'committed', superseded_at = NULL, superseded_by = NULL,
    restored_at = now()
  WHERE id = v.id RETURNING * INTO v;
  RETURN store__generation_json(v);
END $$;

SELECT public.store__secure_table(t) FROM unnest(ARRAY[
  'derived_write_policy', 'derived_profile_parts', 'derived_generation_runs', 'derived_object_index']) t;
SELECT public.store__protect('derived_object_index', 'purged');
SELECT public.store__protect('derived_generation_runs', 'guarded');
SELECT public.store__apply_grants();

COMMIT;
