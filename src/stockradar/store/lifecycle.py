"""保持台帳（config/storage_lifecycle.yaml）の読込・検査と容量予測。

`python -m stockradar.store.lifecycle` で検査と予測を実行する（CI の容量ゲートと同じ判定）。
"""
from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

from stockradar.core.settings import load_config, repo_root
from stockradar.store import rules
from stockradar.store.api import StorageError

CONFIG = "storage_lifecycle.yaml"
GB = 1_000_000_000
MB = 1_000_000

DERIVED_PREFIXES = {"snapshot_only": "derived-snapshots/", "web_asof": "derived-web-asof/"}
COMPRESSIONS = {"none", "gzip", "zip", "parquet"}
RETENTIONS = {"current", "days", "sessions", "months"}
TABLE_RETENTIONS = {"forever", "lifecycle", "with_parent", "days", "keep", "user", "legacy", "expiry"}
# store_prune が直接扱う表。これ以外の days / keep は storage_retention_extra への登録が要る。
BUILTIN_PRUNE = {"runs", "derived_generation_runs", "storage_gc_runs", "storage_audits", "download_grants"}


def load() -> dict[str, Any]:
    return load_config(CONFIG)


# ---------------------------------------------------------------- 保持規則

def month_cutoff(today: date, months: int) -> date:
    """当月 + months か月を残すときの最初の日。"""
    idx = today.year * 12 + today.month - 1 - months
    return date(idx // 12, idx % 12 + 1, 1)


def retention_days(ret: Mapping[str, Any]) -> float:
    """最短でも保証される保持日数（暦日）。"""
    kind = ret["type"]
    if kind == "current":
        return float("inf")
    if kind == "days":
        return float(ret["days"])
    if kind == "sessions":
        return float(ret.get("shrink_sessions", ret["sessions"])) * 365 / 250
    if kind == "months":
        return float(ret["months"]) * 30
    raise ValueError(f"unknown retention type: {kind}")


def retention_sessions(ret: Mapping[str, Any], per_year: int) -> float:
    """保持される営業日数の上限側の見積り。"""
    kind = ret["type"]
    if kind == "days":
        return round(float(ret["days"]) / 365.25 * per_year)
    if kind == "sessions":
        return float(ret["sessions"])
    if kind == "months":
        return (float(ret["months"]) + 1) * per_year / 12 + 2  # 4 か月で約 85 営業日
    return float("inf")


# ---------------------------------------------------------------- キーの分類

@dataclass(frozen=True)
class Owner:
    section: str  # objects | derived | mirrors | legacy
    name: str
    prefix: str


@lru_cache(maxsize=1)
def _owners_default() -> tuple[Owner, ...]:
    return owners(load())


def owners(cfg: Mapping[str, Any]) -> tuple[Owner, ...]:
    """長い prefix を先に並べる。"""
    out = [Owner(s, n, e["prefix"]) for s in ("objects", "derived", "mirrors", "legacy")
           for n, e in (cfg.get(s) or {}).items()]
    return tuple(sorted(out, key=lambda o: (-len(o.prefix), o.name)))


def classify(key: str, cfg: Mapping[str, Any] | None = None) -> Owner | None:
    for o in (_owners_default() if cfg is None else owners(cfg)):
        if key.startswith(o.prefix):
            return o
    return None


def check_writable(key: str, cfg: Mapping[str, Any] | None = None) -> Owner:
    """台帳に登録された管理領域のキーだけを通す。"""
    o = classify(key, cfg)
    if o is None or o.section not in ("objects", "derived"):
        raise StorageError(f"write to unregistered prefix refused: {key[:120]}")
    return o


def mirror_key(key: str, cfg: Mapping[str, Any] | None = None) -> str:
    """論理・物理どちらのミラーキーも物理キーに直す。"""
    c = cfg or load()
    root, sep, rest = key.partition("/")
    aliases = c["mirror_aliases"]
    phys = aliases.get(root, root)
    if not sep or not rest or phys not in aliases.values():
        raise StorageError(f"not a mirror key: {key[:120]}")
    return f"{phys}/{rest}"


def environment_prefix(env: str | None, cfg: Mapping[str, Any] | None = None) -> tuple[str, str]:
    c = cfg or load()
    name = env or c["default_environment"]
    entry = c["environments"].get(name)
    if entry is None:
        raise StorageError(f"unknown storage environment: {name}")
    prefix = str(entry.get("prefix") or "").strip().strip("/")
    if not prefix:
        raise StorageError(f"empty storage prefix for environment {name}")
    return name, prefix


def entry(section: str, kind: str, cfg: Mapping[str, Any] | None = None) -> Mapping[str, Any] | None:
    c = cfg or load()
    return c["derived" if section == "generations" else "objects"].get(kind)


def check_content(kind: str, data: bytes, cfg: Mapping[str, Any] | None = None) -> None:
    e = (cfg or load())["objects"].get(kind)
    if e is None:
        raise StorageError(f"unregistered storage kind: {kind}")
    if e.get("require_compression") and e["compression"] == "gzip" and data[:2] != b"\x1f\x8b":
        raise StorageError(f"{kind} must be gzip compressed")


def prune_rules(cfg: Mapping[str, Any] | None = None) -> dict[str, int]:
    out = {}
    for name, t in (cfg or load())["tables"].items():
        if t["retention"] in ("days", "keep"):
            out[name] = int(t[t["retention"]])
    return out


# ---------------------------------------------------------------- 検査

_CREATE = re.compile(r"\bcreate\s+(?:unlogged\s+)?table\s+(?:if\s+not\s+exists\s+)?(?:\"?public\"?\.)?\"?([a-z_][a-z0-9_]*)\"?\s*\(",
                     re.I)
_DROP = re.compile(r"\bdrop\s+table\s+(?:if\s+exists\s+)?(?:\"?public\"?\.)?\"?([a-z_][a-z0-9_]*)\"?", re.I)
_ANY_DDL = re.compile(f"(?P<c>{_CREATE.pattern})|(?P<d>{_DROP.pattern})", re.I)


def _strip_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", re.sub(r"/\*.*?\*/", "", sql, flags=re.S))


def discover_tables(directory: Path | None = None) -> set[str]:
    """全 migration から public の表を集める。"""
    d = directory or repo_root() / "supabase" / "migrations"
    tables: set[str] = set()
    for f in sorted(d.glob("*.sql")):
        for m in _ANY_DDL.finditer(_strip_comments(f.read_text(encoding="utf-8"))):
            if m.group("c"):
                tables.add(m.group(2).lower())
            else:
                tables.discard(m.group(4).lower())
    return tables


def extra_retention_tables(directory: Path | None = None) -> set[str]:
    d = directory or repo_root() / "supabase" / "migrations"
    out: set[str] = set()
    for f in sorted(d.glob("*.sql")):
        sql = _strip_comments(f.read_text(encoding="utf-8"))
        for stmt in re.findall(r"insert\s+into\s+(?:public\.)?storage_retention_extra\b(.*?);", sql, re.I | re.S):
            out |= set(re.findall(r"\(\s*'([a-z_][a-z0-9_]*)'\s*,", stmt))
    return out


def validate(cfg: Mapping[str, Any], tables: Iterable[str] | None = None,
             extra: Iterable[str] | None = None) -> list[str]:
    """問題の一覧。空なら合格。"""
    errs: list[str] = []
    envs = cfg.get("environments") or {}
    prefixes = [str((e or {}).get("prefix") or "").strip("/") for e in envs.values()]
    if cfg.get("default_environment") not in envs:
        errs.append("default_environment is not defined")
    if any(not p for p in prefixes) or len(set(prefixes)) != len(prefixes):
        errs.append("environment prefixes must be non-empty and unique")

    objs = cfg.get("objects") or {}
    for kind, (prefix, _) in rules.KINDS.items():
        if kind not in objs:
            errs.append(f"objects.{kind}: missing")
        elif objs[kind].get("prefix") != prefix:
            errs.append(f"objects.{kind}: prefix differs from rules.KINDS")
    errs += [f"objects.{k}: unknown kind" for k in objs if k not in rules.KINDS]
    der = cfg.get("derived") or {}
    if {k: v.get("prefix") for k, v in der.items()} != DERIVED_PREFIXES or set(der) != set(rules.PROFILE_PARTS):
        errs.append("derived: profiles or prefixes differ from rules")
    mirrors = {e.get("prefix") for e in (cfg.get("mirrors") or {}).values()}
    if mirrors != {f"{p}/" for p in (cfg.get("mirror_aliases") or {}).values()}:
        errs.append("mirrors: prefixes differ from mirror_aliases")

    seen: dict[str, str] = {}
    for section in ("objects", "derived", "mirrors", "legacy"):
        for name, e in (cfg.get(section) or {}).items():
            where = f"{section}.{name}"
            p = e.get("prefix") or ""
            if not p or p.startswith("/"):
                errs.append(f"{where}: invalid prefix")
            if p in seen:
                errs.append(f"{where}: prefix duplicates {seen[p]}")
            seen[p] = where
            if section == "legacy":
                if e.get("disposal") not in ("gc", "cleanup"):
                    errs.append(f"{where}: invalid disposal")
                if e.get("disposal") == "gc" and (e.get("retention") or {}).get("type") not in ("days", "months"):
                    errs.append(f"{where}: gc disposal requires retention")
                continue
            errs += [f"{where}: {x}" for x in _validate_entry(e)]

    reg = cfg.get("tables") or {}
    for name, t in reg.items():
        r = t.get("retention")
        if r not in TABLE_RETENTIONS or not t.get("owner"):
            errs.append(f"tables.{name}: invalid owner or retention")
        elif r in ("days", "keep") and not (isinstance(t.get(r), int) and t[r] > 0):
            errs.append(f"tables.{name}: {r} must be a positive integer")
        elif r in ("days", "keep") and extra is not None and name not in BUILTIN_PRUNE | set(extra):
            errs.append(f"tables.{name}: add a row to storage_retention_extra in its migration")
    if tables is not None:
        found = set(tables)
        errs += [f"tables.{t}: table created by a migration is not registered" for t in sorted(found - set(reg))]
        errs += [f"tables.{t}: registered table does not exist" for t in sorted(set(reg) - found)
                 if not reg[t].get("optional")]

    gc = cfg.get("gc") or {}
    for k in ("max_items", "max_bytes", "backlog_batch", "backlog_max_bytes", "backlog_ceiling", "chunk",
              "pending_expiry_hours", "orphan_grace_days", "overdue_days"):
        if not isinstance(gc.get(k), int) or gc[k] <= 0:
            errs.append(f"gc.{k}: must be a positive integer")
    if gc.get("chunk", 0) > 1000:
        errs.append("gc.chunk: at most 1000")
    # DB 側に固定した値との一致。
    for k, v in (("purged_row_days", 90), ("soft_ref_days", 92), ("running_protect_hours", 48)):
        if gc.get(k) != v:
            errs.append(f"gc.{k}: must be {v} (fixed in SQL)")
    cap = cfg.get("capacity") or {}
    if not 0 < cap.get("warn_gb", 0) < cap.get("shrink_gb", 0):
        errs.append("capacity: warn_gb must be below shrink_gb")
    return errs


def _validate_entry(e: Mapping[str, Any]) -> list[str]:
    errs = [f"{k} missing" for k in ("owner", "readers", "retention", "grace_days", "max_delete",
                                     "compression", "cost") if k not in e]
    if errs:
        return errs
    ret = e["retention"]
    if ret.get("type") not in RETENTIONS:
        return ["invalid retention type"]
    need = {"days": "days", "sessions": "sessions", "months": "months"}.get(ret["type"])
    if need and not (isinstance(ret.get(need), int) and ret[need] > 0):
        return [f"retention.{need} must be a positive integer"]
    if ret["type"] == "days" and ret.get("basis") not in ("slot", "created"):
        errs.append("retention.basis must be slot or created")
    if "shrink_sessions" in ret and not 0 < ret["shrink_sessions"] <= ret["sessions"]:
        errs.append("invalid shrink_sessions")
    if e["compression"] not in COMPRESSIONS:
        errs.append("invalid compression")
    if not e.get("managed_by") and e["grace_days"] < 1:
        errs.append("grace_days must be at least 1")
    limit = retention_days(ret)
    errs += [f"reader {r} needs {d} days but retention is {limit:.0f}"
             for r, d in e["readers"].items() if d > limit]
    cost = e["cost"]
    if cost.get("per") not in ("session", "month", "fixed") or not cost.get("mb", 0) > 0:
        errs.append("invalid cost")
    elif cost["per"] != "fixed" and ret["type"] == "current":
        errs.append("unbounded growth: per-period cost with unlimited retention")
    return errs


# ---------------------------------------------------------------- 容量予測

def forecast(cfg: Mapping[str, Any] | None = None, *, years: float | None = None,
             codes: int | None = None) -> dict[str, float]:
    """指定年数後の R2 使用量（GB）。項目別と 'total'。"""
    c = cfg or load()
    f = c["capacity"]["forecast"]
    y = float(f["years"] if years is None else years)
    n = int(f["codes"] if codes is None else codes)
    per_year = int(f["sessions_per_year"])
    t = y * per_year
    k = n / float(f["base_codes"])
    out: dict[str, float] = {}
    for section in ("objects", "derived", "mirrors"):
        for name, e in (c.get(section) or {}).items():
            cost, ret = e["cost"], e["retention"]
            unit = float(cost.get("raw_mb", cost["mb"]) if e["compression"] == "none" else cost["mb"])
            if cost["per"] == "session":
                have = float(cost.get("initial_sessions", f["initial_sessions"])) + t
                mb = (min(have, retention_sessions(ret, per_year)) + float(cost.get("extra_sessions", 0))) * unit
            elif cost["per"] == "month":
                have = float(f["initial_months"]) + 12 * y
                mb = min(have, round(retention_days(ret) / 365.25 * 12)) * unit
            else:
                mb = unit * float(cost.get("copies", 1))
                g = cost.get("history_growth")
                if g:
                    mb *= min(g["warmup"] + f["initial_sessions"] + t, g["max"]) / g["base"]
                if cost.get("one_off") and y * 365.25 + cost.get("age_days_at_start", 0) >= retention_days(ret):
                    mb = 0.0
            mb += float(cost.get("fixed_mb", 0))
            out[name] = mb * (k if cost.get("scale", True) else 1.0) * MB / GB
    out["reserve"] = float(f.get("reserve_mb", 0)) * MB / GB
    out["total"] = sum(out.values())
    return out


def check_all(cfg: Mapping[str, Any] | None = None, migrations: Path | None = None) -> list[str]:
    c = cfg or load()
    errs = validate(c, discover_tables(migrations), extra_retention_tables(migrations))
    if errs:
        return errs
    f = c["capacity"]["forecast"]
    # 一回限りの保全物が残る途中時点も含め、半年刻みで上限を確かめる。
    steps = [i / 2 for i in range(1, int(float(f["years"]) * 2) + 1)]
    peak = max(forecast(c, years=s)["total"] for s in steps)
    if peak > float(f["limit_gb"]):
        errs.append(f"capacity forecast {peak:.2f}GB exceeds {f['limit_gb']}GB")
    return errs


def main() -> int:
    errs = check_all()
    report: dict[str, Any] = {"errors": errs}
    if not validate(load()):
        report["forecast_gb"] = {k: round(v, 3) for k, v in forecast().items()}
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
