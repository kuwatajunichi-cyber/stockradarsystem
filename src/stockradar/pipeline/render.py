"""日次 CSV から配布用 XLSX を作る。同じ入力からは同じバイト列を返す。"""
from __future__ import annotations

import io
import logging
import math
import re
import zipfile
from copy import copy
from datetime import date, datetime
from typing import Any

import pandas as pd
from openpyxl import load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.formatting.formatting import ConditionalFormattingList
from openpyxl.styles import Font, Protection
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import column_index_from_string, coordinate_from_string, range_boundaries
from openpyxl.worksheet.protection import SheetProtection

from stockradar.core.codec import read_csv
from stockradar.core.links import safe_url
from stockradar.core.outcome import PipelineError
from stockradar.core.settings import load_config, repo_root

log = logging.getLogger(__name__)

TEXT_COLUMNS = frozenset({"date", "code", "name", "candle_labels", "price_text", "event_cause_type",
                          "research_prompt_block", "event_status"})
LINK_FONT = Font(u="single", color="0563C1")
UNLOCKED = Protection(locked=False)


def anchors(wb: Any) -> dict[str, tuple[int, int]]:
    dn = wb.defined_names.get("headerAnchor")
    if dn is None:
        raise PipelineError("publish_failed", "template has no headerAnchor")
    out = {}
    for title, coord in dn.destinations:
        col, row = coordinate_from_string(coord.replace("$", "").split(":")[0])
        out[str(title)] = (row, column_index_from_string(col))
    if not out:
        raise PipelineError("publish_failed", "headerAnchor is empty")
    return out


def headers(ws: Any, row: int, col: int) -> list[str]:
    out: list[str] = []
    while True:
        v = ws.cell(row=row, column=col + len(out)).value
        if v is None or not str(v).strip():
            return out
        out.append(str(v).strip())


def _is_text(col: str) -> bool:
    return col in TEXT_COLUMNS or col.startswith("link_") or (
        col.startswith("event_news_") and not col.endswith("_score"))


def _number(v: str) -> float | None:
    if v == "":
        return None
    try:
        f = float(v)
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def _set(cell: Any, value: Any) -> None:
    if value is None or value == "":
        cell.value = None
        return
    if isinstance(value, str):
        cell.value = ILLEGAL_CHARACTERS_RE.sub("", value)[:32000]
        cell.data_type = "s"  # 外部由来の文字列を数式として解釈させない
    else:
        cell.value = value


def _protection() -> SheetProtection:
    return SheetProtection(sheet=True, sort=False, autoFilter=False, formatCells=True, insertRows=True,
                           insertColumns=True, deleteRows=True, deleteColumns=True, insertHyperlinks=True,
                           pivotTables=True, selectLockedCells=False, selectUnlockedCells=False)


def _extend_formatting(ws: Any, first: int, formatted_last: int, last: int, cols: range) -> None:
    for r in range(formatted_last + 1, last + 1):
        for c in cols:
            src = ws.cell(row=first, column=c)
            if src.has_style:
                ws.cell(row=r, column=c)._style = copy(src._style)
    new = ConditionalFormattingList()
    for cf in ws.conditional_formatting:
        ranges = []
        for rng in cf.sqref.ranges:
            bottom = last if rng.max_row >= formatted_last - 1 and rng.max_row > first else rng.max_row
            ranges.append(f"{get_column_letter(rng.min_col)}{rng.min_row}:{get_column_letter(rng.max_col)}{bottom}")
        for rule in cf.rules:
            new.add(" ".join(ranges), rule)
    ws.conditional_formatting = new


