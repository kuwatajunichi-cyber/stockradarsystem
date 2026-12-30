"""JPX 銘柄一覧ページから Excel（.xls / .xlsx）の URL を抽出する。"""
from __future__ import annotations

from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup


def extract_excel_urls_from_html(html: str, base_url: str) -> list[str]:
    """
    HTML 文字列から同一サイト内の .xls / .xlsx リンクの絶対 URL を抽出する（Pure）。

    Args:
        html: ページの HTML 文字列
        base_url: 相対パス解決の基準 URL

    Returns:
        絶対 URL のリスト（見つからなければ空リスト）
    """
    soup = BeautifulSoup(html, "html.parser")
    base_netloc = urlparse(base_url).netloc
    result: list[str] = []
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        if not href.lower().endswith((".xls", ".xlsx")):
            continue
        absolute = urljoin(base_url, href)
        if urlparse(absolute).netloc == base_netloc:
            result.append(absolute)
    return result
