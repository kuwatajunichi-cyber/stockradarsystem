"""データ源台帳（config/data_sources.yaml）の検査と通信先の照合。"""
from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from stockradar.core.calendar import today_jst
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.core.settings import load_config, repo_root

USABLE = frozenset({"permitted", "confirmed_by_owner", "existing_use"})
STATUSES = USABLE | {"unreviewed", "denied"}
REDISTRIBUTION = frozenset({"allowed", "prohibited", "unspecified"})
RETENTION_BASIS = frozenset({"contract", "operational"})

# 台帳導入前からあるパッケージ。これ以外の src/stockradar 直下を検査対象にする。
LEGACY_PACKAGES = frozenset({"governance", "indicators", "io", "jobs", "metrics", "observability",
                             "prototype_web_ui_asof", "sources", "storage", "universe", "utils", "__pycache__"})

_RE_HOST = re.compile(r"^(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")
_RE_URL = re.compile(r"(?:https?|wss?)://([^\s/?#\"'<>)\\]*)", re.I)


def _fail(detail: str) -> PipelineError:
    return PipelineError("preflight_failed", f"data_sources: {detail}")


@dataclass(frozen=True)
class DataSource:
    name: str
    provider: str
    terms_url: str
    checked_on: date
    review_by: date | None
    permission: str
    permission_note: str
    redistribution: str
    retention_days: int | None
    allowed_hosts: frozenset[str]
    authorized_hosts: frozenset[str]

    @property
    def hosts(self) -> frozenset[str]:
        return self.allowed_hosts | self.authorized_hosts


def _date(name: str, key: str, v: Any) -> date:
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v))
    except ValueError:
        raise _fail(f"{name}.{key} must be an ISO date") from None


def _hosts(name: str, key: str, v: Any, *, wildcard: bool = False) -> frozenset[str]:
    if v is None:
        return frozenset()
    if not isinstance(v, list):
        raise _fail(f"{name}.{key} must be a list")
    for h in v:
        if not isinstance(h, str) or not _RE_HOST.match(h) or (h.startswith("*.") and not wildcard):
            raise _fail(f"{name}.{key} has invalid host {h!r}")
    return frozenset(v)


