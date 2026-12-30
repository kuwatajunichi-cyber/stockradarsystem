"""workflow 定義と secret 台帳の静的検査。

python -m stockradar.ops.policy check [--root PATH]
"""
from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import yaml

from stockradar.core.settings import load_config, repo_root
from stockradar.ops.common import EXIT_FAILED, EXIT_INVALID, EXIT_OK
from stockradar.ops.schedule import INPUT_NAMES, Schedule, load_schedule

_REF = re.compile(r"\b(secrets|vars)\.([A-Za-z_][A-Za-z0-9_]*)")
_EXPR = re.compile(r"\$\{\{(.*?)\}\}", re.S)
KINDS = ("secret", "variable", "builtin")


def load_registry() -> dict[str, Any]:
    return load_config("secrets_registry.yaml")


def validate_registry(reg: Mapping[str, Any]) -> list[str]:
    errs = []
    entries = reg.get("entries") or {}
    if not entries:
        errs.append("registry: no entries")
    for name, e in entries.items():
        if not isinstance(e, Mapping) or e.get("kind") not in KINDS:
            errs.append(f"registry: {name}: invalid kind")
            continue
        if not e.get("where") or not e.get("used_by") or not e.get("purpose"):
            errs.append(f"registry: {name}: where, used_by and purpose are required")
        if not isinstance(e.get("required"), bool):
            errs.append(f"registry: {name}: required must be a bool")
    errs += [f"registry: {n} is both active and retired" for n in set(entries) & set(reg.get("retired") or [])]
    return errs


def _conditions(node: Any) -> Iterator[str]:
    """`if:` は ${{ }} なしでも式として評価される。"""
    if isinstance(node, Mapping):
        for k, v in node.items():
            if k == "if" and isinstance(v, str):
                yield v
            else:
                yield from _conditions(v)
    elif isinstance(node, list):
        for v in node:
            yield from _conditions(v)


def referenced(text: str) -> set[tuple[str, str]]:
    """式の中で参照される (secrets|vars, 名前)。"""
    exprs = _EXPR.findall(text)
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        doc = None  # 構文エラーは check_repo が報告する
    exprs += _conditions(doc)
    return {(m.group(1), m.group(2)) for expr in exprs for m in _REF.finditer(expr)}


def check_secrets(texts: Mapping[str, str], reg: Mapping[str, Any], *, require_all: bool = True) -> list[str]:
    """F67: 参照と台帳の一致。"""
    entries, retired = reg.get("entries") or {}, set(reg.get("retired") or [])
    errs: list[str] = []
    seen: set[str] = set()
    for path, text in sorted(texts.items()):
        for ctx, name in sorted(referenced(text)):
            seen.add(name)
            e = entries.get(name)
            if name in retired:
                errs.append(f"{path}: retired secret {name}")
            elif e is None:
                errs.append(f"{path}: {ctx}.{name} is not in secrets_registry.yaml")
            elif "github" not in e.get("where", []):
                errs.append(f"{path}: {name} is not registered for github")
            elif e.get("kind") == "secret" and ctx == "vars":
                errs.append(f"{path}: secret {name} is read from vars")
    if require_all:
        errs += [f"registry: required {n} is not referenced by any workflow" for n, e in sorted(entries.items())
                 if e.get("required") and e.get("kind") == "secret" and "github" in e.get("where", [])
                 and n not in seen]
    return errs


def _triggers(doc: Mapping[Any, Any]) -> dict[str, Any]:
    on = doc.get("on", doc.get(True))  # YAML 1.1 では on が True になる
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return {k: None for k in on}
    return dict(on or {})


def _writes(perms: Any) -> list[str]:
    if perms == "write-all":
        return ["*"]
    return [k for k, v in perms.items() if v == "write"] if isinstance(perms, Mapping) else []


def _steps(doc: Mapping[Any, Any]) -> Iterator[Mapping[str, Any]]:
    for job in (doc.get("jobs") or {}).values():
        yield from (job or {}).get("steps") or []
    yield from (doc.get("runs") or {}).get("steps") or []


def check_artifacts(name: str, doc: Mapping[Any, Any]) -> list[str]:
    """F65: upload-artifact の保持日数。"""
    return [f"{name}: upload-artifact without retention-days" for s in _steps(doc)
            if str(s.get("uses", "")).startswith("actions/upload-artifact")
            and not (s.get("with") or {}).get("retention-days")]


