-- ADR-006 K8: Web バンドルの物理キーを行の値から組み立てた形に限定する。
-- derived-web-asof/metric-set=<id>/benchmark=<b>/as-of=<d>/generation=<g>/bundle-sha256=<h>.json.gz
-- 形式は常に検査し、ハッシュ一致は byte_sha256 があるときだけ、ハッシュ必須は committed のときだけ。
-- status の値域は変更しない（superseded / purging / purged は 031-039 の担当）。
-- 書込みロールに関数の実行権限を要求しないよう、式は制約に直接書く。

BEGIN;

ALTER TABLE public.derived_object_index
  DROP CONSTRAINT IF EXISTS derived_object_web_asof_key_check;
ALTER TABLE public.derived_object_index
  ADD CONSTRAINT derived_object_web_asof_key_check CHECK (
    object_kind <> 'web_asof_bundle'
    OR COALESCE(
      benchmark IN ('topix', 'nikkei')
      AND (status <> 'committed' OR byte_sha256 IS NOT NULL)
      AND object_key ~ (
        '^derived-web-asof/metric-set=' || metric_set_version_id::text
        || '/benchmark=' || benchmark
        || '/as-of=' || lpad(extract(year FROM trade_date)::integer::text, 4, '0')
        || '-' || lpad(extract(month FROM trade_date)::integer::text, 2, '0')
        || '-' || lpad(extract(day FROM trade_date)::integer::text, 2, '0')
        || '/generation=' || generation_id::text
        || '/bundle-sha256=' || COALESCE(byte_sha256, '[0-9a-f]{64}')
        || '\.json\.gz$'
      ),
      false
    )
  ) NOT VALID;

COMMIT;

ALTER TABLE public.derived_object_index VALIDATE CONSTRAINT derived_object_web_asof_key_check;
