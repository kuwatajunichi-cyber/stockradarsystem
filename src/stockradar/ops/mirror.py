"""ミラー配布先の共通インターフェースとパス規則。"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol

from stockradar.core import interrupt
from stockradar.core.outcome import PipelineError
from stockradar.core.settings import load_config
from stockradar.ops.common import env_get, safe_error, shift_month

TARGETS = ("r2", "dropbox", "drive")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
CONTENT_TYPES = {
    ".csv": "text/csv",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


class MirrorError(Exception):
    pass


def load_distribution() -> dict[str, Any]:
    cfg = load_config("distribution.yaml")
    unknown = set(cfg["targets"]) - set(TARGETS)
    if unknown:
        raise PipelineError("invalid_request", f"unknown distribution targets: {sorted(unknown)}")
    return cfg


def enabled_targets(cfg: Mapping[str, Any] | None = None) -> list[str]:
    cfg = cfg or load_distribution()
    return [t for t, c in cfg["targets"].items() if c.get("enabled") is True]


def require_env(env: Mapping[str, str], *names: str) -> list[str]:
    missing = [n for n in names if not env_get(env, n)]
    if missing:
        raise MirrorError(f"missing env: {', '.join(missing)}")
    return [env_get(env, n) for n in names]


def validate_name(name: str) -> str:
    if not name or name in (".", "..") or re.search(r"[/\\\x00-\x1f]", name):
        raise PipelineError("invalid_request", f"invalid file name: {name!r}")
    return name


def _suffix(name: str) -> str:
    return "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""


def content_type(name: str) -> str:
    return CONTENT_TYPES.get(_suffix(name), "application/octet-stream")


def logical_dir(name: str, day: date, cfg: Mapping[str, Any] | None = None) -> str:
    """CSV は 0011_work/YYYY-MM/YYYY-MM-DD/、XLSX は 0012_paid/YYYY-MM/。"""
    paths = (cfg or load_distribution())["paths"]
    suf = _suffix(validate_name(name))
    if suf == ".xlsx":
        return f"{paths['paid']}/{day:%Y-%m}/"
    if suf == ".csv":
        return f"{paths['work']}/{day:%Y-%m}/{day:%Y-%m-%d}/"
    raise PipelineError("invalid_request", f"unsupported file type: {name!r}")


def roots(cfg: Mapping[str, Any]) -> list[str]:
    return [cfg["paths"]["work"], cfg["paths"]["paid"]]


def physical(path: str, cfg: Mapping[str, Any]) -> str:
    root, _, rest = path.partition("/")
    mapping = cfg["paths"]["physical"]
    if root not in mapping:
        raise MirrorError(f"unknown root: {root}")
    return f"{mapping[root]}/{rest}"


def cutoff_month(today: date, months: int) -> str:
    """この YYYY-MM より古い月を削除する。"""
    return f"{shift_month(today, -months):%Y-%m}"


@dataclass(frozen=True)
class MonthEntry:
    root: str  # 論理ルート
    month: str
    handle: Any = field(default=None, compare=False, repr=False)
    deletable: bool = True


@dataclass
class CleanupResult:
    """削除の共通結果（対象、削除、失敗）。"""

    targeted: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"targeted": len(self.targeted), "deleted": len(self.deleted), "failed": len(self.failed),
                "targeted_items": self.targeted, "deleted_items": self.deleted, "failures": self.failed}


class Mirror(Protocol):
    def put(self, directory: str, name: str, data: bytes, content_type: str) -> None:
        """directory は論理パス（末尾 /）。同じ場所の同名ファイルは置き換える。"""

    def list_months(self, root: str) -> list[MonthEntry]:
        """root 直下の YYYY-MM フォルダを全ページ分返す。"""

    def delete_month(self, entry: MonthEntry) -> None:
        """既に無ければ成功。消せなければ例外。"""


def clean_mirror(mirror: Mirror, root_names: list[str], cutoff: str, *, dry_run: bool,
                 max_months: int) -> CleanupResult:
    res = CleanupResult()
    plan: list[MonthEntry] = []
    for root in root_names:
        try:
            plan += [e for e in mirror.list_months(root) if MONTH_RE.match(e.month) and e.month < cutoff]
        except Exception as exc:
            res.failed[f"{root}/"] = safe_error(exc)
    plan.sort(key=lambda e: (e.month, e.root))
    res.targeted = [f"{e.root}/{e.month}" for e in plan]
    if res.failed:
        return res  # 一覧が不完全なまま消さない。
    if len(plan) > max_months:
        res.failed["limit"] = f"{len(plan)} month folders exceed limit {max_months}"
        return res
    for e, label in zip(plan, res.targeted, strict=True):
        if not e.deletable:
            res.failed[label] = "no permission to delete"
            continue
        if dry_run:
            continue
        with interrupt.commit():
            try:
                mirror.delete_month(e)
                res.deleted.append(label)
            except Exception as exc:
                res.failed[label] = safe_error(exc)
    return res


class FakeMirror:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.puts: list[str] = []
        self.fail_put = False
        self.fail_list = False
        self.fail_delete: set[str] = set()
        self.locked: set[str] = set()

    def put(self, directory: str, name: str, data: bytes, content_type: str) -> None:
        if self.fail_put:
            raise MirrorError("injected put failure")
        self.files[directory + name] = data
        self.puts.append(directory + name)

    def list_months(self, root: str) -> list[MonthEntry]:
        if self.fail_list:
            raise MirrorError("injected list failure")
        months = {k.split("/")[1] for k in self.files if k.startswith(root + "/") and k.count("/") >= 2}
        return [MonthEntry(root, m, deletable=f"{root}/{m}" not in self.locked) for m in sorted(months)]

    def delete_month(self, entry: MonthEntry) -> None:
        key = f"{entry.root}/{entry.month}"
        if key in self.fail_delete:
            raise MirrorError("injected delete failure")
        self.files = {k: v for k, v in self.files.items() if not k.startswith(key + "/")}
