"""Contract: Phase 5 gate SSOT must stay honest vs roadmap and cutover."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from stockradar.governance.phase5_gate_honesty import (
    REQUIRED_LIVE_GATE_IDS,
    REQUIRED_PR_GATE_IDS,
    _LIVE_GATE_5C_EVIDENCE_KEYS,
    _LIVE_GATE_5D_EVIDENCE_KEYS,
    extract_phase5_roadmap_phrase,
    validate_cutover_calendar_contract,
    validate_gate_status_document,
    validate_roadmap_against_gate_status,
    validate_signed_url_capability_contract,
    validate_ops_runs_views_contract,
    validate_product_spec_requirements,
    validate_web_ui_v1_contract,
    validate_metric_set_v1_1_contract,
)

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[1]
_GATE_STATUS = _REPO / "docs" / "operations" / "phase5_gate_status.yaml"
_ROADMAP = _REPO / "docs" / "operations" / "issue_93_roadmap.md"
_CUTOVER = _REPO / "docs" / "operations" / "phase5_observability_cutover.md"
_SIGNED_URL = _REPO / "docs" / "contracts" / "signed_url_capability.md"
_SCHEMA = _REPO / "docs" / "contracts" / "supabase_control_plane_schema.md"
_INDEX = _REPO / "docs" / "INDEX.md"
_OPS_RUNS = _REPO / "docs" / "contracts" / "ops_runs_views.md"
_PRODUCT_SPEC = _REPO / "docs" / "operations" / "phase5_product_spec_requirements.md"
_WEB_UI_V1 = _REPO / "docs" / "contracts" / "web_ui_v1.md"
_METRIC_SET_V11 = _REPO / "docs" / "contracts" / "metric_set_v1_1.md"


def _load_gate_status() -> dict:
    return yaml.safe_load(_GATE_STATUS.read_text(encoding="utf-8"))


@pytest.mark.unit
def test_phase5_gate_status_internal_consistency() -> None:
    data = _load_gate_status()
    violations = validate_gate_status_document(data)
    assert violations == [], "\n".join(violations)


@pytest.mark.unit
def test_phase5_roadmap_matches_gate_status() -> None:
    data = _load_gate_status()
    roadmap = _ROADMAP.read_text(encoding="utf-8")
    violations = validate_roadmap_against_gate_status(roadmap, data)
    assert violations == [], "\n".join(violations)


@pytest.mark.unit
def test_phase5_cutover_calendar_contract() -> None:
    cutover = _CUTOVER.read_text(encoding="utf-8")
    violations = validate_cutover_calendar_contract(cutover)
    assert violations == [], "\n".join(violations)


@pytest.mark.unit
def test_phase5_index_links_gate_ssot() -> None:
    index = _INDEX.read_text(encoding="utf-8")
    assert "phase5_gate_status.yaml" in index
    assert "phase5_observability_cutover.md" in index
    assert "signed_url_capability.md" in index
    assert "ops_runs_views.md" in index
    assert "phase5_product_spec_requirements.md" in index
    assert "web_ui_v1.md" in index
    assert "metric_set_v1_1.md" in index


@pytest.mark.unit
def test_phase5_signed_url_capability_contract() -> None:
    contract = _SIGNED_URL.read_text(encoding="utf-8")
    violations = validate_signed_url_capability_contract(contract)
    assert violations == [], "\n".join(violations)


@pytest.mark.unit
def test_schema_is_not_track_b_ssot() -> None:
    schema = _SCHEMA.read_text(encoding="utf-8")
    assert "signed_url_capability.md" in schema
    assert "代わりにしない" in schema
    assert "download_grants" in schema


@pytest.mark.unit
def test_phase5_required_gates_include_remaining_tracks() -> None:
    assert "pr-55a-healthchecks" in REQUIRED_PR_GATE_IDS
    remainder = REQUIRED_PR_GATE_IDS - {"pr-55a-healthchecks"}
    assert remainder, "pr_gates must not be 5.5a only"
    assert "pr-5b-signed-contract" in REQUIRED_PR_GATE_IDS
    assert "pr-5b-signed-capability" in REQUIRED_PR_GATE_IDS
    assert REQUIRED_LIVE_GATE_IDS - {"live_gate_55a"}


@pytest.mark.unit
def test_in_progress_rejects_closed_roadmap_phrase() -> None:
    data = _load_gate_status()
    bad = copy.deepcopy(data)
    bad["overall_status"] = "in_progress"
    bad["roadmap"]["phase5_status_phrase"] = "gate CLOSED"
    roadmap = "| 5 | entitlements + observability | **gate CLOSED** |"
    violations = validate_roadmap_against_gate_status(roadmap, bad)
    assert any("must not claim completion" in v for v in violations)


@pytest.mark.unit
def test_extract_phase5_phrase_from_table() -> None:
    phrase = extract_phase5_roadmap_phrase(_ROADMAP.read_text(encoding="utf-8"))
    assert phrase is not None
    assert "in_progress" in phrase.lower()


def _mark_pr_merged(gate: dict) -> None:
    gate["status"] = "merged_and_verified"
    gate["merge_commit"] = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    gate["merge_ci_run_url"] = "https://github.com/example/actions/runs/1"
    gate["pytest_ci_pass_on_merge"] = True
    for field in (
        "corrective_merge_commit",
        "corrective_ci_run_url",
        "merge_ci_failure_reason",
    ):
        gate.pop(field, None)


def _close_55a_only(data: dict) -> None:
    _mark_pr_merged(data["pr_gates"]["pr-55a-healthchecks"])
    for uid in ("u-55a-1", "u-55a-2"):
        data["user_gates"][uid]["status"] = "completed"
        data["user_gates"][uid]["evidence_url"] = "https://example.com/u-55a"
    live = data["live_gates"]["live_gate_55a"]
    live["status"] = "closed"
    live["closed_at_utc"] = "2026-09-10T00:00:00Z"
    for key in (
        "patch_success_ping_run_url",
        "daily_success_ping_run_url",
        "skip_publish_no_ping_run_url",
        "replay_no_ping_run_url",
        "closed_day_expected_ping_run_url",
    ):
        live[key] = "https://example.com/run"


@pytest.mark.unit
def test_55a_live_closed_keeps_overall_in_progress() -> None:
    data = _load_gate_status()
    good = copy.deepcopy(data)
    _close_55a_only(good)
    good["overall_status"] = "in_progress"
    violations = validate_gate_status_document(good)
    assert violations == [], "\n".join(violations)


@pytest.mark.unit
def test_55a_live_closed_must_not_close_overall() -> None:
    data = _load_gate_status()
    bad = copy.deepcopy(data)
    _close_55a_only(bad)
    bad["overall_status"] = "closed"
    bad["roadmap"]["phase5_status_phrase"] = "gate CLOSED"
    violations = validate_gate_status_document(bad)
    assert any("all pr_gates merged_and_verified" in v for v in violations)
    assert any(
        "live_gate_55a alone is not enough" in v or "all live_gates closed" in v
        for v in violations
    )


@pytest.mark.unit
def test_55a_only_pr_gates_rejected() -> None:
    data = _load_gate_status()
    bad = copy.deepcopy(data)
    bad["pr_gates"] = {
        "pr-55a-healthchecks": copy.deepcopy(data["pr_gates"]["pr-55a-healthchecks"])
    }
    violations = validate_gate_status_document(bad)
    assert any("missing required gate ids" in v for v in violations)


@pytest.mark.unit
def test_live_gate_55a_closed_requires_calendar_evidence() -> None:
    data = _load_gate_status()
    bad = copy.deepcopy(data)
    _close_55a_only(bad)
    bad["live_gates"]["live_gate_55a"]["closed_day_expected_ping_run_url"] = None
    violations = validate_gate_status_document(bad)
    assert any("closed_day_expected_ping_run_url" in v for v in violations)


@pytest.mark.unit
def test_signed_url_contract_rejects_missing_private_bucket() -> None:
    bad = (
        "# contract\n"
        "signed_url_capability\n"
        "download_grants\n"
        "committed\n"
        "orphan\n"
        "GetObject\n"
        "service_role\n"
        "allow-stub forbidden\n"
        "Fake\n"
        "P0\n"
        "anon\n"
        "authenticated\n"
        "ttl_seconds\n"
        "identity_mismatch\n"
        "checksum_mismatch\n"
        "request_id_conflict\n"
        "SignedUrlMintPort\n"
        "017_download_grants\n"
        "Out of scope\n"
        "public mint\n"
        "docs only\n"
        "supabase_control_plane_schema.md\n"
    )
    violations = validate_signed_url_capability_contract(bad)
    assert any("private bucket" in v for v in violations)


@pytest.mark.unit
def test_live_gate_5b_closed_requires_capability_pr() -> None:
    data = _load_gate_status()
    bad = copy.deepcopy(data)
    cap = bad["pr_gates"]["pr-5b-signed-capability"]
    cap["status"] = "pending"
    cap["merge_commit"] = None
    cap["merge_ci_run_url"] = None
    cap["pytest_ci_pass_on_merge"] = None
    bad["live_gates"]["live_gate_5b"]["status"] = "closed"
    bad["live_gates"]["live_gate_5b"]["closed_at_utc"] = "2026-09-10T00:00:00Z"
    violations = validate_gate_status_document(bad)
    assert any("pr-5b-signed-capability" in v for v in violations)
    assert any("docs alone cannot close" in v for v in violations)


@pytest.mark.unit
def test_live_gate_5b_closed_requires_live_evidence() -> None:
    data = _load_gate_status()
    bad = copy.deepcopy(data)
    live = bad["live_gates"]["live_gate_5b"]
    live["status"] = "closed"
    live["closed_at_utc"] = "2026-09-10T00:00:00Z"
    live["internal_mint_success_run_url"] = None
    live["refuse_unproven_or_not_committed_run_url"] = None
    violations = validate_gate_status_document(bad)
    assert any("internal_mint_success_run_url" in v for v in violations)


@pytest.mark.unit
def test_live_gate_55b_closed_requires_views_pr() -> None:
    data = _load_gate_status()
    bad = copy.deepcopy(data)
    gate = bad["pr_gates"]["pr-55b-runs-views"]
    gate["status"] = "pending"
    gate["merge_commit"] = None
    gate["merge_ci_run_url"] = None
    gate["pytest_ci_pass_on_merge"] = None
    bad["live_gates"]["live_gate_55b"]["status"] = "closed"
    bad["live_gates"]["live_gate_55b"]["closed_at_utc"] = "2026-09-10T00:00:00Z"
    violations = validate_gate_status_document(bad)
    assert any("pr-55b-runs-views" in v for v in violations)
    assert any("SQL file alone cannot close" in v for v in violations)


@pytest.mark.unit
def test_live_gate_55b_closed_requires_select_evidence() -> None:
    data = _load_gate_status()
    bad = copy.deepcopy(data)
    live = bad["live_gates"]["live_gate_55b"]
    live["status"] = "closed"
    live["closed_at_utc"] = "2026-09-10T00:00:00Z"
    live["operator_select_evidence_url"] = None
    violations = validate_gate_status_document(bad)
    assert any("operator_select_evidence_url" in v for v in violations)


@pytest.mark.unit
def test_ops_runs_views_contract() -> None:
    text = _OPS_RUNS.read_text(encoding="utf-8")
    violations = validate_ops_runs_views_contract(text)
    assert violations == [], "\n".join(violations)


@pytest.mark.unit
def test_product_spec_requirements_is_not_adopted() -> None:
    text = _PRODUCT_SPEC.read_text(encoding="utf-8")
    violations = validate_product_spec_requirements(text)
    assert violations == [], "\n".join(violations)
    assert _PRODUCT_SPEC.is_file()


@pytest.mark.unit
def test_web_ui_v1_contract_does_not_close_track_d() -> None:
    text = _WEB_UI_V1.read_text(encoding="utf-8")
    violations = validate_web_ui_v1_contract(text)
    assert violations == [], "\n".join(violations)


@pytest.mark.unit
def test_metric_set_v1_1_contract_stays_draft() -> None:
    text = _METRIC_SET_V11.read_text(encoding="utf-8")
    violations = validate_metric_set_v1_1_contract(text)
    assert violations == [], "\n".join(violations)


@pytest.mark.unit
def test_live_gate_5c_closed_requires_pr_and_evidence() -> None:
    data = _load_gate_status()
    bad = copy.deepcopy(data)
    live = bad["live_gates"]["live_gate_5c"]
    live["status"] = "closed"
    live["closed_at_utc"] = "2026-10-02T00:00:00Z"
    violations = validate_gate_status_document(bad)
    assert any("pr-5c-auth-entitlements" in v for v in violations)
    assert any("docs and DDL cannot close" in v for v in violations)
    for key in _LIVE_GATE_5C_EVIDENCE_KEYS:
        assert any(key in v for v in violations)


@pytest.mark.unit
def test_live_gate_5d_closed_requires_pr_and_evidence() -> None:
    data = _load_gate_status()
    bad = copy.deepcopy(data)
    live = bad["live_gates"]["live_gate_5d"]
    live["status"] = "closed"
    live["closed_at_utc"] = "2026-10-02T00:00:00Z"
    violations = validate_gate_status_document(bad)
    assert any("pr-5d-web-ui" in v for v in violations)
    assert any("docs and prototype cannot close" in v for v in violations)
    for key in _LIVE_GATE_5D_EVIDENCE_KEYS:
        assert any(key in v for v in violations)


@pytest.mark.unit
def test_open_live_gates_5c_5d_allow_null_evidence_keys() -> None:
    data = _load_gate_status()
    violations = validate_gate_status_document(data)
    assert violations == [], "\n".join(violations)
    assert data["live_gates"]["live_gate_5c"]["status"] == "open"
    assert data["live_gates"]["live_gate_5d"]["status"] == "open"


@pytest.mark.unit
def test_cutover_rejects_closed_day_no_ping_policy() -> None:
    bad = (
        "# cutover\n"
        "closed_day_expected_ping\n"
        "is_replay\n"
        "skip_publish\n"
        "Watchdog\n"
        "continue-on-error\n"
        "**休場日:** パイプラインは is_open=False で skip → ping なし\n"
    )
    violations = validate_cutover_calendar_contract(bad)
    assert any("no-ping as the live calendar policy" in v for v in violations)