def _normalize(blob: bytes, stamp: datetime) -> bytes:
    """zip の時刻と更新日時を固定し、出力を決定的にする。"""
    src = zipfile.ZipFile(io.BytesIO(blob))
    buf = io.BytesIO()
    iso = stamp.strftime("%Y-%m-%dT%H:%M:%SZ").encode()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for name in src.namelist():
            data = src.read(name)
            if name == "docProps/core.xml":
                data = re.sub(rb"(<dcterms:(created|modified)[^>]*>)[^<]*", rb"\g<1>" + iso, data)
            info = zipfile.ZipInfo(name, date_time=(stamp.year, stamp.month, stamp.day, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 0
            dst.writestr(info, data)
    return buf.getvalue()


def stamp_xlsx(blob: bytes, tag: str) -> bytes:
    """内容を変えずに zip のコメントだけを変える。"""
    buf = io.BytesIO(blob)
    try:
        with zipfile.ZipFile(buf, "a") as z:
            z.comment = tag.encode("ascii")
    except zipfile.BadZipFile:
        raise PipelineError("publish_failed", "rendered workbook is not a zip") from None
    return buf.getvalue()


def render_xlsx(csv_data: bytes, day: date, *, template: bytes | None = None,
                config: dict[str, Any] | None = None) -> bytes:
    cfg = config or load_config("render_sheet.yaml")
    if "sheet_protection_password" in cfg:
        raise PipelineError("preflight_failed", "sheet_protection_password is retired")
    df = read_csv(csv_data)
    sort_col = cfg.get("sort_column")
    if sort_col:
        if sort_col not in df.columns:
            raise PipelineError("input_invalid", f"missing sort column {sort_col}")
        key = df[sort_col].map(_number).astype(float)
        order = pd.DataFrame({"k": key, "i": range(len(df))}).sort_values(
            ["k", "i"], ascending=[bool(cfg.get("sort_ascending", False)), True], na_position="last",
            kind="mergesort")["i"]
        df = df.iloc[order.to_numpy()]
    cols = {c: df[c].tolist() for c in df.columns}
    labels = cfg.get("link_label_map") or {}
    sources = cfg.get("hyperlink_source_map") or {}
    protect = bool(cfg.get("sheet_protection"))

    wb = load_workbook(io.BytesIO(template or (repo_root() / cfg["template_path"]).read_bytes()))
    rejected = 0
    for sheet, (hrow, hcol) in sorted(anchors(wb).items()):
        ws = wb[sheet]
        heads = headers(ws, hrow, hcol)
        missing = [h for h in heads if h not in cols]
        if missing:
            raise PipelineError("input_invalid", f"columns required by sheet {sheet}: {missing}")
        first = hrow + 1
        last = hrow + len(df)
        span = range(hcol, hcol + len(heads))
        formatted_last = ws.max_row
        # テンプレートに残った値を消す
        for (r, _c), cell in list(ws._cells.items()):
            if r >= first and cell.value is not None:
                cell.value = None
                cell.hyperlink = None
        if last > formatted_last >= first:
            _extend_formatting(ws, first, formatted_last, last, span)
        for i in range(len(df)):
            for c, h in zip(span, heads, strict=True):
                cell = ws.cell(row=first + i, column=c)
                v = cols[h][i]
                if h in sources:
                    _set(cell, v)
                    raw = cols[sources[h]][i] if sources[h] in cols else ""
                    if v.strip() and raw.strip():
                        url = safe_url(raw)
                        if url:
                            cell.hyperlink = url
                            cell.font = LINK_FONT
                        else:
                            rejected += 1
                elif h in labels:
                    url = safe_url(v)
                    if url:
                        _set(cell, labels[h])
                        cell.hyperlink = url
                        cell.font = LINK_FONT
                    else:
                        rejected += bool(v.strip())
                        _set(cell, None)
                elif _is_text(h):
                    _set(cell, v)
                else:
                    _set(cell, _number(v))
        bottom = max(last, first)
        if ws.auto_filter.ref:
            _, _, _, af_last = range_boundaries(ws.auto_filter.ref)
            bottom = max(bottom, af_last or 0)
        ws.auto_filter.ref = f"{get_column_letter(hcol)}{hrow}:{get_column_letter(span[-1])}{bottom}"
        if protect:
            for r in range(hrow, bottom + 1):
                for c in span:
                    ws.cell(row=r, column=c).protection = UNLOCKED
        log.info("rendered sheet=%s rows=%d", sheet, len(df))
    if rejected:
        log.warning("rejected %d links outside link policy", rejected)
    if protect:
        for ws in wb.worksheets:
            ws.protection = _protection()
    buf = io.BytesIO()
    wb.save(buf)
    return _normalize(buf.getvalue(), datetime(day.year, day.month, day.day))
