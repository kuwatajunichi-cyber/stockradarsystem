"""実行経路のコマンド。workflow と手元の実行が同じ入口を使う。

終了コード: 0 成功・縮退、1 入力不正・事前検査失敗、2 その他の失敗。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from stockradar.core import calendar, interrupt
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.ops.common import emit, setup_logging
from stockradar.pipeline import checks, daily, guard, jobs, lifecycle, maintenance, migrate, preflight, production, regenerate, releases, runner
from stockradar.pipeline.context import BUNDLE, SNAPSHOT, Deps, aggregate, error_outcome, jsonable, parse_day

WORKFLOWS = {"daily": "daily.yml", "patch": "daily_universe_patch.yml", "monthly": "monthly.yml",
             "maintenance": "maintenance.yml"}
MANUAL = {"regenerate": "regenerate.yml", "backfill": "derived_backfill.yml"}
REGEN_ACTIONS = ("regenerate", "correct", "restore", "migrate-import", "migrate-build", "migrate-rebuild", "migrate-complete")
_TRUE = ("1", "true", "yes")


@dataclass
class Runtime:
    """差し替え可能な実行環境。"""

    open_store: Callable[[], Any] = production.open_store
    build: Callable[..., Deps] = production.build
    legacy: Callable[[Any], Any] = production.legacy
    releases: Callable[[], Any] = releases.GhReleases
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)  # noqa: E731
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)
    notifier: Any = None
    check_env: Mapping[str, str] | None = None  # 事前検査と保守に渡す環境変数（None は os.environ）
    job_kw: dict[str, Any] = field(default_factory=dict)
    controller: Callable[[], interrupt.Controller] = interrupt.Controller  # 取消と内部期限の制御
    _store: Any = None

    def store(self) -> Any:
        if self._store is None:
            self._store = self.open_store()
        return self._store

    @property
    def in_actions(self) -> bool:
        return bool(self.env.get("GITHUB_RUN_ID"))

    def run_env(self, workflow: str) -> runner.RunEnv:
        if self.in_actions:
            return runner.RunEnv.from_env(workflow, self.env)
        return runner.RunEnv(workflow, 0, 1, "local")

    def key(self, env: runner.RunEnv) -> str:
        return env.key if env.github_run_id else f"local-{uuid.uuid4().hex[:12]}"


def _flag(v: str) -> bool:
    return str(v).strip().lower() in _TRUE


def _int(v: str | None, name: str) -> int | None:
    if v is None or not str(v).strip():
        return None
    try:
        n = int(str(v).strip())
    except ValueError:
        raise PipelineError("invalid_request", f"{name} must be an integer") from None
    if n < 1:
        raise PipelineError("invalid_request", f"{name} must be positive")
    return n


def _need_day(v: str | None) -> date:
    d = parse_day(v)
    if d is None:
        raise PipelineError("invalid_request", "date is required")
    return d


def _approval(v: str | None, day: date) -> dict[str, Any] | None:
    n = _int(v, "approve_exclusions")
    return {"date": day.isoformat(), "max_count": n} if n else None


def _emit(rt: Runtime, out: Outcome) -> int:
    out = Outcome.of(out.reasons, **jsonable(out.detail))
    summary = rt.env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"### {out.status}: {', '.join(out.reasons)}\n\n```json\n"
                     f"{json.dumps(out.detail, ensure_ascii=False, indent=1)[:20000]}\n```\n")
    return emit(out)


# ---------------------------------------------------------------- 予定ジョブ

def _only(a: argparse.Namespace) -> list[str]:
    return [t for t in (a.only or "").replace(",", " ").split() if t]


def _adhoc(a: argparse.Namespace) -> bool:
    """一部のタスクだけを動かす保守は、その日の枠を完了扱いにしない。"""
    return a.job == "maintenance" and bool(_only(a))


def _begin(rt: Runtime, a: argparse.Namespace, s: lifecycle.Session,
           extra: Callable[[runner.RunState], Any], detached: bool) -> runner.RunState:
    def check(store: Any, st: runner.RunState) -> Outcome:
        deps = s.deps(rt.build(store, run_key=rt.key(s.env), price_attempt=st.price_attempt))
        return preflight.check(deps, s.env.workflow, day=st.date, mode=st.mode, env=rt.check_env,
                               extra=lambda: extra(st))

    return runner.begin(rt.store, s.env, slot_id=a.slot_id, run_date=a.run_date, mode=a.mode, now=rt.now(),
                        preflight=check, notifier=rt.notifier, detached=detached, adhoc=s.state.adhoc,
                        st=s.state, track=s.track)


def cmd_run(rt: Runtime, a: argparse.Namespace) -> int:
    env = rt.run_env(WORKFLOWS[a.job])
    if not rt.in_actions and a.mode != "replay":
        raise PipelineError("invalid_request", "outside GitHub Actions only --mode replay is allowed")
    only = _only(a)

    def extra(st: runner.RunState) -> None:
        _approval(a.approve_exclusions, st.date)
        if a.job == "maintenance":
            from stockradar.ops.schedule import load_schedule
            load_schedule().cleanup_dry_run(st.slot_id, a.cleanup or None)

    detached = (a.job == "monthly" and bool(a.replace)) or (a.job == "patch" and a.force)
    init = runner.initial(env, slot_id=a.slot_id, run_date=a.run_date, mode=a.mode, adhoc=_adhoc(a))
    with lifecycle.Session(env, rt.env, init, rt.now(), rt.controller()).open(a.job) as s:
        def body() -> Outcome | None:
            st = _begin(rt, a, s, extra, detached)
            if not st.proceed:
                return None
            deps = s.deps(rt.build(rt.store(), run_key=rt.key(env), price_attempt=st.price_attempt))
            if a.job == "daily":
                return daily.run_daily(deps, st.date, st.mode, approval=_approval(a.approve_exclusions, st.date))
            if a.job == "patch":
                return jobs.run_patch(deps, st.date, st.mode, **({"force": True} if a.force else {}), **rt.job_kw)
            if a.job == "monthly":
                return jobs.run_monthly(deps, st.date, st.mode, approve=a.approve, replace=a.replace, **rt.job_kw)
            return maintenance.run_maintenance(deps, st.date, st.mode, slot_id=st.slot_id, cleanup=a.cleanup,
                                               force=a.force, only=only or None, env=rt.check_env, **rt.job_kw)

        return _emit(rt, s.finish(rt.store, s.run(body), now=rt.now(), notifier=rt.notifier))


def cmd_close(rt: Runtime, a: argparse.Namespace) -> int:
    scheduled = a.job in WORKFLOWS
    env = rt.run_env({**WORKFLOWS, **MANUAL}[a.job])
    return _emit(rt, lifecycle.close(
        rt.store, env, rt.env, scheduled=scheduled, now=rt.now(), cancelled=a.cancelled, step=a.step,
        step_minutes=_int(a.step_minutes, "step_minutes"), slot_id=a.slot_id, run_date=a.run_date,
        mode=a.mode, adhoc=_adhoc(a), notifier=rt.notifier))


# ---------------------------------------------------------------- 手動ジョブ

def _manual(rt: Runtime, workflow: str, name: str, apply: bool, body: Callable[[Deps], Outcome], *,
            validate: Callable[[Deps], Any], need_stores: bool | None = None) -> int:
    env = rt.run_env(workflow)
    mode = name if apply else f"{name}:dry_run"
    st = runner.RunState(name, "", mode, adhoc=True)
    if apply and rt.in_actions and env.ref != "refs/heads/main":
        lifecycle.skip(env, rt.env, st, rt.now())
        raise PipelineError("invalid_request", "--apply is allowed only on main")
    with lifecycle.Session(env, rt.env, st, rt.now(), rt.controller()).open() as s:
        def run() -> Outcome:
            store = rt.store()
            if rt.in_actions:
                with interrupt.commit():
                    st.run_id = store.start_run(workflow, env.github_run_id, env.attempt, None, mode, None)
                    s.track()
            deps = s.deps(rt.build(store, run_key=rt.key(env)))
            out = preflight.check(deps, workflow, mode="normal" if apply else "replay", env=rt.check_env,
                                  need_stores=need_stores, extra=lambda: validate(deps))
            return out if out.failed else body(deps)

        return _emit(rt, s.finish(rt.store, s.run(run), now=rt.now()))


def _require(**values: Any) -> None:
    missing = [k for k, v in values.items() if not v]
    if missing:
        raise PipelineError("invalid_request", f"required: {', '.join(missing)}")


def cmd_regenerate(rt: Runtime, a: argparse.Namespace) -> int:
    act, apply = a.action, a.apply
    need: bool | None = None
    if act == "regenerate":
        def validate(d: Deps) -> Any:
            return regenerate.select_days(d, parse_day(a.start), parse_day(a.end), _int(a.limit, "limit"))

        def body(d: Deps) -> Outcome:
            return regenerate.regenerate(d, parse_day(a.start), parse_day(a.end), _int(a.limit, "limit"),
                                         dry_run=not apply)
    elif act == "correct":
        def validate(d: Deps) -> Any:
            _require(date=a.date, expected=a.expected)
            return _approval(a.approve_exclusions, _need_day(a.date))

        def body(d: Deps) -> Outcome:
            day = _need_day(a.date)
            if not apply:
                cur = d.store.get("daily_input", day.isoformat())
                if cur is None or cur.sha256 != a.expected:
                    return Outcome.of(["storage_conflict"], error="expected digest does not match")
                return Outcome.of(["replay_only"], day=day.isoformat(), current=cur.sha256)
            return regenerate.correct(d, day, a.expected, approval=_approval(a.approve_exclusions, day),
                                      refresh_prices=not a.keep_prices)
    elif act == "restore":
        need = False

        def validate(d: Deps) -> Any:
            _require(generation=a.generation, expected=a.expected)

        def body(d: Deps) -> Outcome:
            if not apply:
                return Outcome.of(["replay_only"], generation=a.generation)
            return regenerate.restore_bundle(d, a.generation, a.expected)
    else:
        need = False

        def validate(d: Deps) -> Any:
            if act == "migrate-import" and a.releases and not Path(a.releases).is_dir():
                raise PipelineError("invalid_request", "release directory not found")
            if act == "migrate-rebuild":
                _require(expected=a.expected)

        def body(d: Deps) -> Outcome:
            src = guard.guard_legacy(rt.legacy(d.store))
            if act == "migrate-import":
                return migrate.import_legacy(d, src, Path(a.releases) if a.releases else None, dry_run=not apply)
            if act == "migrate-rebuild":
                return migrate.rebuild_stores(d, src, a.expected, dry_run=not apply)
            fn = migrate.build_stores if act == "migrate-build" else migrate.complete
            return fn(d, src, dry_run=not apply)
    return _manual(rt, "regenerate.yml", act, apply, body, validate=validate, need_stores=need)


def cmd_backfill(rt: Runtime, a: argparse.Namespace) -> int:
    def args() -> tuple[str, date | None, date | None]:
        return a.set_id, parse_day(a.start), parse_day(a.end)

    return _manual(rt, "derived_backfill.yml", "backfill", a.apply,
                   lambda d: regenerate.backfill(d, *args(), dry_run=not a.apply),
                   validate=lambda d: regenerate.backfill_days(d, *args()))


def cmd_prune_releases(rt: Runtime, a: argparse.Namespace) -> int:
    store = rt.store()
    return _emit(rt, releases.prune(store, rt.legacy(store), rt.releases(), dry_run=not a.apply))


# ---------------------------------------------------------------- 読取

def _local(rt: Runtime) -> Deps:
    return rt.build(rt.store(), run_key=rt.key(rt.run_env("cli.yml")))


def cmd_preflight(rt: Runtime, a: argparse.Namespace) -> int:
    names = [a.workflow] if a.workflow else list(preflight.SOURCES)
    if a.live:
        deps = _local(rt)
        res: dict[str, Outcome | None] = {n: preflight.check(deps, n, env=rt.check_env) for n in names}
    else:
        today = parse_day(a.today) or calendar.today_jst(rt.now())
        res = {n: preflight.static(n, today=today, env=rt.check_env) for n in names}
    return _emit(rt, aggregate(res))


def cmd_projection(rt: Runtime, a: argparse.Namespace) -> int:
    codes = [c for c in (a.codes or "").split(",") if c] or None
    return _emit(rt, checks.export_projection(_local(rt), Path(a.out), parse_day(a.start), parse_day(a.end), codes))


def cmd_status(rt: Runtime, a: argparse.Namespace) -> int:
    """訂正に必要な digest と欠損を表示する。"""
    deps = _local(rt)
    ms = deps.store.active_set()
    day = parse_day(a.date)
    if day is None:
        stores = {k: o.sha256 for k in ("price_store", "index_store") if (o := deps.store.get(k, "current"))}
        return _emit(rt, Outcome.of(set_id=ms.id, stores=stores,
                                    gaps=checks.find_gaps(deps, calendar.prev_session(deps.today)),
                                    pending_regeneration=[d.isoformat() for d in regenerate.pending_days(deps)]))
    info: dict[str, Any] = {"day": day.isoformat(), "set_id": ms.id}
    for kind, slot in (("daily_input", day.isoformat()), ("legacy_input", day.isoformat()),
                       ("monthly", f"{day:%Y-%m}"), ("monthly_candidate", f"{day:%Y-%m}")):
        o = deps.store.get(kind, slot)
        if o:
            info[kind] = {"id": o.id, "sha256": o.sha256, "reasons": o.meta.get("reasons")}
    for p in (SNAPSHOT, BUNDLE):
        g = deps.store.generation(ms.id, day, p)
        if g:
            info[p] = {"id": g.id, "digest": g.digest, "input_id": g.input_id}
    return _emit(rt, Outcome.of(**info))


def cmd_fetch(rt: Runtime, a: argparse.Namespace) -> int:
    store = rt.store()
    o = store.get(a.kind, a.slot)
    if o is None:
        raise PipelineError("invalid_request", f"{a.kind}/{a.slot} does not exist")
    Path(a.out).write_bytes(store.read(o))
    return _emit(rt, Outcome.of(id=o.id, sha256=o.sha256, size=o.size))


def cmd_catalog_sql(rt: Runtime, a: argparse.Namespace) -> int:
    """指標セットを shadow として登録する SQL を書き出す。"""
    from stockradar.engine.api import resolve_catalog
    from stockradar.pipeline.catalog_sql import seed_sql

    cat = resolve_catalog(a.fingerprint)
    Path(a.out).write_text(seed_sql(cat), encoding="utf-8", newline="\n")
    return _emit(rt, Outcome.of(set_key=cat.set_key, members=len(cat.metric_keys), file=Path(a.out).name))


# ---------------------------------------------------------------- 引数

def _bool(p: argparse.ArgumentParser, name: str, help_: str = "") -> None:
    """--x と --x=true（workflow 入力をそのまま渡す形）の両方を受ける。"""
    p.add_argument(name, nargs="?", const=True, default=False, type=_flag, help=help_)


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="stockradar", description="Stock Radar の実行入口")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def cmd(name: str, fn: Callable[[Runtime, argparse.Namespace], int], help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_)
        p.set_defaults(fn=fn)
        return p

    def slot(p: argparse.ArgumentParser) -> None:
        p.add_argument("--slot-id", default="")
        p.add_argument("--run-date", default="")
        p.add_argument("--mode", default="")
        p.add_argument("--approve-exclusions", default="", help="この日に限り許す除外件数")

    p = cmd("run", cmd_run, "予定ジョブを 1 プロセスで実行する")
    p.add_argument("job", choices=list(WORKFLOWS))
    slot(p)
    p.add_argument("--approve", default="", help="monthly: 承認する候補の sha256")
    p.add_argument("--replace", default="", help="monthly: 置き換える確定済み月次の sha256")
    p.add_argument("--cleanup", default="", help="maintenance: apply / dry_run")
    p.add_argument("--only", default="", help="maintenance: 実行するタスク")
    _bool(p, "--force", "patch: 作り直す / maintenance: 周期を無視する")

    p = cmd("close", cmd_close, "同じジョブで閉じ損ねた実行を閉じる")
    p.add_argument("job", choices=[*WORKFLOWS, *MANUAL])
    for n in ("slot-id", "run-date", "mode", "only"):
        p.add_argument(f"--{n}", default="")
    p.add_argument("--step", default="", help="本処理ステップの結果")
    p.add_argument("--step-minutes", default="", help="本処理ステップの制限時間（分）")
    _bool(p, "--cancelled")


    p = cmd("regenerate", cmd_regenerate, "再生成・訂正・移行（既定は試行）")
    p.add_argument("action", choices=REGEN_ACTIONS)
    for n in ("start", "end", "limit", "date", "expected", "generation", "releases", "approve-exclusions"):
        p.add_argument(f"--{n}", default="")
    _bool(p, "--keep-prices", "correct: 価格を取り直さない")
    _bool(p, "--apply")

    p = cmd("backfill", cmd_backfill, "shadow セットの snapshot を作る（既定は試行）")
    p.add_argument("--set-id", default="")
    p.add_argument("--start", default="")
    p.add_argument("--end", default="")
    _bool(p, "--apply")

    _bool(cmd("prune-releases", cmd_prune_releases, "退避済みの daily-* release を削除する（既定は試行）"), "--apply")

    p = cmd("preflight", cmd_preflight, "事前検査")
    p.add_argument("workflow", nargs="?", default="")
    p.add_argument("--today", default="")
    _bool(p, "--live")

    p = cmd("projection", cmd_projection, "履歴投影を書き出す")
    p.add_argument("--out", required=True)
    for n in ("start", "end", "codes"):
        p.add_argument(f"--{n}", default="")

    cmd("status", cmd_status, "欠損と digest を表示する").add_argument("--date", default="")
    p = cmd("fetch", cmd_fetch, "保存物を取り出す")
    for n in ("kind", "slot", "out"):
        p.add_argument(n)
    p = cmd("catalog-sql", cmd_catalog_sql, "指標セット登録用の SQL を書き出す")
    p.add_argument("fingerprint")
    p.add_argument("--out", required=True)
    return ap


def main(argv: list[str] | None = None, rt: Runtime | None = None) -> int:
    a = parser().parse_args(argv)
    if rt is None:
        setup_logging()
        production.load_local_env()
        rt = Runtime()
    try:
        return a.fn(rt, a)
    except Exception as exc:
        return _emit(rt, error_outcome(exc))


if __name__ == "__main__":
    sys.exit(main())
