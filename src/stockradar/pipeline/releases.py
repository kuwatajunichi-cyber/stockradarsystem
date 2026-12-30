"""退避済みの daily-* release を削除する（F62, X1）。手元から実行する。"""
from __future__ import annotations

import json
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from stockradar.core.codec import sha256
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.ops.schedule import load_schedule

PREFIX = "daily-"


class Releases(Protocol):
    def tags(self) -> list[str]: ...

    def digests(self, tag: str) -> dict[str, str]:
        """資産名 -> sha256。"""

    def delete(self, tag: str) -> None: ...


class GhReleases:
    def __init__(self, repo: str | None = None, run: Callable[..., Any] = subprocess.run):
        self.repo, self._run = repo or load_schedule().repository, run

    def _gh(self, *args: str) -> str:
        r = self._run(["gh", "release", *args, "-R", self.repo], capture_output=True, text=True,
                      encoding="utf-8", check=False)
        if r.returncode:
            raise PipelineError("internal_error", f"gh release {args[0]} failed: {(r.stderr or '')[:200]}")
        return r.stdout

    def tags(self) -> list[str]:
        return [t["tagName"] for t in json.loads(self._gh("list", "-L", "1000", "--json", "tagName"))]

    def digests(self, tag: str) -> dict[str, str]:
        if not json.loads(self._gh("view", tag, "--json", "assets"))["assets"]:
            return {}
        with tempfile.TemporaryDirectory() as d:
            self._gh("download", tag, "-D", d)
            return {p.name: sha256(p.read_bytes()) for p in Path(d).iterdir()}

    def delete(self, tag: str) -> None:
        self._gh("delete", tag, "--yes", "--cleanup-tag")


@dataclass
class FakeReleases:
    data: dict[str, dict[str, str]] = field(default_factory=dict)

    def tags(self) -> list[str]:
        return sorted(self.data)

    def digests(self, tag: str) -> dict[str, str]:
        return dict(self.data[tag])

    def delete(self, tag: str) -> None:
        del self.data[tag]


def prune(store: Any, legacy: Any, gh: Releases, *, dry_run: bool = True) -> Outcome:
    """全資産が退避物と一致する場合だけ daily-* を消す。1 件でも食い違えば何も消さない。"""
    if not legacy.is_complete():
        raise PipelineError("preflight_failed", "migration is not complete")
    tags = sorted(t for t in gh.tags() if t.startswith(PREFIX))
    if not tags:
        return Outcome.of(["already_complete"])
    bad = []
    for t in tags:
        have = gh.digests(t)
        obj = store.get("archive", f"releases/{t}")
        if obj is None:
            if have:
                bad.append(t)
            continue
        store.read(obj)  # 退避物の実体を照合する
        if obj.meta.get("files") != have:
            bad.append(t)
    if bad:
        return Outcome.of(["preflight_failed"], error="archive does not match", releases=bad)
    if dry_run:
        return Outcome.of(["replay_only"], releases=tags)
    done: list[str] = []
    for t in tags:
        try:
            gh.delete(t)
        except PipelineError as exc:
            return Outcome.of(["internal_error"], error=exc.detail, deleted=done, failed=t)
        done.append(t)
    return Outcome.of(deleted=done)
