-- 容量の実測、削除処理、一回限りの削除、状態の印を新しい順に並べる。
SELECT * FROM (
  (SELECT measured_at AS at, 'audit' AS source,
          jsonb_build_object('total_bytes', total_bytes, 'unindexed_bytes', unindexed_bytes,
                             'objects', object_count, 'summary', summary) AS detail
   FROM public.storage_audits ORDER BY measured_at DESC LIMIT 10)
  UNION ALL
  (SELECT started_at, 'gc:' || source,
          jsonb_build_object('finished_at', finished_at, 'planned', planned, 'purged', purged, 'failed', failed,
                             'skipped', skipped, 'purged_bytes', purged_bytes, 'detail', detail)
   FROM public.storage_gc_runs ORDER BY started_at DESC LIMIT 20)
  UNION ALL
  (SELECT approved_at, 'cleanup:' || scope,
          jsonb_build_object('manifest_sha256', manifest_sha256, 'finished_at', finished_at, 'result', result)
   FROM public.storage_cleanup_runs ORDER BY approved_at DESC LIMIT 10)
  UNION ALL
  SELECT set_at, 'marker:' || name, value FROM public.storage_markers
) h
ORDER BY at DESC;
