"""指標セットを shadow として登録する SQL を作る。DB には接続しない。

生成した SQL は運用者が Supabase の SQL エディタで実行する。同じ SQL の再実行は何も変えない。
有効化は docs/operations/sql/activate_metric_set.sql で行う。
"""
from __future__ import annotations

import json
from typing import Any

from stockradar.core.outcome import PipelineError
from stockradar.metrics.seed_catalog import build_metric_set_seed_payload

_TAG = "$catalog$"

_TEMPLATE = """-- {key} を shadow として登録する（有効化はしない）
BEGIN;
DO $seed$
DECLARE
  p jsonb := {tag}{payload}{tag}::jsonb;
  v_id uuid;
  v_life text;
BEGIN
  INSERT INTO public.metric_definitions (metric_key, display_name, value_type, lifecycle)
  SELECT d.metric_key, d.display_name, d.value_type, d.lifecycle
  FROM jsonb_to_recordset(p->'definitions') AS d(metric_key text, display_name text, value_type text, lifecycle text)
  ON CONFLICT (metric_key) DO NOTHING;

  INSERT INTO public.metric_versions (metric_key, version_label, parameters, required_inputs, min_history_days,
                                      missing_policy, definition_canonical, definition_fingerprint)
  SELECT v.metric_key, v.version_label, v.parameters, v.required_inputs, v.min_history_days,
         v.missing_policy, v.definition_canonical, v.definition_fingerprint
  FROM jsonb_to_recordset(p->'versions') AS v(metric_key text, version_label text, parameters jsonb,
       required_inputs jsonb, min_history_days int, missing_policy jsonb, definition_canonical jsonb,
       definition_fingerprint text)
  ON CONFLICT (metric_key, definition_fingerprint) DO NOTHING;

  INSERT INTO public.metric_set_versions (set_key, lifecycle_status, set_fingerprint, writer_workflow)
  VALUES (p->>'set_key', 'draft', p->>'set_fingerprint', p->>'writer_workflow')
  ON CONFLICT (set_key) DO NOTHING;

  SELECT id, lifecycle_status INTO v_id, v_life FROM public.metric_set_versions
  WHERE set_key = p->>'set_key' AND set_fingerprint = p->>'set_fingerprint' FOR UPDATE;
  IF v_id IS NULL THEN
    RAISE EXCEPTION 'set_key exists with another fingerprint';
  END IF;
  IF v_life = 'draft' THEN
    INSERT INTO public.metric_set_members (metric_set_version_id, metric_version_id, ordinal)
    SELECT v_id, mv.id, m.ordinal
    FROM jsonb_to_recordset(p->'members') AS m(metric_key text, definition_fingerprint text, ordinal int)
    JOIN public.metric_versions mv USING (metric_key, definition_fingerprint)
    ON CONFLICT (metric_set_version_id, ordinal) DO NOTHING;
    PERFORM public.transition_metric_set(v_id, 'draft', 'shadow');
  END IF;
  IF (SELECT count(*) FROM public.metric_set_members WHERE metric_set_version_id = v_id)
     <> jsonb_array_length(p->'members') THEN
    RAISE EXCEPTION 'member count mismatch';
  END IF;
END
$seed$;
COMMIT;
SELECT id, set_key, lifecycle_status FROM public.metric_set_versions WHERE set_key = '{key}';
"""


def render(payload: dict[str, Any]) -> str:
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    if _TAG in body or "$seed$" in body:
        raise PipelineError("invalid_request", "catalog contains a reserved quoting tag")
    return _TEMPLATE.format(key=payload["set_key"], tag=_TAG, payload=body)


def seed_sql(catalog: Any) -> str:
    return render(build_metric_set_seed_payload(catalog.spec))
