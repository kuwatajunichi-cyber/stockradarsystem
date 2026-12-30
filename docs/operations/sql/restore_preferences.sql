-- 利用者設定を、履歴 <history_id> の変更前の内容に戻す。
-- <expected_revision> には preferences_history.sql の current_revision を入れる。
-- その後に別の変更が入っていれば何も変えない。復元自体も履歴に残る。
DO $restore$
DECLARE
  v_user uuid := '<user_id>';
  v_history bigint := '<history_id>';
  v_expected bigint := '<expected_revision>';
  v_bag jsonb;
  v_res jsonb;
BEGIN
  SELECT prev_bag INTO v_bag FROM public.user_preferences_history WHERE id = v_history AND user_id = v_user;
  IF v_bag IS NULL THEN
    RAISE EXCEPTION 'history % not found for this user', v_history;
  END IF;
  v_res := public.commit_user_preferences(v_user, v_expected, gen_random_uuid(), v_bag, 'ops');
  IF v_res->>'status' IS DISTINCT FROM 'applied' THEN
    RAISE EXCEPTION 'restore refused: %', v_res - 'bag';
  END IF;
END
$restore$;
