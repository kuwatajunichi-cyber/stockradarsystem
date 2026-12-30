"""日次 snapshot の組み立てと読み取り。形式は stockradar.storage.derived_snapshot。"""
from __future__ import annotations

import io
import json
import math
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from stockradar.core.codec import gunz
from stockradar.core.outcome import PipelineError
from stockradar.engine.catalog import Catalog, all_catalogs
from stockradar.engine.compute import to_date, typed_column
from stockradar.engine.frames import check_int, codes_of, numeric, require_columns, require_day
from stockradar.metrics.normalize_instrument_code import normalize_instrument_code
from stockradar.storage.derived_snapshot import (
    LATEST_FLAGS_KEY,
    build_snapshot_manifest_bytes,
    build_snapshot_parquet_bytes,
    build_snapshot_rows,
    compute_object_sha256,
    compute_snapshot_logical_digest,
    dump_canonical_json,
    snapshot_content_type,
)
from stockradar.store.api import DerivedPart

WRITER_VERSION = "adr006-engine-v1"
WRITER_WORKFLOW = "daily.yml"
_META = ("trade_date", "instrument_code", LATEST_FLAGS_KEY)


def build_snapshot_parts(frame: pd.DataFrame, catalog: Catalog, *, set_id: str, run_date: date,
                         input_fingerprint: str, input_id: str | None) -> list[DerivedPart]:
    """snapshot と snapshot_manifest の 2 オブジェクト。同じ入力からは同じ内容になる。"""
    day = to_date(run_date)
    if not set_id or not str(set_id).strip():
        raise PipelineError("invalid_request", "set_id is required")
    if not input_fingerprint or not str(input_fingerprint).strip():
        raise PipelineError("invalid_request", "input_fingerprint is required")
    require_columns(frame, ["code", *catalog.metric_keys])
    if len(frame) == 0:
        raise PipelineError("input_invalid", "empty frame")
    require_day(frame, day)
    codes = codes_of(frame)
    cols: dict[str, list[Any]] = {}
    for m in catalog.metrics:
        v = numeric(frame, m.key)
        if m.value_type == "int":
            cols[m.key] = [None if math.isnan(x) else int(x) for x in check_int(v, m.key).tolist()]
        else:
            cols[m.key] = [None if math.isnan(x) else x for x in v.tolist()]
    by_code = {c: {k: col[i] for k, col in cols.items()} for i, c in enumerate(codes)}
    iso = day.isoformat()
    try:
        rows = build_snapshot_rows(trade_date=iso, metric_set_version_id=set_id,
                                   metric_keys_ordered=catalog.metric_keys,
                                   metric_types=catalog.value_types, values_by_instrument=by_code)
        logical, _ = compute_snapshot_logical_digest(trade_date=iso, metric_set_version_id=set_id, rows=rows)
        blob = build_snapshot_parquet_bytes(trade_date=iso, rows=rows)
    except (ValueError, ArithmeticError) as exc:
        raise PipelineError("snapshot_failed", str(exc)) from exc
    # 世代 ID は書込み時に決まるため manifest には持たない
    manifest = json.loads(build_snapshot_manifest_bytes(
        trade_date=iso, metric_set_version_id=set_id, generation_id="", logical_digest=logical,
        object_sha256=compute_object_sha256(blob), object_size=len(blob),
        layer1_input_fingerprint=input_fingerprint, writer_workflow=WRITER_WORKFLOW,
        set_fingerprint=catalog.fingerprint, source_github_run_id=0, row_count=len(rows),
        metric_keys_ordered=catalog.metric_keys, mode="", writer_version=WRITER_VERSION,
    ))
    manifest.update({"generation_id": None, "source_github_run_id": None, "mode": None,
                     "input_id": None if input_id is None else str(input_id)})
    return [
        DerivedPart("snapshot", blob, logical, snapshot_content_type(blob)),
        DerivedPart("snapshot_manifest", dump_canonical_json(manifest), logical, "application/json"),
    ]


def _known_types() -> dict[str, str]:
    return {k: t for c in all_catalogs() for k, t in c.value_types.items()}


def _from_parquet(raw: bytes) -> tuple[list[str], dict[str, list[Any]], dict[str, str]]:
    import pyarrow as pa
    import pyarrow.parquet as pq

    table = pq.read_table(io.BytesIO(raw))
    if "instrument_code" not in table.column_names:
        raise ValueError("instrument_code column missing")
    if "trade_date" in table.column_names and len(set(table["trade_date"].to_pylist())) > 1:
        raise ValueError("multiple trade dates")
    data: dict[str, list[Any]] = {}
    types: dict[str, str] = {}
    for field in table.schema:
        if field.name in _META:
            continue
        data[field.name] = table[field.name].to_pylist()
        if pa.types.is_integer(field.type):
            types[field.name] = "int"
    return table["instrument_code"].to_pylist(), data, types


def _from_json(raw: bytes) -> tuple[list[str], dict[str, list[Any]], dict[str, str]]:
    obj = json.loads(raw.decode("utf-8"))
    if not isinstance(obj, dict) or not obj:
        raise ValueError("snapshot JSON must be a non-empty object")
    types: dict[str, str] = {}
    records: dict[str, dict[str, Any]] = {}
    if obj.get("format") == "json_fallback":
        for row in obj["rows"]:
            rec: dict[str, Any] = {}
            for atom in row["values"]:
                rec[atom["metric_key"]] = atom.get("value")
                types[atom["metric_key"]] = atom["type"]
            records[row["instrument_code"]] = rec
    else:
        # 旧 derived-inputs/snapshots の {code: {metric: value}}
        for code, rec in obj.items():
            if not isinstance(rec, dict) or len(str(code)) > 5:
                raise ValueError("unrecognized snapshot JSON")
            records[code] = {k: v for k, v in rec.items() if k != LATEST_FLAGS_KEY}
    keys = list(dict.fromkeys(k for rec in records.values() for k in rec))
    return list(records), {k: [rec.get(k) for rec in records.values()] for k in keys}, types


def read_snapshot(b: bytes) -> pd.DataFrame:
    """新旧の snapshot を読む。index は code、列は指標キー。"""
    try:
        raw = gunz(b)
        codes, data, types = _from_parquet(raw) if raw[:4] == b"PAR1" else _from_json(raw)
        codes = [normalize_instrument_code(str(c)) for c in codes]
        if len(set(codes)) != len(codes):
            raise ValueError("duplicate codes")
        known = _known_types()
        out: dict[str, Any] = {}
        for key, col in data.items():
            vtype = known.get(key) or types.get(key, "float")
            arr = np.array([np.nan if v is None else float(v) for v in col], dtype=float)
            out[key] = typed_column(check_int(arr, key) if vtype == "int" else arr, vtype)
    except PipelineError:
        raise
    except Exception as exc:
        raise PipelineError("input_invalid", f"unreadable snapshot: {exc}") from exc
    frame = pd.DataFrame(out, index=pd.Index(codes, name="code", dtype=object))
    return frame.sort_index()
