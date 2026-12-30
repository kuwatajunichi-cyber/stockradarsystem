"""不変の価格ストア。parquet をまとめた決定的な zip として直列化する。"""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field, fields, replace
from datetime import date
from typing import Any, TypeVar

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from stockradar.core.codec import canonical_json, sha256
from stockradar.core.outcome import PipelineError
from stockradar.prices import gate
from stockradar.prices.adjust import POLICIES, derive
from stockradar.prices.config import from_day, iso, norm_code, to_day
from stockradar.prices.model import (KINDS, Action, Exclusion, Exemption, Finding, LegacyBasis, Mismatch,
                                     Quarantine, SeriesData, make_series)
from stockradar.prices.overrides import Overrides, View
from stockradar.prices.series import POLICY_SPLIT_AND_DIVIDEND, PriceSeries

FORMAT = "adr006-prices-2"
ABSENT, NO_BARS, QUARANTINED, UNVERIFIED = "absent", "no_bars", "quarantined", "unverified"
_S, _I, _F, _B = pa.string(), pa.int32(), pa.float64(), pa.bool_()
_BAR_COLS = ("open", "high", "low", "close", "volume")


def _schema(cls: type, types: dict[str, pa.DataType]) -> pa.Schema:
    return pa.schema([(f.name, types[f.name]) for f in fields(cls)])


_SCHEMAS: dict[str, pa.Schema] = {
    "meta": pa.schema([("key", _S), ("value", _S)]),
    "codes": pa.schema([("code", _S), ("n", _I), ("legacy", _B), ("listing", _S), ("trim_before", _I)]),
    "bars": pa.schema([("code", _S), ("day", _I), *((c, _F) for c in _BAR_COLS)]),
    "filled": pa.schema([("code", _S), ("day", _I)]),
    "actions": pa.schema([("code", _S), ("day", _I), ("kind", _S), ("value", _F), ("first_seen", _I),
                          ("revision", _I)]),
    "overrides": pa.schema([("code", _S), ("entry", _S)]),
    "quarantine": _schema(Quarantine, {"code": _S, "day": _I, "kind": _S, "ratio": _F, "since": _I,
                                       "stable_since": _I, "state": _S, "closed": _I, "note": _S}),
    "findings": _schema(Finding, {"code": _S, "day": _I, "kind": _S, "detail": _S}),
    "exclusions": _schema(Exclusion, {"code": _S, "day": _I, "reason": _S, "late": _S}),
    "exemptions": _schema(Exemption, {"code": _S, "since": _I, "kind": _S}),
    "mismatches": _schema(Mismatch, {"code": _S, "id": _S, "kind": _S, "first": _I, "last": _I, "since": _I,
                                     "state": _S, "cause": _S, "observed": _S}),
    "legacy": _schema(LegacyBasis, {"code": _S, "delisted": _I, "reason": _S, "source": _S}),
}


def _table(name: str, rows: Iterable[tuple]) -> pa.Table:
    sch = _SCHEMAS[name]
    cols: list[Any] = list(zip(*rows)) or [[] for _ in sch]
    return pa.Table.from_arrays([pa.array(list(c), type=f.type) for c, f in zip(cols, sch)], schema=sch)


def _rows(t: pa.Table) -> list[tuple]:
    return list(zip(*(t.column(i).to_pylist() for i in range(t.num_columns))))


def _dump(name: str, cls: type, objs: Iterable[Any]) -> pa.Table:
    names = [f.name for f in fields(cls)]
    return _table(name, (tuple(getattr(o, n) for n in names) for o in objs))


def _parquet(t: pa.Table) -> bytes:
    buf = io.BytesIO()
    pq.write_table(t, buf, compression="zstd", compression_level=3, use_dictionary=True,
                   write_statistics=False, row_group_size=1 << 20, store_schema=False, version="2.6")
    return buf.getvalue()


