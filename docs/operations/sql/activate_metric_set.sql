-- 有効な指標セットを切り替える。<current_set_id> と <new_set_id> を置き換える。
-- 現行の全 snapshot 日について新セットの snapshot が揃っていなければ何も変えない。
-- 旧セットへ戻すときは同じ SQL で新旧を入れ替え、v_require_coverage を false にする。
-- 切替後は regenerate で入力・公開物・バンドルを作り直す。同じ内容の再実行は何も変えない。
DO $activate$
DECLARE
  v_current uuid := '<current_set_id>';
  v_new uuid := '<new_set_id>';
  v_require_coverage boolean := true;
  v_active uuid;
  v_missing bigint;
BEGIN
  SELECT metric_set_version_id INTO v_active FROM public.active_metric_set
  WHERE pointer_key = 'default' FOR UPDATE;
  IF v_active = v_new THEN
    RAISE NOTICE 'already active';
    RETURN;
  END IF;
  IF v_active IS DISTINCT FROM v_current THEN
    RAISE EXCEPTION 'active set is %, not %', v_active, v_current;
  END IF;
  IF EXISTS (SELECT 1 FROM public.runs WHERE status = 'running' AND started_at_utc > now() - interval '48 hours') THEN
    RAISE EXCEPTION 'a run is in progress';
  END IF;
  IF v_require_coverage THEN
    SELECT count(*) INTO v_missing FROM public.derived_generation_runs o
    WHERE o.metric_set_version_id = v_current AND o.status = 'committed' AND o.store_profile = 'snapshot_only'
      AND NOT EXISTS (SELECT 1 FROM public.derived_generation_runs n
                      WHERE n.metric_set_version_id = v_new AND n.status = 'committed'
                        AND n.store_profile = 'snapshot_only' AND n.trade_date = o.trade_date);
    IF v_missing > 0 THEN
      RAISE EXCEPTION '% days have no snapshot in the new set; run derived_backfill first', v_missing;
    END IF;
  END IF;
  PERFORM public.activate_metric_set_cas(v_current, v_new, 'runbook', NULL);
END
$activate$;