def check_workflow(name: str, doc: Mapping[Any, Any], sched: Schedule) -> list[str]:
    pol = sched.workflow_policy
    errs: list[str] = []
    if name in (pol.get("retired") or []):
        return [f"{name}: retired workflow"]
    on = _triggers(doc)
    jobs = doc.get("jobs") or {}

    if "schedule" in on:  # F56
        if name not in (pol.get("scheduled") or []):
            errs.append(f"{name}: schedule trigger is not allowed")
        elif name == sched.fallback["workflow"]:
            crons = [str((c or {}).get("cron")) for c in on["schedule"] or []]
            if crons != [sched.fallback["cron"]]:
                errs.append(f"{name}: cron must be {sched.fallback['cron']!r}")
    elif name == sched.fallback["workflow"]:
        errs.append(f"{name}: schedule trigger is missing")

    allowed = set((pol.get("write_permissions") or {}).get(name) or [])  # F69
    if doc.get("permissions") is None:
        errs.append(f"{name}: top-level permissions are required")
    errs += [f"{name}: top-level write permission {p}" for p in _writes(doc.get("permissions"))]

    for jid, job in jobs.items():
        job = job or {}
        errs += [f"{name}: job {jid}: write permission {p} is not allowed"
                 for p in _writes(job.get("permissions")) if p not in allowed]
        if "uses" not in job and not job.get("timeout-minutes"):  # F61
            errs.append(f"{name}: job {jid}: timeout-minutes is required")
    errs += check_artifacts(name, doc)

    for j in sched.enabled_jobs():
        if j.workflow != name:
            continue
        inputs = (on.get("workflow_dispatch") or {}).get("inputs") or {}
        errs += [f"{name}: workflow_dispatch input {i} is missing" for i in INPUT_NAMES if i not in inputs]
        title = str(doc.get("run-name") or "")
        if "slot_id" not in title or "[" not in title:
            errs.append(f"{name}: run-name must contain [<slot_id>]")
        conc = [doc.get("concurrency")] + [(x or {}).get("concurrency") for x in jobs.values()]
        if not any(j.concurrency_group in str(c) for c in conc if c):
            errs.append(f"{name}: concurrency group {j.concurrency_group} is missing")
    return errs


def check_repo(root: Path | None = None, *, sched: Schedule | None = None,
               registry: Mapping[str, Any] | None = None) -> list[str]:
    root, sched = root or repo_root(), sched or load_schedule()
    reg = registry if registry is not None else load_registry()
    errs = validate_registry(reg)
    wf_dir = root / ".github" / "workflows"
    texts: dict[str, str] = {}
    present: set[str] = set()
    for p in sorted(wf_dir.iterdir()) if wf_dir.is_dir() else []:
        if p.name.endswith(".disabled"):
            errs.append(f"{p.name}: disabled workflow file must be removed")
        if p.suffix not in (".yml", ".yaml"):
            continue
        present.add(p.name)
        text = texts[p.name] = p.read_text(encoding="utf-8")
        try:
            errs += check_workflow(p.name, yaml.safe_load(text) or {}, sched)
        except yaml.YAMLError as exc:
            errs.append(f"{p.name}: invalid yaml: {exc}")
    for p in sorted((root / ".github" / "actions").glob("**/action.y*ml")):
        rel = p.relative_to(root).as_posix()
        texts[rel] = p.read_text(encoding="utf-8")
        errs += check_artifacts(rel, yaml.safe_load(texts[rel]) or {})
    need = [j.workflow for j in sched.enabled_jobs()] + [sched.fallback["workflow"]]
    errs += [f"{w}: workflow file is missing" for w in need if w not in present]
    return errs + check_secrets(texts, reg)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m stockradar.ops.policy")
    ap.add_argument("command", choices=["check"])
    ap.add_argument("--root", type=Path)
    args = ap.parse_args(argv)
    if args.root and not args.root.is_dir():
        print(f"error: {args.root} is not a directory", file=sys.stderr)
        return EXIT_INVALID
    errs = check_repo(args.root)
    for e in errs:
        print(e, file=sys.stderr)
    print(f"{len(errs)} problem(s)")
    return EXIT_FAILED if errs else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