@dataclass
class State:
    """ストアの中身。更新処理は複製した State を組み立てて新しいストアを作る。"""
    meta: dict[str, str] = field(default_factory=dict)
    series: dict[str, SeriesData] = field(default_factory=dict)
    overrides: Overrides = field(default_factory=Overrides)
    quarantine: dict[tuple[str, int], Quarantine] = field(default_factory=dict)
    findings: dict[str, tuple[Finding, ...]] = field(default_factory=dict)
    exclusions: dict[tuple[str, int], Exclusion] = field(default_factory=dict)
    exemptions: dict[str, Exemption] = field(default_factory=dict)
    mismatches: dict[tuple[str, str], Mismatch] = field(default_factory=dict)
    legacy: dict[str, LegacyBasis] = field(default_factory=dict)

    def copy(self) -> "State":
        return State(dict(self.meta), dict(self.series), self.overrides, dict(self.quarantine),
                     dict(self.findings), dict(self.exclusions), dict(self.exemptions),
                     dict(self.mismatches), dict(self.legacy))

    def unresolved(self) -> dict[str, Mismatch]:
        return {m.code: m for m in self.mismatches.values() if m.blocking}

    def kept(self, code: str) -> list[Mismatch]:
        return [m for k, m in sorted(self.mismatches.items()) if k[0] == code and m.state == "kept"]

    def blocks(self) -> dict[str, tuple[tuple[int, str], ...]]:
        """銘柄ごとに読み出しを止める (開始日, 理由)。更新と読み出しで共用する唯一の判定材料。"""
        out: dict[str, list[tuple[int, str]]] = {}
        for c, qs in self.blocking().items():
            out[c] = [(min(q.day for q in qs), QUARANTINED)]
        for c, m in self.unresolved().items():
            out.setdefault(c, []).append((m.affects_from, UNVERIFIED))
        return {c: tuple(v) for c, v in out.items()}

    def geti(self, key: str, default: int = 0) -> int:
        v = self.meta.get(key)
        return int(v) if v else default

    def getf(self, key: str, default: float) -> float:
        v = self.meta.get(key)
        return float(v) if v else default

    def blocking(self) -> dict[str, list[Quarantine]]:
        out: dict[str, list[Quarantine]] = {}
        for k in sorted(self.quarantine):
            q = self.quarantine[k]
            if q.blocking:
                out.setdefault(q.code, []).append(q)
        return out


T = TypeVar("T", bound="PriceStore")


def blocked_by(blocks: tuple[tuple[int, str], ...], day: int) -> str | None:
    """day 時点で読み出しを止める理由。隔離を未照合より優先する。"""
    for start, why in blocks:
        if start <= day:
            return why
    return None


@dataclass
class SeriesView:
    """asof 時点で使える系列と、使えない銘柄の理由。"""
    series: dict[str, PriceSeries]
    unavailable: dict[str, str]


@dataclass
class RangeView:
    """複数日の投影用。series は最終日まで、blocked は銘柄ごとの (開始日, 理由)。"""
    series: dict[str, PriceSeries]
    blocked: dict[str, tuple[tuple[date, str], ...]]
    absent: list[str]


