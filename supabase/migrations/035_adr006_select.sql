-- ADR-006 K3: ページ送りと件数照合を持つ共通の読取 RPC。
-- 呼出し元の権限で動く（SECURITY INVOKER）ので、service_role が SELECT できる表だけを読める。
-- p_filters: {"col": 値} 等値 / null は IS NULL / 配列は IN / {"gte": 値, "lt": 値, ...}
-- 演算子: eq, ne, gt, gte, lt, lte, in, is_null

BEGIN;

CREATE OR REPLACE FUNCTION public.store_select(
  p_table text, p_filters jsonb DEFAULT '{}'::jsonb, p_after jsonb DEFAULT NULL, p_limit integer DEFAULT 1000
) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
  v_rel regclass;
  v_where text[] := '{}';
  v_pk text[];
  v_order text;
  v_cols text;
  v_after text;
  v_page_where text;
  f record;
  o record;
  v_type text;
  v_op text;
  v_limit integer := least(greatest(coalesce(p_limit, 1000), 1), 10000);
  v_total bigint;
  v_rows jsonb;
  v_next jsonb;
BEGIN
  SELECT c.oid::regclass INTO v_rel FROM pg_class c
  WHERE c.relnamespace = 'public'::regnamespace AND c.relname = p_table AND c.relkind IN ('r', 'p', 'v');
  IF v_rel IS NULL THEN
    RAISE EXCEPTION USING ERRCODE = 'SR400', MESSAGE = 'storage_error: unknown table ' || coalesce(p_table, 'null');
  END IF;

  FOR f IN SELECT key, value FROM jsonb_each(coalesce(p_filters, '{}'::jsonb)) LOOP
    SELECT format_type(a.atttypid, a.atttypmod) INTO v_type FROM pg_attribute a
    WHERE a.attrelid = v_rel AND a.attname = f.key AND a.attnum > 0 AND NOT a.attisdropped;
    IF v_type IS NULL THEN
      RAISE EXCEPTION USING ERRCODE = 'SR400', MESSAGE = 'storage_error: unknown column ' || f.key;
    END IF;
    FOR o IN
      SELECT * FROM jsonb_each(CASE jsonb_typeof(f.value)
        WHEN 'object' THEN f.value
        WHEN 'array' THEN jsonb_build_object('in', f.value)
        WHEN 'null' THEN jsonb_build_object('is_null', true)
        ELSE jsonb_build_object('eq', f.value) END)
    LOOP
      IF o.key = 'is_null' THEN
        v_where := v_where || format('t.%I IS %s NULL', f.key, CASE WHEN (o.value #>> '{}')::boolean THEN '' ELSE 'NOT' END);
      ELSIF o.key = 'in' THEN
        v_where := v_where || format('t.%I = ANY (ARRAY(SELECT jsonb_array_elements_text(%L::jsonb))::%s[])',
                                     f.key, o.value::text, v_type);
      ELSE
        v_op := CASE o.key WHEN 'eq' THEN '=' WHEN 'ne' THEN '<>' WHEN 'gt' THEN '>' WHEN 'gte' THEN '>='
                           WHEN 'lt' THEN '<' WHEN 'lte' THEN '<=' END;
        IF v_op IS NULL THEN
          RAISE EXCEPTION USING ERRCODE = 'SR400', MESSAGE = 'storage_error: unknown operator ' || o.key;
        END IF;
        v_where := v_where || format('t.%I %s %L::%s', f.key, v_op, o.value #>> '{}', v_type);
      END IF;
    END LOOP;
  END LOOP;

  SELECT array_agg(a.attname::text ORDER BY k.n) INTO v_pk
  FROM pg_index i CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(attnum, n)
  JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
  WHERE i.indrelid = v_rel AND i.indisprimary;

  EXECUTE format('SELECT count(*) FROM %s t WHERE %s', v_rel,
                 coalesce(nullif(array_to_string(v_where, ' AND '), ''), 'true')) INTO v_total;

  IF v_pk IS NOT NULL THEN
    SELECT string_agg(format('t.%I', c), ', ' ORDER BY n) INTO v_cols FROM unnest(v_pk) WITH ORDINALITY u(c, n);
    v_order := v_cols;
    IF p_after IS NOT NULL AND jsonb_typeof(p_after) = 'array' THEN
      SELECT string_agg(format('%L::%s', p_after->>(n::int - 1), format_type(a.atttypid, a.atttypmod)), ', ' ORDER BY n)
        INTO v_after
      FROM unnest(v_pk) WITH ORDINALITY u(c, n) JOIN pg_attribute a ON a.attrelid = v_rel AND a.attname = c;
      v_where := v_where || format('ROW(%s) > ROW(%s)', v_cols, v_after);
    END IF;
    v_page_where := coalesce(nullif(array_to_string(v_where, ' AND '), ''), 'true');
    EXECUTE format(
      'SELECT coalesce(jsonb_agg(to_jsonb(t) ORDER BY %s), ''[]''::jsonb) FROM (SELECT * FROM %s t WHERE %s ORDER BY %s LIMIT %s) t',
      v_order, v_rel, v_page_where, v_order, v_limit) INTO v_rows;
    IF jsonb_array_length(v_rows) = v_limit THEN
      SELECT jsonb_agg(v_rows->(v_limit - 1)->c ORDER BY n) INTO v_next FROM unnest(v_pk) WITH ORDINALITY u(c, n);
    END IF;
  ELSE
    -- 主キーのないビューは行全体で並べてオフセットで送る。
    v_page_where := coalesce(nullif(array_to_string(v_where, ' AND '), ''), 'true');
    EXECUTE format(
      'SELECT coalesce(jsonb_agg(j ORDER BY j::text), ''[]''::jsonb) FROM (SELECT to_jsonb(t) j FROM %s t WHERE %s ORDER BY to_jsonb(t)::text LIMIT %s OFFSET %s) s',
      v_rel, v_page_where, v_limit, coalesce((p_after #>> '{}')::bigint, 0)) INTO v_rows;
    IF jsonb_array_length(v_rows) = v_limit THEN
      v_next := to_jsonb(coalesce((p_after #>> '{}')::bigint, 0) + v_limit);
    END IF;
  END IF;
  RETURN jsonb_build_object('total', v_total, 'rows', v_rows, 'next', v_next);
END $$;

SELECT public.store__apply_grants();

COMMIT;
