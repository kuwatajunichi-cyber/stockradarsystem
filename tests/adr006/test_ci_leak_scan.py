from __future__ import annotations

import importlib.util
import json

import pytest

from stockradar.core.settings import load_config, repo_root

pytestmark = pytest.mark.unit
_spec = importlib.util.spec_from_file_location("leak_scan", repo_root() / "scripts" / "ci" / "leak_scan.py")
leak = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(leak)


def _rules(path, text):
    return [h[2] for h in leak.scan_text(path, text)]


# 検出対象の文字列は、この検査自体に掛からないよう実行時に組み立てる
@pytest.mark.parametrize("path,text,rule", [
    ("a.json", "someone" + "@" + "gmail.com", "email"),
    ("a.md", "C:" + "\\Users\\" + "taro\\x.csv", "home_path"),
    ("a.md", "/ho" + "me/taro/x", "home_path"),
    ("a.yaml", "sheet_protection_" + "password: 'abcd1234'", "password"),
    ("a.py", 'X = "' + "1AbCdEfGh1jKlMnO" + "pQrStUvWxYz234567" + '"', "drive_id"),
    ("a.py", "gh" + "p_" + "a" * 36, "github_token"),
    ("a.py", "sb_" + "secret_" + "a" * 24, "supabase_secret"),
])
def test_detects(path, text, rule):
    assert rule in _rules(path, text)


def test_allows_placeholders():
    assert _rules("a.yaml", "x: a@example.com\npassword: ${{ secrets.X }}\n/home/runner/work") == []


def test_evidence_schema():
    schema = load_config("leak_scan.yaml")["evidence"]
    ok = json.dumps({"kind": "x", "operator_registered": True})
    assert leak.check_evidence("docs/operations/evidence/new.json", ok, schema) == []
    bad = json.dumps({"whatever": 1, "checks": {"email": "x"}})
    assert {h[2] for h in leak.check_evidence("docs/operations/evidence/new.json", bad, schema)} == {
        "evidence_key_not_allowed", "evidence_banned_key"}


def test_repository_is_clean():
    assert leak.scan_repo() == []