class PriceStore:
    """未調整 OHLCV・権利台帳・補正表・隔離状態を持つ不変オブジェクト。"""

    KIND = "prices"

    def __init__(self, state: State | None = None):
        self._st = state or State()
        self._views: dict[str, View] = {}
        self._block = self._st.blocks()

    # ---- 内部 ----
    def _state(self) -> State:
        return self._st

    def _key(self, code: Any) -> str:
        return norm_code(code)

    def _view(self, code: str) -> View:
        v = self._views.get(code)
        if v is None:
            v = self._views[code] = self._st.overrides.view(self._st.series[code])
        return v

    def _max_yield(self) -> float:
        return self._st.getf("invalid_dividend_yield", 0.5)

    # ---- 公開 ----
    def codes(self) -> list[str]:
        return sorted(self._st.series)

    def last_date(self) -> date | None:
        last = max((int(s.days[-1]) for s in self._st.series.values() if len(s)), default=None)
        return None if last is None else from_day(last)

    def start_date(self) -> date | None:
        d = self._st.geti("start")
        return from_day(d) if d else None

    def load_series(self, codes: Iterable[str], asof: date, policy: str = POLICY_SPLIT_AND_DIVIDEND
                    ) -> dict[str, PriceSeries]:
        """asof 以前のイベントだけで調整した系列。使えない銘柄は結果に含めない。"""
        return self.load_view(codes, asof, policy).series

    def load_view(self, codes: Iterable[str], asof: date, policy: str = POLICY_SPLIT_AND_DIVIDEND) -> SeriesView:
        """load_series に、使えない銘柄の理由（absent / quarantined / unverified / no_bars）を添える。"""
        if policy not in POLICIES:
            raise PipelineError("invalid_request", f"unknown policy: {policy}")
        day = to_day(asof)
        out = SeriesView({}, {})
        for req in ([codes] if isinstance(codes, str) else codes):
            c = self._key(req)
            if c not in self._st.series:
                out.unavailable[req] = ABSENT
                continue
            why = blocked_by(self._block.get(c, ()), day)
            got = None if why else self._derive(c, day, policy)
            if got is None:
                out.unavailable[req] = why or NO_BARS
            else:
                out.series[req] = got
        return out

    def _derive(self, c: str, day: int, policy: str = POLICY_SPLIT_AND_DIVIDEND) -> PriceSeries | None:
        v = self._view(c)
        if not len(v.days) or v.days[0] > day:
            return None
        return derive(c, v.days, v.values, v.actions, day, policy, legacy=self._st.series[c].legacy,
                      max_yield=self._max_yield())

    def load_range(self, codes: Iterable[str], last: date) -> RangeView:
        """複数日をまとめて扱うための系列と、日ごとの利用可否。
        各日の可否は load_view と同じ判定に従う。利用側は blocked の開始日以降を使ってはならない。"""
        day = to_day(last)
        out = RangeView({}, {}, [])
        for req in codes:
            c = self._key(req)
            if c not in self._st.series:
                out.absent.append(req)
                continue
            bl = tuple((from_day(d), why) for d, why in self._block.get(c, ()) if d <= day)
            if bl:
                out.blocked[req] = bl
            got = self._derive(c, day)
            if got is not None:
                out.series[req] = got
        return out

    def action_days(self, codes: Iterable[str], after: date, last: date) -> dict[str, list[date]]:
        """after < 権利落ち日 <= last の、補正後の権利イベント日。"""
        lo, hi = to_day(after), to_day(last)
        out: dict[str, list[date]] = {}
        for req in codes:
            c = self._key(req)
            if c in self._st.series and not self._st.series[c].legacy:
                ds = sorted({d for d, _ in self._view(c).actions if lo < d <= hi})
                if ds:
                    out[req] = [from_day(d) for d in ds]
        return out

    def settled_through(self) -> date | None:
        d = self._st.geti("settled_through")
        return from_day(d) if d else None

    def mismatches(self) -> list[dict[str, Any]]:
        return [mismatch_dict(self._st.mismatches[k]) for k in sorted(self._st.mismatches)]

    def legacy_codes(self) -> dict[str, dict[str, str]]:
        """旧データ扱いの銘柄と、その根拠。"""
        return {c: {"delisted": iso(b.delisted), "reason": b.reason, "source": b.source}
                for c, b in sorted(self._st.legacy.items())}

    def fingerprint(self, codes: Iterable[str], asof: date) -> str:
        """計算入力の論理ハッシュ。取得時刻・改訂履歴・対象外銘柄・asof より後は含めない。"""
        day = to_day(asof)
        h = hashlib.sha256(f"{FORMAT}|{self.KIND}|{iso(day)}|{self._max_yield()!r}\n".encode())
        for c in sorted({self._key(x) for x in codes}):
            s = self._st.series.get(c)
            h.update(f"\n#{c}|".encode())
            if s is None:
                h.update(b"absent")
                continue
            n = s.upto(day)
            acts = [[d, k, repr(val)] for (d, k), val in s.actions.items() if d <= day]
            h.update(canonical_json([s.legacy, s.trim_before, n, acts]))
            h.update(s.days[:n].astype("<i4").tobytes())
            h.update((s.values[:n] + 0.0).astype("<f8").tobytes())
            h.update(self._st.overrides.logical(c, day))
        return h.hexdigest()

    def flags(self, asof: date | None = None) -> dict[str, list[dict[str, str]]]:
        """銘柄ごとの注意フラグ（自動解除、確認待ち、旧データ、補完足など）。"""
        day = to_day(asof) if asof is not None else 2**31
        out: dict[str, list[dict[str, str]]] = {}

        def add(c: str, d: int, kind: str, detail: str = "") -> None:
            if d <= day:
                out.setdefault(c, []).append({"date": iso(d), "kind": kind, "detail": detail})

        for k in sorted(self._st.quarantine):
            q = self._st.quarantine[k]
            if q.state in ("auto_released", "active", "long_hold"):
                add(q.code, q.day, f"quarantine_{q.state}", f"{q.kind} ratio={q.ratio:.4f}")
        for mk in sorted(self._st.mismatches):
            m = self._st.mismatches[mk]
            add(m.code, m.first, f"mismatch_{m.state}", f"{m.kind} {m.id} {m.cause}".strip())
        for c in sorted(self._st.findings):
            for f in self._st.findings[c]:
                if f.kind not in gate.PASS_KINDS:
                    add(c, f.day, f.kind, f.detail)
        for c in sorted(self._st.series):
            s = self._st.series[c]
            if s.legacy and len(s):
                b = self._st.legacy.get(c)
                add(c, int(s.days[0]), "legacy_adjusted", f"delisted={iso(b.delisted)}" if b else "")
            for d in sorted(s.filled):
                add(c, d, "legacy_filled")
        return out

    def findings(self) -> list[dict[str, str]]:
        return [{"code": f.code, "date": iso(f.day), "kind": f.kind, "detail": f.detail}
                for c in sorted(self._st.findings) for f in self._st.findings[c]]

    def quarantines(self) -> list[dict[str, Any]]:
        return [quarantine_dict(self._st.quarantine[k]) for k in sorted(self._st.quarantine)]

    def actions(self, code: str) -> list[dict[str, Any]]:
        """権利台帳（全改訂、補正前）。"""
        s = self._st.series.get(self._key(code))
        return [] if s is None else [
            {"date": iso(a.day), "kind": a.kind, "value": a.value, "first_seen": iso(a.first_seen),
             "revision": a.revision} for a in s.ledger]

    def exclusions(self) -> list[dict[str, str]]:
        return [{"code": e.code, "date": iso(e.day), "reason": e.reason, "late": e.late}
                for e in (self._st.exclusions[k] for k in sorted(self._st.exclusions))]

    # ---- 直列化 ----
    def to_bytes(self) -> bytes:
        st = self._st
        try:
            check_invariants(st)
        except ValueError as e:
            raise PipelineError("price_store_corrupt", str(e)) from e
        codes = sorted(st.series)
        ss = [st.series[c] for c in codes]
        lens = np.array([len(s) for s in ss], dtype=np.int32)
        days = np.concatenate([s.days for s in ss]) if ss else np.zeros(0, np.int32)
        vals = np.concatenate([s.values for s in ss]) if ss else np.zeros((0, 5))
        code_arr = pa.DictionaryArray.from_arrays(
            pa.array(np.repeat(np.arange(len(ss), dtype=np.int32), lens)), pa.array(codes, type=_S)).cast(_S)
        bars = pa.Table.from_arrays(
            [code_arr, pa.array(days, type=_I), *(pa.array(np.ascontiguousarray(vals[:, i])) for i in range(5))],
            schema=_SCHEMAS["bars"])
        meta = {**st.meta, "format": FORMAT, "kind": self.KIND}
        tables = {
            "meta": _table("meta", sorted(meta.items())),
            "codes": _table("codes", ((s.code, len(s), s.legacy, s.listing, s.trim_before) for s in ss)),
            "bars": bars,
            "filled": _table("filled", ((s.code, d) for s in ss for d in sorted(s.filled))),
            "actions": _table("actions", ((s.code, a.day, a.kind, a.value, a.first_seen, a.revision)
                                          for s in ss for a in s.ledger)),
            "overrides": _table("overrides", st.overrides.dump()),
            "quarantine": _dump("quarantine", Quarantine, (st.quarantine[k] for k in sorted(st.quarantine))),
            "findings": _dump("findings", Finding, (f for c in sorted(st.findings) for f in st.findings[c])),
            "exclusions": _dump("exclusions", Exclusion, (st.exclusions[k] for k in sorted(st.exclusions))),
            "exemptions": _dump("exemptions", Exemption, (st.exemptions[k] for k in sorted(st.exemptions))),
            "mismatches": _dump("mismatches", Mismatch, (st.mismatches[k] for k in sorted(st.mismatches))),
            "legacy": _dump("legacy", LegacyBasis, (st.legacy[k] for k in sorted(st.legacy))),
        }
        blobs = {f"{n}.parquet": _parquet(t) for n, t in tables.items()}
        blobs["manifest.json"] = canonical_json(
            {"format": FORMAT, "kind": self.KIND, "files": {n: sha256(b) for n, b in blobs.items()}})
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
            for name in sorted(blobs):
                zi = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                zi.create_system = 3
                zi.external_attr = 0o644 << 16
                zi.compress_type = zipfile.ZIP_STORED
                zf.writestr(zi, blobs[name])
        return buf.getvalue()

    @classmethod
    def from_bytes(cls: type[T], b: bytes) -> T:
        try:
            return cls(_decode(b, cls.KIND))
        except Exception as e:  # 破損の形は多様なので、すべて同じ理由コードにそろえる
            raise PipelineError("price_store_corrupt", f"{type(e).__name__}: {e}") from e


