"""Web バンドルの物理表現。論理スキーマ web_asof_bundle_v1 は変えない。

列指向表現 (encoding = "columnar_v1"):
  head: rows と series 以外の最上位項目
  keys: 行のキー順
  rows: {key: [値...]}  テンプレート化した列は {index: 例外値}
  templates: {key: "{code}" を含む共通文字列}
  derived: series の最終値から復元する行キー
  dec: 小数桁
  series: {metric: [[整数差分 or null, ...] per row]}
JS 側の復号は workers/web-ui-static/ui/lib/bundle-codec.js。
"""
from __future__ import annotations

import json
from collections import Counter
from typing import Any

from stockradar.core.codec import gunz, gz

ENCODING = "columnar_v1"
DEC = 6
_LIMIT = 2**52


def _dumps(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _delta(values: list[Any]) -> list[int | None]:
    out: list[int | None] = []
    prev = 0
    for v in values:
        if v is None:
            out.append(None)
            continue
        cur = int(round(v * 10**DEC))
        if abs(cur) > _LIMIT:
            raise ValueError("value out of range")
        out.append(cur - prev)
        prev = cur
    return out


def _undelta(values: list[int | None]) -> list[float | None]:
    out: list[float | None] = []
    cur = 0
    for v in values:
        if v is None:
            out.append(None)
        else:
            cur += v
            out.append(cur / 10**DEC)
    return out


def encode(payload: dict[str, Any]) -> dict[str, Any]:
    rows = payload["rows"]
    series = payload["series"]
    if not rows:
        raise ValueError("empty rows")
    keys = list(rows[0])
    if any(list(r) != keys for r in rows):
        raise ValueError("heterogeneous rows")
    codes = [r["code"] for r in rows]
    metrics = list(series[codes[0]])
    if any(list(series[c]) != metrics for c in codes):
        raise ValueError("heterogeneous series")
    derived = [k for k in keys if k in metrics]
    cols: dict[str, Any] = {}
    templates: dict[str, str] = {}
    for k in keys:
        if k in derived:
            continue
        col = [r[k] for r in rows]
        if k.startswith("link_") and all(isinstance(v, str) or v is None for v in col):
            t = [None if v is None else v.replace(c, "{code}") for c, v in zip(codes, col, strict=True)]
            common = Counter(t).most_common(1)[0][0]
            if common is not None:
                templates[k] = common
                cols[k] = {str(i): v for i, v in enumerate(t) if v != common}
                continue
        cols[k] = col
    return {
        "encoding": ENCODING,
        "dec": DEC,
        "head": {k: v for k, v in payload.items() if k not in ("rows", "series")},
        "keys": keys,
        "derived": derived,
        "templates": templates,
        "rows": cols,
        "series": {m: [_delta(series[c][m]) for c in codes] for m in metrics},
    }


def decode(obj: dict[str, Any]) -> dict[str, Any]:
    enc = obj.get("encoding")
    if enc is None:
        return obj
    if enc != ENCODING or obj.get("dec") != DEC:
        raise ValueError(f"unsupported bundle encoding: {enc}")
    codes = obj["rows"]["code"]
    derived = set(obj["derived"])
    series = {c: {m: _undelta(cols[i]) for m, cols in obj["series"].items()} for i, c in enumerate(codes)}
    rows = []
    for i, c in enumerate(codes):
        row: dict[str, Any] = {}
        for k in obj["keys"]:
            if k in derived:
                row[k] = series[c][k][-1]
            elif k in obj["templates"]:
                v = obj["rows"][k].get(str(i), obj["templates"][k])
                row[k] = None if v is None else v.replace("{code}", c)
            else:
                row[k] = obj["rows"][k][i]
        rows.append(row)
    return {**obj["head"], "rows": rows, "series": series}


def pack(payload: dict[str, Any], columnar: bool = True) -> tuple[bytes, str]:
    """(gzip バイト列, 使用した表現)。往復一致しなければ従来表現に落とす。"""
    if columnar:
        try:
            enc = encode(payload)
            if decode(enc) == payload:
                return gz(_dumps(enc)), ENCODING
        except (ValueError, KeyError, TypeError, IndexError, OverflowError):
            pass
    return gz(_dumps(payload)), "plain"


def unpack(blob: bytes) -> dict[str, Any]:
    return decode(json.loads(gunz(blob).decode("utf-8")))
