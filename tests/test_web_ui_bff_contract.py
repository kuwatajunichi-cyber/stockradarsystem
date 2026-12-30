"""BFF Worker contract: workers_dev, CORS origin, T-5, no secrets in source."""

from __future__ import annotations

import json
from pathlib import Path


import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[1]
_BFF = _REPO / "workers" / "web-ui-bff"
_STATIC = _REPO / "workers" / "web-ui-static"
_DISPATCHER = _REPO / "workers" / "github-cron-dispatcher" / "wrangler.toml"
_CORS = _REPO / "config" / "r2_web_ui_cors.json"
_FORBIDDEN = (
    "eyJhbG",
    "sk_live",
    "sb_secret_",
    "CLOUDFLARE_API_TOKEN",
)


def _read(path: Path) -> str:
    raw = path.read_bytes()
    assert b"\x00" not in raw, f"{path} must be UTF-8 without NUL"
    return raw.decode("utf-8")


def test_bff_workers_dev_true_isolated_from_dispatcher() -> None:
    cfg = json.loads(_read(_BFF / "wrangler.jsonc"))
    assert cfg["name"] == "web-ui-bff"
    assert cfg["workers_dev"] is True
    assert cfg["vars"]["R2_PUBLIC_BUCKET"] == "false"
    assert cfg["vars"]["STATIC_ORIGIN"] == (
        "https://web-ui-static.stockradarsystem.workers.dev"
    )
    dispatcher = _read(_DISPATCHER)
    assert "workers_dev = false" in dispatcher
    assert "github-cron-dispatcher" in dispatcher


def test_bff_source_has_t5_and_no_secrets() -> None:
    blob = "\n".join(_read(p) for p in sorted((_BFF / "src").glob("*.js")))
    shared = _read(_REPO / "workers" / "shared" / "protocol.js")
    assert '"利用できません"' in shared
    assert '"一時的に利用できません"' in shared
    assert "/v1/session" in blob
    assert "/v1/dates" in blob
    assert "/v1/mint" in blob
    assert "committed_at_utc: row.committed_at_utc" in blob
    assert "trade_date,benchmark,committed_at_utc" in blob
    assert "commits" in blob
    assert "active_metric_set" in blob
    assert "metric_set_version_id=eq." in blob
    jwt = _read(_BFF / "src" / "jwt.js")
    assert "header.kid)" in jwt
    assert "jwt_kid_missing" in jwt
    assert "|| (jwks.keys || [])[0]" not in jwt
    assert 'typeof payload.exp !== "number"' in jwt
    assert 'upstreamError("jwks"' in jwt
    index = _read(_BFF / "src" / "handler.js")
    assert 'sb.select("entitlements", "entitlements"' in index
    assert "body.request_id" not in index
    assert "body.ttl_seconds" not in index
    assert "crypto.randomUUID()" in index
    assert "ttl_seconds: TTL_DEFAULT_SECONDS" in index
    assert "/v1/preferences" in blob
    assert "Authorization" in blob
    assert "derived-web-asof/" in blob
    for token in _FORBIDDEN:
        assert token.lower() not in blob.lower()
    assert "SUPABASE_SECRET_KEY" in blob
    assert "env.R2_READONLY_SECRET_ACCESS_KEY" in blob
    assert "env.R2_SECRET_ACCESS_KEY" not in blob
    workflow = (_REPO / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
    assert "npm test --prefix workers/web-ui-bff" in workflow


def test_r2_cors_get_head_static_origin_only() -> None:
    cfg = json.loads(_read(_CORS))
    rules = cfg["rules"]
    assert len(rules) == 1
    allowed = rules[0]["allowed"]
    assert allowed["origins"] == [
        "https://web-ui-static.stockradarsystem.workers.dev"
    ]
    methods = {m.upper() for m in allowed["methods"]}
    assert methods == {"GET", "HEAD"}
    blob = _read(_CORS).upper()
    assert "PUT" not in blob
    assert "DELETE" not in blob
    assert "POST" not in blob


def test_static_config_exposes_bff_origin() -> None:
    cfg = json.loads(_read(_STATIC / "wrangler.jsonc"))
    assert cfg["workers_dev"] is True
    assert cfg["vars"]["BFF_ORIGIN"] == (
        "https://web-ui-bff.stockradarsystem.workers.dev"
    )
    js = _read(_STATIC / "src" / "handler.js")
    assert "bffOrigin" in js
    html = _read(_STATIC / "ui" / "index.html")
    assert "\u30ed\u30b0\u30a4\u30f3\u3057\u3066\u304f\u3060\u3055\u3044" in html
    assert "\u5229\u7528\u3067\u304d\u307e\u305b\u3093" in html
    assert "\u4e00\u6642\u7684\u306b\u5229\u7528\u3067\u304d\u307e\u305b\u3093" in html
    assert "signed_url" not in html
    assert "object_key" not in html
    app = _read(_STATIC / "ui" / "app.js")
    api = _read(_STATIC / "ui" / "lib" / "api.js")
    assert "DecompressionStream" in api
    assert "Authorization" in api
    assert "signed_url" in api
    assert "committed_at_utc" in api
    assert "textContent = minted" not in app
    live = _read(_STATIC / "ui" / "live.js")
    assert "signInWithOtp" in live
    assert 'csv_source === "ohlc_universe"' in app
    assert "ニュースと銘柄名は空です（現行のOHLCユニバース）" in app