def quarantine_dict(q: Quarantine) -> dict[str, Any]:
    return {"code": q.code, "date": iso(q.day), "kind": q.kind, "ratio": round(q.ratio, 6),
            "since": iso(q.since), "state": q.state, "closed": iso(q.closed) if q.closed else None,
            "note": q.note}


def mismatch_dict(m: Mismatch) -> dict[str, Any]:
    obs = json.loads(m.observed) if m.observed else {}
    bars = [[iso(d), v] for d, v in obs.get("bars", [])]
    acts = [[iso(d), k, v] for d, k, v in obs.get("actions", [])]
    return {"code": m.code, "id": m.id, "kind": m.kind, "first": iso(m.first), "last": iso(m.last),
            "since": iso(m.since), "state": m.state, "cause": m.cause,
            "affects_from": iso(m.affects_from) if m.affects_from else None,
            "observed_bars": bars[:20], "observed_bar_count": len(bars), "observed_actions": acts[:20]}


def check_invariants(st: State) -> None:
    """保存と読込の両方で確かめる整合条件。"""
    limit = st.geti("settled_through")
    for c, s in st.series.items():
        if len(s) and int(s.days[-1]) > limit:
            raise ValueError(f"{c}: bar after settled_through")
        if any(a.day > limit for a in s.ledger):
            raise ValueError(f"{c}: action after settled_through")
        if s.legacy != (c in st.legacy):
            raise ValueError(f"{c}: legacy series and its basis disagree")
    for c, b in st.legacy.items():
        if c not in st.series or not b.source or b.delisted <= 0:
            raise ValueError(f"{c}: invalid legacy basis")
    opened: set[str] = set()
    for m in st.mismatches.values():
        if m.code not in st.series or m.state not in ("open", "long_hold", "kept"):
            raise ValueError(f"{m.code}: invalid mismatch record")
        if m.blocking:
            if m.code in opened:
                raise ValueError(f"{m.code}: more than one open mismatch")
            opened.add(m.code)


