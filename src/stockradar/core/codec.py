"""ハッシュ・決定的な直列化。"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import math
from typing import Any

import numpy as np
import pandas as pd

from stockradar.core.outcome import Outcome


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def digest(obj: Any) -> str:
    return sha256(canonical_json(obj))


def gz(data: bytes) -> bytes:
    return gzip.compress(data, compresslevel=9, mtime=0)


def gunz(data: bytes) -> bytes:
    """gzip なら展開し、そうでなければそのまま返す（旧データ互換）。"""
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


def csv_bytes(df: pd.DataFrame) -> bytes:
    return df.to_csv(index=False, lineterminator="\n").encode("utf-8-sig")


def read_csv(data: bytes) -> pd.DataFrame:
    """全列を文字列で読む。空欄は空文字。"""
    return pd.read_csv(io.BytesIO(gunz(data)), dtype=str, keep_default_na=False, encoding="utf-8-sig")


def jsonable(obj: Any) -> Any:
    """jsonb に入る形へ直す（NaN は null）。"""
    if isinstance(obj, dict):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [jsonable(v) for v in (sorted(obj, key=str) if isinstance(obj, (set, frozenset)) else obj)]
    if isinstance(obj, Outcome):
        return jsonable(obj.to_dict())
    if isinstance(obj, np.generic):
        obj = obj.item()
    if isinstance(obj, np.ndarray):
        return jsonable(obj.tolist())
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    return str(obj)
