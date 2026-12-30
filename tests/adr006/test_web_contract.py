"""ADR-006 K8: Web（JS）と生産側（Python）・DB（SQL）の取り決めの一致を確かめる。"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from stockradar.core import bundle_codec
from stockradar.core.links import safe_url
from stockradar.core.settings import load_config
from stockradar.events.api import coverage
from stockradar.events.model import FetchStatus, RowStatus
from stockradar.events.ranking import UNKNOWN_CAUSE_TEXT
from stockradar.storage import web_asof_bundle as wb
from stockradar.store import lifecycle
from stockradar.store.api import DerivedPart
from stockradar.store.rules import part_key
from stockradar.utils.external_links import build_external_links

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests" / "fixtures" / "adr006" / "web"
UI = ROOT / "workers" / "web-ui-static" / "ui"
BFF = ROOT / "workers" / "web-ui-bff"
SHARED = ROOT / "workers" / "shared"
MIGRATIONS = ROOT / "supabase" / "migrations"

SET_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
GEN_ID = "11111111-2222-3333-4444-555555555555"


def text(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def fixture(name: str) -> Any:
    return json.loads(text(FIX / name))


def migration(num: str) -> str:
    (p,) = MIGRATIONS.glob(f"{num}_*.sql")
    return re.sub(r"--[^\n]*", "", text(p))


def one(pattern: str, s: str) -> str:
    m = re.search(pattern, s, re.S)
    assert m, pattern
    return m.group(1)


def js_limits() -> dict[str, int]:
    body = one(r"LIMITS = Object\.freeze\(\{(.*?)\}\)", text(SHARED / "prefs-ops.js"))
    return {k: int(v) for k, v in re.findall(r"(\w+): (\d+)", body)}


def js_template(src: str, values: dict[str, str]) -> str:
    """`...` + `...` 形式のテンプレート文字列を展開する。"""
    joined = "".join(re.findall(r"`([^`]*)`", src))
    return re.sub(r"\$\{(\w+)\}", lambda m: values[m.group(1)], joined)


# ---------------------------------------------------------------- 外部リンク（F93）
def test_link_cases_match_python_policy() -> None:
    cases = fixture("link_cases.json")
    assert cases["accept"] and cases["reject"]
    for url in cases["accept"]:
        assert safe_url(url) == url
    for url in cases["reject"]:
        assert safe_url(url) is None, url


def test_every_allowed_host_has_a_case() -> None:
    hosts = load_config("link_policy.json")["hosts"]
    covered = {urlsplit(u).netloc.lower() for u in fixture("link_cases.json")["accept"]}
    assert set(hosts) == covered
    assert {"kabutan.jp", "www.release.tdnet.info"} <= set(hosts)
    assert not [h for h in hosts if "edinet" in h]


def test_generated_links_pass_policy() -> None:
    links = build_external_links("7203", "link_prefix")
    assert links
    for key, url in links.items():
        assert safe_url(url) == url, key


def test_ui_reads_single_policy_and_assigns_urls_in_one_place() -> None:
    links = UI / "lib" / "links.js"
    assert 'config/link_policy.json"' in text(links)
    raw = re.compile(r"""\.(href|src)\s*=[^=]|["'`\s](href|src)=|setAttribute\(\s*["'](href|src)|window\.open\(""")
    for p in UI.rglob("*.js"):
        if p != links:
            assert not raw.search(text(p)), p.name


# ---------------------------------------------------------------- バンドル（F82, X27）
def test_fixture_bundle_satisfies_producer_contract() -> None:
    fx = fixture("bundle.json")
    wb.validate_web_asof_bundle(fx["plain"])
    wb.validate_bundle_extensions(fx["plain"])
    assert bundle_codec.encode(fx["plain"]) == fx["encoded"]
    assert bundle_codec.decode(fx["encoded"]) == fx["plain"]
    assert fx["plain"]["event_coverage"] == coverage({"sources": {"tdnet": "complete", "kabutan": "complete"}})


def test_event_vocabulary_matches() -> None:
    js = text(UI / "lib" / "events.js")
    statuses = set(re.findall(r'"(\w+)"', one(r"STATUSES = new Set\(\[(.*?)\]\)", js)))
    assert statuses == set(wb.EVENT_STATUS_VALUES) == {s.value for s in RowStatus}
    problems = set(re.findall(r"(\w+):", one(r"SOURCE_PROBLEMS = \{(.*?)\}", js)))
    assert problems | {"complete", "disabled"} == {s.value for s in FetchStatus}
    assert one(r'UNKNOWN_MATERIAL_TEXT = "(.*?)"', js) == UNKNOWN_CAUSE_TEXT
    app = text(UI / "app.js")
    assert "marketNote(data.market_context)" in app and "coverageNote(data.event_coverage" in app


def test_protocol_constants_match_producer() -> None:
    js = text(SHARED / "protocol.js")
    assert set(re.findall(r'"(\w+)"', one(r"BENCHMARKS = Object\.freeze\(\[(.*?)\]\)", js))) == set(wb.BENCHMARKS)
    a, b, c = re.search(r"MAX_BUNDLE_BYTES = (\d+) \* (\d+) \* (\d+)", js).groups()  # type: ignore[union-attr]
    assert int(a) * int(b) * int(c) == wb.GZIP_MAX_BYTES
    # 1 ページの行数（日付数 × 指数数 + 1）が PostgREST の既定上限 1000 を超えない。
    assert int(one(r"DATES_PAGE_SIZE = (\d+)", js)) * len(wb.BENCHMARKS) + 1 <= 1000
    cfg = json.loads(text(BFF / "wrangler.jsonc"))
    assert cfg["vars"]["MIN_CLIENT_PROTOCOL"] == one(r"CLIENT_PROTOCOL = (\d+)", js)


# ---------------------------------------------------------------- キーと R2（F96）
@pytest.mark.parametrize("bench", ["topix", "nikkei"])
def test_bundle_key_is_identical_everywhere(bench: str) -> None:
    part = DerivedPart("web_asof_bundle", b"payload", "0" * 64, "application/gzip", bench)
    digest = hashlib.sha256(part.data).hexdigest()
    key = part_key(SET_ID, date(2026, 12, 29), GEN_ID, part)
    assert key == wb.physical_bundle_object_key(
        metric_set_version_id=SET_ID, benchmark=bench, as_of="2026-12-29", generation_id=GEN_ID, digest=digest)

    tmpl = one(r"function expectedBundleKey.*?return (`.*?);", text(BFF / "src" / "mint.js"))
    assert key == js_template(tmpl, {"metric_set_version_id": SET_ID, "benchmark": bench,
                                     "trade_date": "2026-12-29", "generation_id": GEN_ID, "sha256": digest})

    sql = migration("047")
    literals = re.findall(r"'([^']*)'", one(r"object_key ~ \((.*?)\)\s*,\s*false", sql))
    pieces = [x for x in literals if "/" in x or x.startswith("^") or x.endswith("$")]
    pattern = (pieces[0] + SET_ID + pieces[1] + bench + pieces[2] + "2026-12-29" + pieces[3] + GEN_ID
               + pieces[4] + digest + pieces[5])
    assert re.search(pattern, key)


def test_key_check_leaves_status_values_alone() -> None:
    sql = migration("047")
    assert "derived_object_index_status_check" not in sql
    assert not re.search(r"superseded|purg", sql)
    assert "NOT VALID" in sql and "VALIDATE CONSTRAINT derived_object_web_asof_key_check" in sql


def test_mint_golden_uses_physical_keys() -> None:
    g = fixture("mint_golden.json")
    digest = hashlib.sha256(bytes.fromhex(g["body_hex"])).hexdigest()
    refs = [g["committed"]] + [c["extra_object"] for c in g["cases"] if "generation_id" in c.get("extra_object", {})]
    assert len(refs) >= 2
    for r in refs:
        assert r["object_key"] == wb.physical_bundle_object_key(
            metric_set_version_id=r["metric_set_version_id"], benchmark=r["benchmark"], as_of=r["trade_date"],
            generation_id=r["generation_id"], digest=digest)


def test_r2_access_matches_store() -> None:
    cfg = json.loads(text(BFF / "wrangler.jsonc"))
    r2 = text(BFF / "src" / "r2.js")
    _, prefix = lifecycle.environment_prefix("prod")
    assert cfg["vars"]["WEB_R2_PREFIX"] == prefix == one(r'REQUIRED_R2_PREFIX = "(.*?)"', r2)
    meta = one(r'Metadata=\{"(\w+)"', text(ROOT / "src" / "stockradar" / "store" / "blobs.py"))
    assert f"x-amz-meta-{meta}" in r2
    assert {"R2_READONLY_ACCESS_KEY_ID", "R2_READONLY_SECRET_ACCESS_KEY"} <= set(cfg["secrets"]["required"])
    src = "".join(text(p) for p in (BFF / "src").glob("*.js"))
    assert not re.search(r"env\.R2_(ACCESS_KEY_ID|SECRET_ACCESS_KEY)", src)
    assert not re.search(r'"(PUT|DELETE)"', r2)


def test_rate_limits_match_sql() -> None:
    cfg = json.loads(text(BFF / "wrangler.jsonc"))
    assert {r["name"] for r in cfg["ratelimits"]} == {"MINT_RATE_LIMITER", "API_RATE_LIMITER"}
    sql = migration("046")
    assert cfg["vars"]["MINT_DAILY_LIMIT"] == one(r"p_daily_limit INTEGER DEFAULT (\d+)", sql)
    assert f'"MINT_DAILY_LIMIT", {cfg["vars"]["MINT_DAILY_LIMIT"]}, 1, ' + one(r"p_daily_limit > (\d+)", sql) in text(
        BFF / "src" / "handler.js")


# ---------------------------------------------------------------- 利用者設定（F87）
def test_preference_limits_match_sql() -> None:
    lim, sql = js_limits(), migration("045")
    assert lim["lists"] == int(one(r"jsonb_array_length\(v_lists\) > (\d+)", sql))
    assert lim["name"] == int(one(r"char_length\(v_name\) > (\d+)", sql))
    assert lim["codesPerList"] == int(one(r"jsonb_array_length\(v_list -> 'codes'\) > (\d+)", sql))
    assert lim["memberships"] == int(one(r"v_total > (\d+)", sql))
    assert {int(x) for x in re.findall(r"::text\) (?:<=|>) (\d+)", sql)} == {lim["bagBytes"]}
    assert {int(x) for x in re.findall(r"OFFSET (\d+)", sql)} == {lim["history"]}
    assert lifecycle.load()["tables"]["user_preferences_history"]["keep"] == lim["history"]
    js = text(SHARED / "prefs-ops.js")
    for pat in re.findall(r"!~ '(\^[^']+)'", sql):
        assert f"/{pat}/" in js


def test_rpc_calls_match_sql_signatures() -> None:
    sql = migration("045") + migration("046")
    src = text(BFF / "src" / "prefs.js") + text(BFF / "src" / "handler.js")
    calls = re.findall(r'sb\.rpc\("\w+", "(\w+)", \{(.*?)\}\)', src, re.S)
    assert {name for name, _ in calls} == {
        "get_user_preferences", "commit_user_preferences", "ack_user_preferences_notice", "record_download_grant"}
    for name, args in calls:
        params = re.findall(r"\b(p_\w+)", one(rf"CREATE OR REPLACE FUNCTION public\.{name}\((.*?)\)\s*RETURNS", sql))
        assert re.findall(r"\b(p_\w+):", args) == params, name


def test_rpc_statuses_are_handled() -> None:
    sql = migration("045")
    commit = one(r"FUNCTION public\.commit_user_preferences(.*?)\n\$\$;", sql)
    statuses = set(re.findall(r"'status', '(\w+)'", commit)) | {"client_upgrade_required"}
    handled = set(re.findall(r'case "(\w+)"', text(BFF / "src" / "prefs.js")))
    assert statuses == handled


def test_fixtures_are_small() -> None:
    for p in FIX.iterdir():
        assert p.stat().st_size < 300_000, p.name
