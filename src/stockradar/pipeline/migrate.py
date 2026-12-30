"""旧構成からの一回限りの移行。各段は冪等で、途中から再実行できる。

import → build → complete の順。complete が移行完了の印を付けるまで、旧領域は削除されない。
"""
from __future__ import annotations

import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from stockradar.core import calendar
from stockradar.core.codec import gunz, gz, read_csv, sha256
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.pipeline import daily, inputs
from stockradar.pipeline.context import (BUNDLE, SNAPSHOT, Deps, cfg, jsonable, pack_json, put_current,
                                         save_run_artifact)
from stockradar.selection.bundle import CORE_FILE, FILES
from stockradar.store.api import StoredObject

MONTHLY_FILES = tuple(FILES.values())
_CSV = re.compile(r"^indicators_(event_enriched_)?(\d{4})(\d{2})(\d{2})\.csv$")
_TAG = re.compile(r"^monthly-(\d{4})(\d{2})\d{2}-\d+$")


class LegacySource(Protocol):
    def rows(self, table: str) -> list[dict[str, Any]]: ...

    def keys(self, prefix: str) -> list[tuple[str, str]]:
        """(キー, 更新日時 ISO)。"""

    def read(self, key: str) -> bytes: ...

    def mark_complete(self, detail: dict[str, Any]) -> None: ...

    def is_complete(self) -> bool: ...


@dataclass
class FakeLegacy:
    tables: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    blobs: dict[str, bytes] = field(default_factory=dict)
    stamps: dict[str, str] = field(default_factory=dict)
    marker: dict[str, Any] | None = None

    def rows(self, table: str) -> list[dict[str, Any]]:
        return list(self.tables.get(table, []))

    def keys(self, prefix: str) -> list[tuple[str, str]]:
        return sorted((k, self.stamps.get(k, "")) for k in self.blobs if k.startswith(prefix))

    def read(self, key: str) -> bytes:
        return self.blobs[key]

    def mark_complete(self, detail: dict[str, Any]) -> None:
        self.marker = detail

    def is_complete(self) -> bool:
        return self.marker is not None


def _verified(src: LegacySource, key: str, want: str | None) -> bytes:
    data = src.read(key)
    if want and sha256(data) != want:
        raise PipelineError("storage_error", f"legacy object hash mismatch: {key}")
    return data


def _releases(root: Path | None) -> dict[str, dict[str, Path]]:
    """<root>/<tag>/<asset> の配置を読む。"""
    if root is None:
        return {}
    if not root.is_dir():
        raise PipelineError("invalid_request", f"release directory not found: {root.name}")
    return {d.name: {f.name: f for f in sorted(d.iterdir()) if f.is_file()}
            for d in sorted(root.iterdir()) if d.is_dir()}


def _zip(files: dict[str, Path]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, p in sorted(files.items()):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, p.read_bytes())
    return buf.getvalue()


