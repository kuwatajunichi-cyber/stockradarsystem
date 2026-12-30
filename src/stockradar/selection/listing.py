"""JPX 東証上場銘柄一覧の取得と解釈。"""
from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from stockradar.core.codec import digest, read_csv, sha256
from stockradar.core.outcome import PipelineError
from stockradar.selection.common import CODE_RE
from stockradar.selection.http import BytesFetcher, FetchError, fetch_bytes
from stockradar.sources.jpx_resolver import extract_excel_urls_from_html
from stockradar.universe.jpx_primary import InMemoryCategoryCache, build_universe_from_jpx

COL_DATE, COL_CODE, COL_NAME, COL_MARKET = "日付", "コード", "銘柄名", "市場・商品区分"
_XLS_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1"


@dataclass(frozen=True)
class Listing:
    """内国株式の一覧。names はコード -> JPX の銘柄名。"""

    as_of: date
    names: Mapping[str, str]
    source: str = ""
    sha256: str = ""
    warnings: tuple[str, ...] = field(default=())

    def __post_init__(self) -> None:
        if not self.sha256:
            object.__setattr__(self, "sha256", digest([self.as_of.isoformat(), sorted(self.names.items())]))


def _invalid(msg: str) -> PipelineError:
    return PipelineError("input_invalid", f"jpx listing: {msg}")


def _as_of(v: Any) -> date:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = re.sub(r"\.0$", "", str(v).strip())
    m = re.fullmatch(r"(\d{4})[-/]?(\d{2})[-/]?(\d{2})", s)
    if not m:
        raise _invalid(f"bad date {v!r}")
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError as e:
        raise _invalid(f"bad date {v!r}") from e


def listing_from_frame(df: pd.DataFrame, *, source: str = "", content_sha: str = "") -> Listing:
    missing = [c for c in (COL_DATE, COL_CODE, COL_NAME, COL_MARKET) if c not in df.columns]
    if missing:
        raise _invalid(f"missing columns {missing}")
    if df.empty:
        raise _invalid("empty")
    days = {_as_of(v) for v in df[COL_DATE].unique()}
    if len(days) != 1:
        raise _invalid(f"multiple dates {sorted(days)[:5]}")
    as_of = days.pop()
    try:
        uni, msgs = build_universe_from_jpx(df.reset_index(drop=True), as_of, Path("."),
                                            category_cache=InMemoryCategoryCache())
    except ValueError as e:
        raise _invalid(str(e)) from e
    if msgs.alerts:
        raise _invalid("; ".join(msgs.alerts))
    warnings = list(msgs.warns)
    unknown = sorted(set(uni.loc[uni["universe_primary"] == "unknown", "market_product_raw"]))
    if unknown:
        warnings.append(f"unknown market categories: {unknown}")
    dom = uni[uni["universe_primary"] == "equity_domestic"]
    names = {str(c): str(n) for c, n in zip(dom["code"], dom["name"], strict=True)}
    if not names:
        raise _invalid("no domestic equities")
    validate_names(names)
    return Listing(as_of, names, source, content_sha, tuple(warnings))


def validate_names(names: Mapping[str, str]) -> None:
    bad = sorted(c for c, n in names.items() if not CODE_RE.fullmatch(str(c)) or not str(n).strip())
    if bad:
        raise _invalid(f"invalid code or empty name: {bad[:10]}")


def _read_table(data: bytes) -> pd.DataFrame:
    try:
        if data.startswith(b"PK"):
            return pd.read_excel(io.BytesIO(data), engine="openpyxl", dtype=object)
        if data.startswith(_XLS_MAGIC):
            return pd.read_excel(io.BytesIO(data), engine="xlrd", dtype=object)
    except ImportError as e:
        raise PipelineError("preflight_failed", f"excel reader missing: {e}") from e
    except (ValueError, KeyError, OSError, zipfile.BadZipFile) as e:
        raise _invalid(f"unreadable excel: {e}") from e
    except Exception as e:  # xlrd などは独自の例外を投げる
        raise _invalid(f"unreadable excel: {type(e).__name__}: {e}") from e
    try:
        return read_csv(data)
    except (ValueError, UnicodeDecodeError) as e:
        raise _invalid(f"neither excel nor csv: {e}") from e


def listing_from_bytes(data: bytes, *, source: str = "") -> Listing:
    return listing_from_frame(_read_table(data), source=source, content_sha=sha256(data))


def fetch_listing(fetcher: BytesFetcher, page_url: str) -> Listing:
    try:
        html = fetch_bytes(fetcher, page_url).decode("utf-8", errors="replace")
        urls = extract_excel_urls_from_html(html, page_url)
        if not urls:
            raise _invalid(f"no excel link on {page_url}")
        # 同じページに別の表があっても銘柄一覧（data_j）を優先する
        url = next((u for u in urls if "/data_j." in u), urls[0])
        data = fetch_bytes(fetcher, url)
    except FetchError as e:
        raise _invalid(f"fetch failed: {e}") from e
    if not data.startswith((b"PK", _XLS_MAGIC)):
        raise _invalid(f"{url} did not return excel")
    return listing_from_bytes(data, source=url)


def coerce_listing(value: Any) -> Listing:
    """注入された一覧を Listing にそろえる。"""
    if callable(value) and not isinstance(value, (Listing, pd.DataFrame)):
        value = value()
    if isinstance(value, Listing):
        if not value.names:
            raise _invalid("empty")
        validate_names(value.names)
        return value
    if isinstance(value, pd.DataFrame):
        return listing_from_frame(value)
    if isinstance(value, (bytes, bytearray)):
        return listing_from_bytes(bytes(value))
    if isinstance(value, (str, Path)):
        p = Path(value)
        try:
            return listing_from_bytes(p.read_bytes(), source=p.name)
        except OSError as e:
            raise _invalid(f"cannot read {p.name}: {e}") from e
    raise PipelineError("invalid_request", f"unsupported listing type {type(value).__name__}")
