"""月次成果物（決定的な zip）の組み立てと読込。"""
from __future__ import annotations

import io
import json
import re
import zipfile
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import pandas as pd

from stockradar.core import calendar as cal
from stockradar.core.codec import canonical_json, csv_bytes, gunz, read_csv, sha256
from stockradar.core.outcome import PipelineError
from stockradar.selection.common import CODE_RE, add_months, month_end, month_of_slot
from stockradar.store.api import Store, StoredObject
from stockradar.utils.external_links import build_external_links

MEMBERS = ("core", "ipo", "illiquid")
FILES = {m: f"equity_domestic_{m}_with_name.csv" for m in MEMBERS}
CORE_FILE = FILES["core"]
EVIDENCE_FILE = "evidence.csv"
MANIFEST_FILE = "manifest.json"
CHECKSUM_KEY = "bundle_files"
COLUMNS = ["code", "name", *build_external_links("0000", "canonical")]
_MAX_UNPACKED = 200 * 1024 * 1024
_TAG_RE = re.compile(r"monthly-(\d{4})(\d{2})(\d{2})")


def _invalid(msg: str) -> PipelineError:
    return PipelineError("input_invalid", f"monthly bundle: {msg}")


def member_frame(names: Mapping[str, str]) -> pd.DataFrame:
    rows = [{"code": c, "name": names[c], **build_external_links(c, "canonical")} for c in sorted(names)]
    return pd.DataFrame(rows, columns=COLUMNS, dtype=object)


def member_csv(names: Mapping[str, str]) -> bytes:
    return csv_bytes(member_frame(names))


def parse_members(data: bytes, what: str) -> pd.DataFrame:
    """code, name を持つ CSV を検証して読む。0 バイトは空の表。"""
    try:
        raw = gunz(data)
        if not raw.strip():
            return member_frame({})
        df = read_csv(raw)
    except (ValueError, OSError, EOFError, zlib.error) as e:
        raise _invalid(f"unreadable {what}: {e}") from e
    if not {"code", "name"} <= set(df.columns):
        raise _invalid(f"{what} lacks code/name columns")
    df["code"] = df["code"].str.strip()
    bad = [c for c in df["code"] if not CODE_RE.fullmatch(c)]
    if bad:
        raise _invalid(f"{what} has invalid codes {bad[:5]}")
    if df["code"].duplicated().any():
        raise _invalid(f"{what} has duplicate codes")
    return df


def _check_name(name: str) -> None:
    if not name or name in (".", "..") or any(ch in name for ch in "/\\:") or name == MANIFEST_FILE:
        raise _invalid(f"invalid member name {name!r}")


def pack_monthly(files: dict[str, bytes], manifest: dict) -> bytes:
    """同じ入力から同じバイト列になる zip。core は必須。"""
    if CORE_FILE not in files:
        raise _invalid(f"{CORE_FILE} is required")
    sums = {}
    for name in sorted(files):
        _check_name(name)
        if not isinstance(files[name], (bytes, bytearray)):
            raise _invalid(f"{name} is not bytes")
        sums[name] = sha256(bytes(files[name]))
    doc = {**dict(manifest or {}), CHECKSUM_KEY: sums}
    entries = {**{k: bytes(v) for k, v in files.items()}, MANIFEST_FILE: canonical_json(doc)}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name in sorted(entries):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o644 << 16
            z.writestr(info, entries[name], compresslevel=9)
    return buf.getvalue()


@dataclass(frozen=True)
class MonthlyBundle:
    files: dict[str, bytes]
    manifest: dict[str, Any]

    @property
    def public(self) -> dict[str, bytes]:
        """配布対象の 3 ファイル。"""
        return {f: self.files[f] for f in FILES.values() if f in self.files}

    @property
    def evidence(self) -> bytes | None:
        return self.files.get(EVIDENCE_FILE)

    def members(self, member: str) -> pd.DataFrame:
        data = self.files.get(FILES[member])
        return member_frame({}) if data is None else parse_members(data, FILES[member])


def unpack_monthly(data: bytes) -> MonthlyBundle:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos = [i for i in z.infolist() if not i.is_dir()]
            if sum(i.file_size for i in infos) > _MAX_UNPACKED:
                raise _invalid("too large")
            entries: dict[str, bytes] = {}
            for i in infos:
                name = i.filename.rsplit("/", 1)[-1]
                if name in entries:
                    raise _invalid(f"duplicate member {name}")
                entries[name] = z.read(i)
    except (zipfile.BadZipFile, zlib.error, OSError, EOFError, NotImplementedError, RuntimeError) as e:
        raise _invalid(f"unreadable zip: {e}") from e
    raw = entries.pop(MANIFEST_FILE, None)
    try:
        manifest = json.loads(raw.decode("utf-8")) if raw is not None else {}
    except ValueError as e:
        raise _invalid(f"unreadable manifest: {e}") from e
    if not isinstance(manifest, dict):
        raise _invalid("manifest is not an object")
    sums = manifest.get(CHECKSUM_KEY)
    if sums is not None and sums != {k: sha256(v) for k, v in entries.items()}:
        raise _invalid("checksum mismatch")
    return MonthlyBundle(entries, manifest)


def load_bundle(store: Store, obj: StoredObject) -> MonthlyBundle:
    return unpack_monthly(store.read(obj))


def load_core(bundle: MonthlyBundle) -> pd.DataFrame:
    core = bundle.members("core")
    if core.empty:
        raise PipelineError("monthly_missing", "monthly core is empty or missing")
    return core


def infer_jpx_as_of(built_on: date, publish_session: int = 3) -> date:
    """built_on に入手できたはずの一覧の基準日。掲載日当日は保守的に前の版とみなす。"""
    first = built_on.replace(day=1)
    publish = cal.shift(first - timedelta(days=1), publish_session)
    return month_end(add_months(first, -1 if built_on > publish else -2))


def _opt_day(v: Any) -> date | None:
    if not v:
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def jpx_as_of(obj: StoredObject, manifest: Mapping[str, Any], publish_session: int = 3) -> tuple[date, bool]:
    """(基準日, 推定か)。"""
    for src in (manifest, obj.meta or {}):
        if src.get("jpx_as_of"):
            d = _opt_day(src["jpx_as_of"])
            if d is None:
                raise _invalid(f"bad jpx_as_of {src['jpx_as_of']!r}")
            return d, False
    month = month_of_slot(obj.slot)
    built = month
    # 旧 manifest の snapshot_date は常に月初なので、タグの実行日を優先する
    for src in (manifest, obj.meta or {}):
        for v in src.values():
            for cand in (v.values() if isinstance(v, Mapping) else (v,)):
                m = _TAG_RE.search(cand) if isinstance(cand, str) else None
                d = _opt_day("-".join(m.groups())) if m else None
                if d and d.replace(day=1) == month:
                    built = max(built, d)
    return infer_jpx_as_of(built, publish_session), True


def list_monthly(store: Store, end: str) -> list[StoredObject]:
    objs = store.list("monthly", end=end)
    for o in objs:
        month_of_slot(o.slot)
    return sorted(objs, key=lambda o: o.slot)


def require_id(obj: StoredObject) -> None:
    if not str(obj.id or "").strip():
        raise PipelineError("monthly_missing", f"monthly {obj.slot} has empty id")