def _decode(b: bytes, kind: str) -> State:
    with zipfile.ZipFile(io.BytesIO(b)) as zf:
        man = json.loads(zf.read("manifest.json"))
        if man.get("format") != FORMAT or man.get("kind") != kind:
            raise ValueError(f"unexpected format/kind: {man.get('format')}/{man.get('kind')}")
        want = {f"{n}.parquet" for n in _SCHEMAS}
        if set(man["files"]) != want or set(zf.namelist()) != want | {"manifest.json"}:
            raise ValueError("unexpected member list")
        t: dict[str, pa.Table] = {}
        for n, sch in _SCHEMAS.items():
            raw = zf.read(f"{n}.parquet")
            if sha256(raw) != man["files"][f"{n}.parquet"]:
                raise ValueError(f"checksum mismatch: {n}")
            tb = pq.read_table(io.BytesIO(raw))
            if tb.schema.names != sch.names:
                raise ValueError(f"schema mismatch: {n}")
            t[n] = tb.cast(sch)
    st = State(meta={k: v for k, v in _rows(t["meta"]) if k not in ("format", "kind")})
    bars = t["bars"]
    days = bars.column("day").to_numpy().astype(np.int32)
    vals = np.column_stack([bars.column(c).to_numpy().astype(np.float64) for c in _BAR_COLS]) \
        if len(days) else np.zeros((0, 5))
    if not np.isfinite(vals).all():
        raise ValueError("non-finite bar values")
    led: dict[str, list[Action]] = {}
    for c, d, k, v, fs, rev in _rows(t["actions"]):
        if k not in KINDS or not np.isfinite(v) or v < 0:
            raise ValueError(f"bad action {c} {d}")
        led.setdefault(c, []).append(Action(d, k, rev, v, fs))
    filled: dict[str, set[int]] = {}
    for c, d in _rows(t["filled"]):
        filled.setdefault(c, set()).add(d)
    off = 0
    for c, n, legacy, listing, trim in _rows(t["codes"]):
        d = days[off:off + n]
        if n < 0 or len(d) != n or (n > 1 and np.any(np.diff(d) <= 0)) or c in st.series:
            raise ValueError(f"bad bar block for {c}")
        st.series[c] = make_series(c, d, vals[off:off + n], ledger=tuple(sorted(led.get(c, ()))),
                                   legacy=legacy, listing=listing, trim_before=trim,
                                   filled=frozenset(filled.get(c, ())))
        off += n
    if off != len(days):
        raise ValueError("bar count mismatch")
    st.overrides = Overrides.restore([e for _, e in _rows(t["overrides"])])
    for r in _rows(t["quarantine"]):
        q = Quarantine(*r)
        st.quarantine[(q.code, q.day)] = q
    fnd: dict[str, list[Finding]] = {}
    for r in _rows(t["findings"]):
        fnd.setdefault(r[0], []).append(Finding(*r))
    st.findings = {c: tuple(v) for c, v in fnd.items()}
    for r in _rows(t["exclusions"]):
        st.exclusions[(r[0], r[1])] = Exclusion(*r)
    for r in _rows(t["exemptions"]):
        st.exemptions[r[0]] = Exemption(*r)
    for r in _rows(t["mismatches"]):
        st.mismatches[(r[0], r[1])] = Mismatch(*r)
    for r in _rows(t["legacy"]):
        st.legacy[r[0]] = LegacyBasis(*r)
    check_invariants(st)
    return st


class IndexStore(PriceStore):
    """ベンチマークと比較用 ETF のストア。キーは提供元の記号。"""

    KIND = "index"

    def _key(self, code: Any) -> str:
        c = str(code).strip()
        return self._st.meta.get(f"bench.{c}", c.upper())

    def load_benchmarks(self, asof: date) -> dict[str, PriceSeries]:
        """{"topix": ..., "nikkei": ...}。欠けたものは含めない（判定は利用側）。"""
        names = sorted(k[6:] for k in self._st.meta if k.startswith("bench."))
        got = self.load_series(names, asof)
        return {n: replace(got[n], code=n) for n in names if n in got}

    def load_benchmark_range(self, last: date) -> RangeView:
        names = sorted(k[6:] for k in self._st.meta if k.startswith("bench."))
        got = self.load_range(names, last)
        got.series = {n: replace(s, code=n) for n, s in got.series.items()}
        return got