def _section(name: str, raw: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    v = raw.get(key)
    if not isinstance(v, Mapping):
        raise _fail(f"{name}.{key} is required")
    return v


def _parse(name: str, raw: Any) -> DataSource:
    if not isinstance(raw, Mapping):
        raise _fail(f"{name} must be a mapping")
    provider = str(raw.get("provider") or "").strip()
    terms = str(raw.get("terms_url") or "")
    if not provider or not terms.startswith("https://"):
        raise _fail(f"{name} requires provider and https terms_url")
    perm = _section(name, raw, "permission")
    redist = _section(name, raw, "redistribution")
    ret = _section(name, raw, "retention")
    if perm.get("status") not in STATUSES:
        raise _fail(f"{name}.permission.status invalid")
    if redist.get("status") not in REDISTRIBUTION:
        raise _fail(f"{name}.redistribution.status invalid")
    days = ret.get("max_days")
    if ret.get("basis") not in RETENTION_BASIS or "max_days" not in ret or (
            days is not None and (isinstance(days, bool) or not isinstance(days, int) or days < 0)):
        raise _fail(f"{name}.retention invalid")
    allowed = _hosts(name, "allowed_hosts", raw.get("allowed_hosts"))
    if not allowed:
        raise _fail(f"{name}.allowed_hosts is empty")
    return DataSource(
        name=name, provider=provider, terms_url=terms,
        checked_on=_date(name, "checked_on", raw.get("checked_on")),
        review_by=_date(name, "review_by", raw["review_by"]) if raw.get("review_by") else None,
        permission=perm["status"], permission_note=str(perm.get("note") or ""),
        redistribution=redist["status"], retention_days=days,
        allowed_hosts=allowed, authorized_hosts=_hosts(name, "authorized_hosts", raw.get("authorized_hosts")),
    )


@dataclass(frozen=True)
class Registry:
    sources: Mapping[str, DataSource]
    infrastructure: frozenset[str]

    def require(self, name: str, today: date | None = None) -> DataSource:
        """利用できる提供元を返す。未登録・未許諾・確認期限切れは PipelineError。"""
        src = self.sources.get(name)
        if src is None:
            raise _fail(f"unregistered source {name!r}")
        if src.permission not in USABLE:
            raise _fail(f"source {name!r} is not permitted ({src.permission})")
        if src.review_by and (today or today_jst()) > src.review_by:
            raise _fail(f"source {name!r} review expired on {src.review_by}")
        return src

    def is_infrastructure(self, host: str) -> bool:
        host = host.lower()
        for pat in self.infrastructure:
            if pat.startswith("*."):
                if host == pat[2:] or host.endswith(pat[1:]):
                    return True
            elif host == pat:
                return True
        return False

    def known(self, host: str) -> bool:
        host = host.lower()
        return self.is_infrastructure(host) or any(
            host in s.hosts for s in self.sources.values() if s.permission in USABLE)


def load_registry(raw: Mapping[str, Any] | None = None) -> Registry:
    if raw is None:
        try:
            raw = load_config("data_sources.yaml")
        except (OSError, ValueError) as e:
            raise _fail(f"cannot read registry: {e}") from e
    sources = raw.get("sources")
    if not isinstance(sources, Mapping) or not sources:
        raise _fail("sources is required")
    return Registry({str(k): _parse(str(k), v) for k, v in sources.items()},
                    _hosts("registry", "infrastructure_hosts", raw.get("infrastructure_hosts"), wildcard=True))


def require_source(name: str, *, today: date | None = None, registry: Registry | None = None) -> DataSource:
    return (registry or load_registry()).require(name, today)


def check_sources(names: Iterable[str] | None = None, *, today: date | None = None,
                  registry: Registry | None = None) -> Outcome:
    """起動前検査。names 省略時は台帳の全提供元。問題があれば failed / preflight_failed。"""
    try:
        reg = registry or load_registry()
    except PipelineError as e:
        return Outcome.of([e.code], data_source_errors=[e.detail])
    errors: list[str] = []
    checked = list(reg.sources if names is None else names)
    for n in checked:
        try:
            reg.require(n, today)
        except PipelineError as e:
            errors.append(e.detail)
    if errors:
        return Outcome.of(["preflight_failed"], data_source_errors=errors)
    return Outcome.of([], data_sources=checked)


def https_host(url: str) -> str | None:
    """認証情報・ポート指定のない https URL のホスト。"""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or port is not None or "@" in parts.netloc or not parts.hostname:
        return None
    return parts.hostname.lower()


# ---------------------------------------------------------------- 通信先の静的検査

def hosts_in_text(text: str) -> set[str]:
    out: set[str] = set()
    for m in _RE_URL.finditer(text):
        netloc = m.group(1).rsplit("@", 1)[-1].split(":", 1)[0].lower().rstrip(".")
        if "{" in netloc or "%" in netloc:
            # f"https://{ref}.supabase.co" のような組み立ては固定部分で判定する。
            tail = re.split(r"\}|%s|%\(\w+\)s", netloc)[-1].lstrip(".")
            if tail == netloc:
                continue
            if "." not in tail:
                continue
            netloc = tail
        if netloc and _RE_HOST.match(netloc):
            out.add(netloc)
    return out


def hosts_in_python(source: str) -> set[str]:
    """docstring とコメントを除いた文字列定数中のホスト。"""
    tree = ast.parse(source)
    skip = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts = []
            for v in node.values:
                if isinstance(v, ast.Constant):
                    skip.add(id(v))
                    parts.append(str(v.value))
                else:
                    parts.append("{}")
            out |= hosts_in_text("".join(parts))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            out |= hosts_in_text(node.value)
    return out


def new_package_files(root: Path | None = None) -> list[Path]:
    base = (root or repo_root()) / "src" / "stockradar"
    return sorted(p for d in base.iterdir() if d.is_dir() and d.name not in LEGACY_PACKAGES
                  for p in d.rglob("*.py"))


def unregistered_hosts(files: Iterable[Path], registry: Registry | None = None,
                       extra_allowed: Iterable[str] = ()) -> dict[str, list[str]]:
    reg = registry or load_registry()
    extra = set(extra_allowed)
    found: dict[str, list[str]] = {}
    for f in files:
        text = f.read_text(encoding="utf-8")
        hosts = hosts_in_python(text) if f.suffix == ".py" else hosts_in_text(text)
        bad = sorted(h for h in hosts if h not in extra and not reg.known(h))
        if bad:
            found[f.as_posix()] = bad
    return found
