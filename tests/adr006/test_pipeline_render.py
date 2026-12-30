from __future__ import annotations

import io
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.workbook.defined_name import DefinedName

from stockradar.core.codec import csv_bytes, read_csv
from stockradar.core.outcome import PipelineError
from stockradar.core.settings import load_config, repo_root
from stockradar.pipeline.render import anchors, headers, render_xlsx

pytestmark = pytest.mark.unit
DAY = date(2026, 12, 29)
SAMPLE = Path(__file__).parents[1] / "fixtures" / "adr006" / "pipeline" / "sample.csv"
HEADS = ["date", "code", "name", "link_kabutan", "z_turnover_60", "event_news_1_title"]


def _template(rows: int = 20) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "S"
    for i, h in enumerate(HEADS, 1):
        ws.cell(row=3, column=i, value=h)
    for r in range(4, rows + 1):
        ws.cell(row=r, column=1, value=datetime(2026, 2, 20))  # 残存値
        ws.cell(row=r, column=5).number_format = "0.0"
    ws.auto_filter.ref = f"A3:F{rows}"
    ws.conditional_formatting.add(f"E1:E{rows}", FormulaRule(formula=["E1>1"]))
    wb.defined_names["headerAnchor"] = DefinedName("headerAnchor", attr_text="S!$A$3")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _ws(blob: bytes):
    return load_workbook(io.BytesIO(blob))["S"]


def test_leftover_values_cleared_and_sorted():
    ws = _ws(render_xlsx(SAMPLE.read_bytes(), DAY, template=_template()))
    filled = [r for r in range(4, ws.max_row + 1) if ws.cell(row=r, column=1).value is not None]
    assert filled == list(range(4, 10))
    z = [ws.cell(row=r, column=5).value for r in filled]
    assert z == sorted(z, reverse=True) and isinstance(z[0], float)
    assert ws["D4"].value == "概要" and ws["D4"].hyperlink.target.startswith("https://kabutan.jp/")


def test_more_rows_than_template():
    df = read_csv(SAMPLE.read_bytes())
    big = pd.concat([df] * 6, ignore_index=True)
    ws = _ws(render_xlsx(csv_bytes(big), DAY, template=_template()))
    assert ws.cell(row=39, column=2).value
    assert ws.cell(row=39, column=5).number_format == "0.0"
    assert ws.auto_filter.ref == "A3:F39"
    assert [str(c.sqref) for c in ws.conditional_formatting] == ["E1:E39"]
    assert ws.cell(row=39, column=2).protection.locked is False


def test_unsafe_links_and_formulas():
    df = read_csv(SAMPLE.read_bytes()).head(1)
    df["event_news_1_title"] = "=HYPERLINK(1)"
    df["event_news_1_url"] = "https://kabutan.jp.evil.example/x"
    df["link_kabutan"] = "javascript:alert(1)"
    ws = _ws(render_xlsx(csv_bytes(df), DAY, template=_template()))
    assert ws["F4"].hyperlink is None and ws["F4"].data_type == "s"
    assert ws["D4"].hyperlink is None and ws["D4"].value is None


def test_deterministic_and_passwordless():
    t = _template()
    a = render_xlsx(SAMPLE.read_bytes(), DAY, template=t)
    assert a == render_xlsx(SAMPLE.read_bytes(), DAY, template=t)
    ws = _ws(a)
    assert ws.protection.sheet and not ws.protection.password and not ws.protection.hashValue
    assert "sheet_protection_password" not in load_config("render_sheet.yaml")


def test_missing_column_fails():
    df = read_csv(SAMPLE.read_bytes()).drop(columns=["name"])
    with pytest.raises(PipelineError):
        render_xlsx(csv_bytes(df), DAY, template=_template())


def test_repository_templates_are_empty():
    cols = set(read_csv(SAMPLE.read_bytes()).columns)
    active = repo_root() / load_config("render_sheet.yaml")["template_path"]
    for path in sorted((repo_root() / "config" / "templates").glob("*.xlsx")):
        wb = load_workbook(path)
        for sheet, (r, c) in anchors(wb).items():
            ws = wb[sheet]
            assert not [k for k, cell in ws._cells.items() if k[0] > r and cell.value is not None], path.name
            if path == active:
                assert set(headers(ws, r, c)) <= cols
