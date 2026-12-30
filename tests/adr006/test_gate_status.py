"""ADR-006 の進捗記録が証拠なしに完了を主張しないこと、運用文書が実装と揃っていること。"""
from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from stockradar.core.outcome import REASONS, SUCCESS

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
OPS = ROOT / "docs" / "operations"
SHA = re.compile(r"^[0-9a-f]{40}$")
RUN = re.compile(r"^https://github\.com/[^/]+/[^/]+/actions/runs/\d+")


def _load() -> dict[str, Any]:
    return yaml.safe_load((OPS / "adr006_gate_status.yaml").read_text(encoding="utf-8"))


def _evidence(url: Any) -> bool:
    if not isinstance(url, str) or not url:
        return False
    return url.startswith("https://") or (url.startswith("docs/operations/evidence/") and (ROOT / url).is_file())


def violations(doc: dict[str, Any]) -> list[str]:
    out: list[str] = []
    merged = True
    for name, g in doc["pr_gates"].items():
        if g["status"] == "merged_and_verified":
            if not (SHA.match(str(g["merge_commit"])) and RUN.match(str(g["merge_ci_run_url"]))
                    and g["pytest_ci_pass_on_merge"] is True):
                out.append(f"{name}: merge evidence missing")
        else:
            merged = False
            if g["status"] != "local_only":
                out.append(f"{name}: unknown status")
            if g["merge_commit"] or g["merge_ci_run_url"] or g["pytest_ci_pass_on_merge"]:
                out.append(f"{name}: evidence on an unmerged gate")
    closed = True
    for name, g in doc["live_gates"].items():
        if g["status"] == "closed":
            if not merged or not g["closed_at_utc"] or not g["items"]:
                out.append(f"{name}: closed without merge or timestamp")
            out += [f"{name}.{k}: evidence missing" for k, v in g["items"].items() if not _evidence(v["evidence_url"])]
        else:
            closed = False
            if g["status"] != "open":
                out.append(f"{name}: unknown status")
    if doc["overall_status"] not in ("in_progress", "closed"):
        out.append("unknown overall_status")
    if doc["overall_status"] == "closed" and not (merged and closed):
        out.append("overall closed with open gates")
    if not merged and "未マージ" not in doc["roadmap_phrase"]:
        out.append("roadmap phrase hides unmerged state")
    return out


def test_gate_status_is_consistent() -> None:
    doc = _load()
    assert violations(doc) == []
    roadmap = (OPS / "issue_93_roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("## ADR-006", 1)[1].split("\n## ", 1)[0]
    assert doc["roadmap_phrase"] in section
    assert "adr006_gate_status.yaml" in section


def test_cancellation_drill_precedes_dispatch() -> None:
    assert "cancellation_drill" in _load()["live_gates"]["live_gate_006_cutover"]["items"]
    text = (OPS / "adr006_cutover.md").read_text(encoding="utf-8")
    assert text.index("`cancellation_drill`") < text.index("DISPATCH_DRY_RUN:true")


def test_unsupported_claims_are_rejected() -> None:
    base = _load()
    gate = next(iter(base["pr_gates"]))
    live = next(iter(base["live_gates"]))
    base["overall_status"] = "in_progress"
    base["roadmap_phrase"] = "未マージ"
    base["pr_gates"][gate].update(status="local_only", merge_commit=None, merge_ci_run_url=None,
                                  pytest_ci_pass_on_merge=None)
    for g in base["live_gates"].values():
        g.update(status="open", closed_at_utc=None, items={"x": {"evidence_url": None}})
    assert violations(base) == []

    doc = copy.deepcopy(base)
    doc["overall_status"] = "closed"
    assert violations(doc)
    doc = copy.deepcopy(base)
    doc["pr_gates"][gate]["status"] = "merged_and_verified"
    assert violations(doc)
    doc["pr_gates"][gate].update(merge_commit="a" * 40, pytest_ci_pass_on_merge=True,
                                 merge_ci_run_url="https://github.com/o/r/actions/runs/1")
    assert violations(doc) == []
    doc["live_gates"][live].update(status="closed", closed_at_utc="2027-01-05T00:00:00Z")
    assert violations(doc)
    doc["live_gates"][live]["items"]["x"]["evidence_url"] = "https://github.com/o/r/actions/runs/2"
    assert violations(doc) == []


def test_runbook_covers_reasons_and_sql() -> None:
    text = (OPS / "adr006_runbook.md").read_text(encoding="utf-8")
    words = set(re.findall(r"[a-z0-9_]+", text))
    missing = [c for c, sev in REASONS.items()
               if sev != SUCCESS and c not in words and not re.fullmatch(r"mirror_\w+_failed", c)]
    assert missing == []
    assert [p.name for p in (OPS / "sql").glob("*.sql") if f"sql/{p.name}" not in text] == []


@pytest.mark.parametrize("rel", ["docs/adr/adr-006-pipeline-rebuild.md", "docs/operations/adr006_cutover.md",
                                 "docs/operations/adr006_runbook.md", "docs/INDEX.md", "README.md"])
def test_relative_links_resolve(rel: str) -> None:
    path = ROOT / rel
    text = re.sub(r"```.*?```", "", path.read_text(encoding="utf-8"), flags=re.S)
    links = [m.split("#")[0] for m in re.findall(r"\]\(([^)\s]+)\)", text)]
    broken = [x for x in links if x and "://" not in x and not x.startswith("mailto:")
              and not (path.parent / x).exists()]
    assert broken == []
