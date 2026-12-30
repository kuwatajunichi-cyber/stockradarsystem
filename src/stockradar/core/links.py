"""外部リンクのホスト方針（config/link_policy.json が正本）。"""
from __future__ import annotations

from urllib.parse import urlsplit

from stockradar.core.settings import load_config


def safe_url(url: object) -> str | None:
    """https・登録済みホスト・認証情報とポートなしの URL だけを返す。"""
    if not isinstance(url, str):
        return None
    text = url.strip()
    if not text or any(ch in text for ch in "\\\r\n\t ") or any(ord(ch) < 32 for ch in text):
        return None
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or port is not None or parts.username or parts.password or "@" in parts.netloc:
        return None
    if parts.netloc.lower() not in load_config("link_policy.json")["hosts"]:
        return None
    return text