def pick_monthly(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """月ごとに最後に確定した行。"""
    out: dict[str, dict[str, Any]] = {}
    for r in sorted((r for r in rows if r.get("status") == "committed"),
                    key=lambda r: (str(r.get("committed_at_utc")), str(r["monthly_tag"]))):
        out[str(r["snapshot_date"])[:7]] = r
    return out


def pick_published(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for r in sorted((r for r in rows if r.get("status") == "committed" and r.get("logical_kind") == "indicators_csv"),
                    key=lambda r: str(r.get("committed_at_utc"))):
        out[str(r["run_date"])] = r
    return out


def release_csvs(releases: dict[str, dict[str, Path]]) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for tag, files in releases.items():
        if not tag.startswith("daily-"):
            continue
        for name, p in files.items():
            m = _CSV.match(name)
            if m:
                d = f"{m[2]}-{m[3]}-{m[4]}"
                if m[1] or d not in out:
                    out[d] = p
    return out


def _check_csv(day: str, data: bytes) -> int:
    df = read_csv(data)
    if not {"date", "code", "name"} <= set(df.columns) or df.empty:
        raise PipelineError("input_invalid", f"legacy csv {day} lacks required columns")
    if set(df["date"]) != {day}:
        raise PipelineError("input_invalid", f"legacy csv {day} has other dates")
    return len(df)


def import_legacy(deps: Deps, src: LegacySource, releases_dir: Path | None, *, dry_run: bool = True) -> Outcome:
    store = deps.store
    start = str(cfg()["migration"]["import_from"])
    releases = _releases(releases_dir)
    counts = {"monthly": 0, "inputs": 0, "archived": 0, "skipped": 0}

    def put(kind: str, slot: str, data: bytes, meta: dict[str, Any], suffix: str, counter: str) -> None:
        counts[counter] += 1
        if not dry_run:
            obj = store.put(kind, slot, data, meta=meta, suffix=suffix)
            store.read(obj)  # 読み戻して照合する

    # 月次
    monthly = pick_monthly(src.rows("monthly_snapshots"))
    for slot, r in sorted(monthly.items()):
        if store.get("monthly", slot):
            counts["skipped"] += 1
            continue
        files = {}
        manifest: dict[str, Any] = {}
        for part, ref in r["object_keys"].items():
            if not isinstance(ref, dict):
                continue
            data = _verified(src, ref["object_key"], ref.get("sha256"))
            if part == "manifest":
                manifest = json.loads(data)
            else:
                files[ref["object_key"].rsplit("/", 1)[-1]] = data
        meta = {"legacy_tag": r["monthly_tag"], "legacy_id": r["id"]}
        put("monthly", slot, deps.selection.pack_monthly(files, {**manifest, **meta}), meta, "", "monthly")
    for tag, assets in sorted(releases.items(), reverse=True):  # 同じ月なら新しい方
        m = _TAG.match(tag)
        if not m or not all(f in assets for f in MONTHLY_FILES):
            continue
        slot = f"{m[1]}-{m[2]}"
        if slot in monthly or store.get("monthly", slot):
            continue
        monthly[slot] = {}
        meta = {"legacy_tag": tag}
        put("monthly", slot, deps.selection.pack_monthly({f: assets[f].read_bytes() for f in MONTHLY_FILES}, meta),
            meta, "", "monthly")

    # 日次 CSV
    published = pick_published(src.rows("publish_status"))
    from_rel = release_csvs(releases)
    days = sorted(d for d in set(published) | set(from_rel) if d >= start)
    for d in days:
        if store.get("legacy_input", d):
            counts["skipped"] += 1
            continue
        if d in published:
            r = published[d]
            data, origin = _verified(src, r["object_key"], r.get("sha256")), r["object_key"]
        else:
            data, origin = from_rel[d].read_bytes(), f"release:{from_rel[d].parent.name}/{from_rel[d].name}"
        n = _check_csv(d, data)
        put("legacy_input", d, gz(gunz(data)), {"source": origin, "source_sha256": sha256(data), "rows": n},
            ".csv.gz", "inputs")

    # release 資産は丸ごと退避する
    for tag, assets in releases.items():
        slot = f"releases/{tag}"
        if not assets or store.get("archive", slot):
            counts["skipped"] += 1
            continue
        if dry_run:
            counts["archived"] += 1
            continue
        put("archive", slot, _zip(assets),
            {"files": {n: sha256(p.read_bytes()) for n, p in assets.items()}}, ".zip", "archived")

    if not dry_run:
        seeded = deps.selection.seed_delisted(store)
        if seeded.failed:
            return seeded
    return Outcome.of(["replay_only"] if dry_run else [], counts=counts,
                      first=days[0] if days else None, last=days[-1] if days else None)


def pick_caches(keys: list[tuple[str, str]], fixed: str, current: str | None) -> list[str]:
    """固定キー、各月の最終世代、現行世代。"""
    by_month: dict[str, str] = {}
    for k, ts in sorted(keys, key=lambda x: x[1]):
        if k.endswith(".zip") and k != fixed:
            by_month[ts[:7]] = k
    out = [fixed] if any(k == fixed for k, _ in keys) else []
    out += list(by_month.values())
    if current and current not in out:
        out.append(current)
    return out


def _import_from() -> date:
    return date.fromisoformat(str(cfg()["migration"]["import_from"]))


def build_stores(deps: Deps, src: LegacySource, *, dry_run: bool = True) -> Outcome:
    """まだないストアを作る。"""
    have = {k: deps.store.get(k, "current") for k in ("index_store", "price_store")}
    return _build(deps, src, [k for k, o in have.items() if o is None], {}, dry_run)


def rebuild_stores(deps: Deps, src: LegacySource, expected: str, *, dry_run: bool = True) -> Outcome:
    """移行完了前で日次入力がまだない間に限り、ストアを作り直す。expected は現行の価格ストアの sha256。"""
    if not expected:
        raise PipelineError("invalid_request", "expected digest is required")
    if src.is_complete():
        raise PipelineError("invalid_request", "migration is already complete")
    if deps.store.list("daily_input"):
        raise PipelineError("invalid_request", "daily inputs already exist")
    cur = deps.store.get("price_store", "current")
    if cur is None:
        raise PipelineError("invalid_request", "no price store to rebuild; run migrate-build")
    if cur.sha256 != expected:
        if cur.meta.get("replaces") == expected:
            return Outcome.of(["already_complete"], price_store=cur.sha256)
        raise PipelineError("storage_conflict", "expected digest does not match the current price store",
                            {"current": cur.sha256})
    base = {"price_store": cur}
    idx = deps.store.get("index_store", "current")
    if idx is not None:
        base["index_store"] = idx
    return _build(deps, src, ["index_store", "price_store"], base, dry_run)


def _build(deps: Deps, src: LegacySource, todo: list[str], base: dict[str, StoredObject], dry_run: bool) -> Outcome:
    store = deps.store
    m = cfg()["migration"]
    codes: set[str] = set()
    for o in store.list("legacy_input"):
        codes |= set(read_csv(store.read(o))["code"])
    months = store.list("monthly")
    if not months:
        raise PipelineError("preflight_failed", "import legacy data first")
    codes |= set(read_csv(deps.selection.monthly_files(store, months[-1])[CORE_FILE])["code"])
    current = next((r["object_key"] for r in src.rows("cache_pointers") if r["cache_key"] == m["legacy_cache_key"]),
                   None)
    caches = pick_caches(src.keys(m["legacy_cache_prefix"]), m["legacy_fixed_cache"], current)
    now = deps.now()
    day = deps.prices.settled_session(now)
    gone = deps.selection.fetch_delistings(store, _import_from(), calendar.today_jst(now),
                                           fetcher=deps.delisted_fetcher)
    info = {"codes": len(codes), "through": day.isoformat(), "delistings": gone.source}
    if dry_run:
        return Outcome.of(["replay_only"], **info, legacy_caches=caches)

    out = Outcome.of(**info)
    built: list[tuple[str, bytes, dict[str, Any]]] = []
    origin: dict[str, Any] = {"origin": "build"}
    if "price_store" in base:
        origin = {"origin": "rebuild", "replaces": base["price_store"].sha256}
    if "index_store" in todo:
        res = deps.prices.update_index(None, day, deps.provider, now=now)
        if res.outcome.failed:
            save_run_artifact(deps, "index-build", pack_json(res.report), ".json.gz")
            return res.outcome
        built.append(("index_store", res.store.to_bytes(), {"last_date": res.store.last_date(), **origin}))
        out = out.merge(res.outcome)
    if "price_store" in todo:
        legacy = [deps.prices.read_legacy_zip(src.read(k)) for k in caches]
        res = deps.prices.build_initial(sorted(codes), deps.provider, now=now, legacy=legacy,
                                        delisted=gone.codes, delisted_source=gone.source)
        save_run_artifact(deps, "price-build", pack_json(res.report), ".json.gz")
        if res.outcome.failed:
            return res.outcome.merge(Outcome.of(
                unreviewed_sample=jsonable(res.report.get("unreviewed", [])[:50]),
                incomplete_sample=jsonable(res.report.get("incomplete", [])[:50]),
                excluded=jsonable(res.excluded), report=f"{deps.run_key}/price-build"))
        built.append(("price_store", res.store.to_bytes(),
                      {"last_date": res.store.last_date(), **origin, "legacy_caches": caches,
                       "delistings": gone.source}))
        out = out.merge(res.outcome)
    # すべて作れてから保存する。価格ストアを最後に置き、途中で止まっても同じ指定で再実行できるようにする
    deps.selection.save_delistings(store, gone)
    for kind, data, meta in built:
        obj = put_current(store, kind, data, meta, base.get(kind))
        out = out.merge(Outcome.of(**{kind: obj.sha256}))
    return out


def _legacy_problems(deps: Deps) -> list[str]:
    """旧データ扱いの銘柄に廃止の根拠があり、現在の対象銘柄に含まれないこと。"""
    obj = deps.store.get("price_store", "current")
    if obj is None:
        return []
    try:
        basis = inputs.load_prices(deps, obj).legacy_codes()
    except PipelineError as e:
        return [f"price_store:{e.code}"]
    if not basis:
        return []
    gone = deps.selection.stored_delistings(deps.store, _import_from())
    if gone is None:
        return ["delisted_list:coverage"]
    day = deps.prices.settled_session(deps.now())
    problems = [f"legacy_basis:{c}" for c, b in basis.items()
                if not b.get("source") or c not in gone.codes or gone.codes[c].isoformat() != b.get("delisted")
                or gone.codes[c] > deps.today]
    # 切替前はパッチがないので、最初のパッチが作る一覧で判定する
    uni = deps.selection.preview_patch(deps.store, day)
    if uni.outcome.failed:
        return [*problems, f"universe:{uni.outcome.reasons[0]}"]
    return problems + [f"legacy_in_universe:{c}" for c in sorted(set(basis) & set(uni.frame["code"]))]


def missing_for_completion(deps: Deps, src: LegacySource) -> list[str]:
    store = deps.store
    start = str(cfg()["migration"]["import_from"])
    problems = [k for k in ("price_store", "index_store", "delisted_list") if store.get(k, "current") is None]
    have_m = {o.slot for o in store.list("monthly")}
    problems += [f"monthly:{s}" for s in pick_monthly(src.rows("monthly_snapshots")) if s not in have_m]
    have = {o.slot for k in ("legacy_input", "daily_input") for o in store.list(k)}
    need = {d for d in pick_published(src.rows("publish_status")) if d >= start}
    ms = store.active_set()
    need |= {g.trade_date.isoformat() for p in (SNAPSHOT, BUNDLE) for g in store.generations(ms.id, p)}
    problems += [f"input:{d}" for d in sorted(need - have)]
    if not have:
        problems.append("no inputs")
    return problems + _legacy_problems(deps)


def complete(deps: Deps, src: LegacySource, *, dry_run: bool = True) -> Outcome:
    if src.is_complete():
        return Outcome.of(["already_complete"])
    problems = missing_for_completion(deps, src)
    if problems:
        return Outcome.of(["preflight_failed"], problems=problems[:50], count=len(problems))
    daily.active(deps)
    if dry_run:
        return Outcome.of(["replay_only"])
    src.mark_complete({"completed_on": deps.today.isoformat(), "inputs": len(deps.store.list("legacy_input"))})
    return Outcome.of()
