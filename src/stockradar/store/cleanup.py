"""承認済み一覧による一回限りの削除。

  python -m stockradar.store.cleanup plan <scope> --out plan.json
  python -m stockradar.store.cleanup backup plan.json --dest A --dest B --out approved.json
  python -m stockradar.store.cleanup apply approved.json                      # dry-run（検査のみ）
  python -m stockradar.store.cleanup apply approved.json --approve <sha256> [--dest A --dest B] [--limit N]
  python -m stockradar.store.cleanup restore --dest A --out DIR [--match TEXT]

一覧はファイルのバイト列の sha256 で承認する。途中で止めても同じ一覧で再開できる。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import shutil
import sys
import tarfile
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from stockradar.core.codec import canonical_json, gunz, gz, sha256
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.store import lifecycle
from stockradar.store.audit import as_utc, failure
from stockradar.store.backend import MIGRATED, LedgerBackend
from stockradar.store.blobs import BlobInfo
from stockradar.store.gc import Item, execute
from stockradar.store.ledger import LedgerStore, open_store, parse_ts
from stockradar.store.legacy import LEGACY_TABLES

SCOPES = ("old_caches", "unindexed_series", "legacy_rows", "legacy_objects", "retirement", "mark_migrated")
NEEDS_BACKUP = ("unindexed_series", "retirement")
NEEDS_MIGRATION = ("old_caches", "legacy_rows", "legacy_objects", "retirement")
SHARD = 5000
BATCH = 1000
_SHA = re.compile(r"sha256=([0-9a-f]{64})")
_GEN = re.compile(r"generation=([0-9a-f-]{36})")
_REF = re.compile(r"derived-series/[^\"'\s]+")


def _refuse(msg: str, code: str = "preflight_failed") -> PipelineError:
    return PipelineError(code, msg)


def _chunks(xs: Sequence[Any], n: int) -> Iterator[Sequence[Any]]:
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def _iso(t: datetime | None) -> str:
    return t.astimezone(timezone.utc).isoformat() if t else ""


def _entry(b: BlobInfo) -> list[Any]:
    return [b.key, b.size, b.etag, _iso(b.modified)]


def _embedded(key: str) -> str | None:
    m = _SHA.search(key)
    return m.group(1) if m else None


def _gen(key: str) -> str:
    m = _GEN.search(key)
    return m.group(1) if m else key.split("/")[0]


def _env(store: LedgerStore) -> str:
    return str(getattr(store.blobs, "prefix", "memory"))


def _pmap(fn: Callable[[Any], Any], xs: Iterable[Any], workers: int) -> list[Any]:
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        return list(ex.map(fn, xs))


def manifest_bytes(m: Mapping[str, Any]) -> bytes:
    return canonical_json(m)


def manifest_hash(m: Mapping[str, Any]) -> str:
    return sha256(manifest_bytes(m))


def load_manifest(path: Path) -> tuple[dict[str, Any], str]:
    raw = path.read_bytes()
    m = json.loads(raw)
    if not isinstance(m, dict) or m.get("version") != 1 or m.get("scope") not in SCOPES:
        raise _refuse("not a cleanup manifest", "invalid_request")
    if manifest_bytes(m) != raw:
        raise _refuse("manifest was modified after it was written")
    return m, sha256(raw)


# ---------------------------------------------------------------- 索引の照会

def _indexed(store: LedgerStore, keys: Sequence[str]) -> set[str]:
    out: set[str] = set()
    for part in _chunks(list(keys), 2000):
        out |= set(store.call("store_indexed_keys", p_keys=list(part)))
    return out


def _prefix_index(store: LedgerStore, prefix: str) -> list[list[str]]:
    return store.pages("store_prefix_keys", lambda r: r[0], limit=10000, p_prefix=prefix)


def _legacy(store: LedgerStore) -> list[Item]:
    return [Item.of({**r, "section": "legacy"})
            for r in store.pages("store_gc_inventory", lambda r: r["id"], limit=2000, p_section="legacy")]


def _row(it: Item) -> dict[str, Any]:
    return {"id": it.id, "keys": list(it.keys), "size": it.size, "status": it.status}


def _scan(store: LedgerStore, prefixes: Iterable[str]) -> dict[str, BlobInfo]:
    return {b.key: b for p in prefixes for b in store.blobs.list(p)}


def _legacy_prefix(prefix: str, cfg: Mapping[str, Any]) -> bool:
    return any(prefix.startswith(e["prefix"]) for e in cfg["legacy"].values())


def _manifest_refs(store: LedgerStore, index: list[list[str]], targets: Sequence[str], workers: int) -> set[str]:
    """committed の系列 manifest が参照する対象キー。manifest は同じディレクトリの本体を sha256 で指す。"""
    by_dir: dict[str, list[str]] = defaultdict(list)
    for k in targets:
        by_dir[k.rsplit("/", 1)[0]].append(k)
    keys = [k for _, k, st, kind in index
            if st == "committed" and kind == "series_manifest" and k.rsplit("/", 1)[0] in by_dir]

    def refs(k: str) -> set[str]:
        text = gunz(store.blobs.get(k)).decode("utf-8", "replace")
        doc = json.loads(text)
        want = str(doc.get("object_sha256") or "").lower() if isinstance(doc, dict) else ""
        found = set(_REF.findall(text))
        return found | {t for t in by_dir[k.rsplit("/", 1)[0]] if want and _embedded(t) == want}

    out: set[str] = set()
    for s in _pmap(refs, keys, workers):
        out |= s
    return out


# ---------------------------------------------------------------- 計画

def _kept_caches(found: Mapping[str, BlobInfo], pointers: set[str], cfg: Mapping[str, Any]) -> set[str]:
    """固定キー、現行ポインタ先、各月の最終世代を残す。"""
    keep = set(cfg["cleanup"]["old_cache_keep"]) | pointers
    last: dict[tuple[str, str], str] = {}
    for b in sorted(found.values(), key=lambda b: (_iso(b.modified), b.key)):
        if b.key not in cfg["cleanup"]["old_cache_keep"]:
            last[(b.key.split("/")[1], _iso(b.modified)[:7])] = b.key
    return keep | set(last.values())


def build_plan(store: LedgerStore, scope: str, now: datetime, *, tables: Sequence[str] = (),
               prefixes: Sequence[str] = (), include_kept: bool = False, keep: Sequence[str] = (),
               cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    c = cfg or lifecycle.load()
    cc = c["cleanup"]
    t = as_utc(now)
    if scope not in SCOPES:
        raise _refuse(f"unknown scope {scope}", "invalid_request")
    m: dict[str, Any] = {"version": 1, "scope": scope, "environment": _env(store), "created_at": _iso(t),
                         "prefixes": [], "rows": [], "objects": [], "kept": [], "options": {}}

    if scope == "mark_migrated":
        m["options"] = {"inputs": len(store.list("legacy_input")), "monthly": len(store.list("monthly"))}

    elif scope == "old_caches":
        pre = list(cc["old_cache_prefixes"])
        rows = [r for r in _legacy(store) if r.kind in ("cache_index", "cache_pointers") and r.keys
                and all(k.startswith(tuple(pre)) for k in r.keys)]
        found = _scan(store, pre)
        pointers = {k for r in rows if r.kind == "cache_pointers" for k in r.keys}
        kept = set(keep) | (set() if include_kept else _kept_caches(found, pointers, c))
        chosen = [r for r in rows if not kept & set(r.keys)]
        owned = {k for r in rows for k in r.keys}
        m.update(prefixes=pre, rows=[_row(r) for r in chosen], kept=sorted(kept & set(found)),
                 objects=[_entry(b) for k, b in sorted(found.items()) if k not in owned and k not in kept])
        m["options"] = {"include_kept": include_kept}

    elif scope == "legacy_rows":
        bad = set(tables) - set(LEGACY_TABLES)
        if not tables or bad:
            raise _refuse(f"--table must be one of {', '.join(LEGACY_TABLES)}", "invalid_request")
        rows = [r for r in _legacy(store) if r.kind in tables
                and (not prefixes or all(k.startswith(tuple(prefixes)) for k in r.keys))]
        m.update(prefixes=list(prefixes), rows=[_row(r) for r in rows if not set(keep) & set(r.keys)],
                 kept=sorted(keep))
        m["options"] = {"tables": sorted(tables)}

    elif scope == "legacy_objects":
        if not prefixes or not all(_legacy_prefix(p, c) for p in prefixes):
            raise _refuse("--prefix must lie inside a legacy prefix of the lifecycle registry", "invalid_request")
        found = _scan(store, prefixes)
        owned = _indexed(store, list(found))
        m.update(prefixes=list(prefixes), kept=sorted(keep),
                 objects=[_entry(b) for k, b in sorted(found.items()) if k not in owned and k not in keep])

    elif scope == "unindexed_series":
        u = cc["unindexed_series"]
        cut = parse_ts(u["modified_before"])
        assert cut is not None
        objs = []
        for p in u["prefixes"]:
            owned = {r[1] for r in _prefix_index(store, p)}
            for b in store.blobs.list(p):
                if b.key not in owned and b.modified is not None and b.modified < cut and _embedded(b.key):
                    objs.append(_entry(b))
        m.update(prefixes=list(u["prefixes"]), objects=sorted(objs))

    elif scope == "retirement":
        r = cc["retirement"]
        cands = store.pages("store_retire_candidates", lambda x: x["id"], limit=10000)
        pre = list(r["unindexed_prefixes"])
        found = _scan(store, pre)
        owned = _indexed(store, list(found))
        m.update(prefixes=pre, objects=[_entry(b) for k, b in sorted(found.items()) if k not in owned],
                 rows=[{"id": x["id"], "keys": [x["key"]], "size": x["size"], "status": x["status"],
                        "sha256": x["sha256"]} for x in cands])
        m["options"] = {"tables": store.call("store_retire_tables"), "test_sets": list(r["test_sets"])}

    m["count"] = len(m["rows"]) + len(m["objects"])
    m["bytes"] = sum(r["size"] for r in m["rows"]) + sum(o[1] for o in m["objects"])
    return m


# ---------------------------------------------------------------- 退避

def _targets(m: Mapping[str, Any]) -> dict[str, tuple[int | None, str | None]]:
    out: dict[str, tuple[int | None, str | None]] = {o[0]: (o[1], _embedded(o[0])) for o in m["objects"]}
    for r in m["rows"]:
        for k in r["keys"]:
            if m["scope"] == "retirement":
                out[k] = (r["size"] or None, r.get("sha256") or _embedded(k))
            else:  # 旧索引のサイズは実態と合わないことがある
                out[k] = (None, _embedded(k))
    return out


def _file_sha(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _check_dests(dests: Sequence[Path], need: int) -> list[Path]:
    res = [d.resolve() for d in dests]
    if len(set(res)) < need or len(set(res)) != len(res):
        raise _refuse(f"{need} distinct backup destinations are required", "invalid_request")
    if any(a != b and a.is_relative_to(b) for a in res for b in res):
        raise _refuse("backup destinations must not be nested", "invalid_request")
    return res


def _add(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


def _members(p: Path) -> Iterator[tuple[str, bytes]]:
    with tarfile.open(p, "r") as tar:
        for info in tar:
            f = tar.extractfile(info)
            if f is None:
                raise _refuse(f"unexpected member in {p.name}")
            yield info.name, f.read()


def _safe_path(root: Path, key: str) -> Path:
    rel = PurePosixPath(key)
    if rel.is_absolute() or ".." in rel.parts or "\\" in key or ":" in key:
        raise _refuse(f"unsafe key in backup: {key[:120]}")
    base = root.resolve()
    if sys.platform == "win32" and not str(base).startswith("\\\\"):
        base = Path("\\\\?\\" + str(base))  # 260 文字を超えるパスを許す
    return base.joinpath(*rel.parts)


def create_backup(store: LedgerStore, m: Mapping[str, Any], dests: Sequence[Path], now: datetime,
                  *, cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """全対象を取得・照合して tar にまとめ、全退避先を読み戻して検査する。退避情報入りの一覧を返す。"""
    cc = (cfg or lifecycle.load())["cleanup"]
    ds = _check_dests(dests, int(cc["backup_copies"]))
    plan_id = manifest_hash({k: v for k, v in m.items() if k != "backup"})
    for d in ds:
        d.mkdir(parents=True, exist_ok=True)
    targets = _targets(m)
    optional = {k for r in m["rows"] if r["status"] in ("orphan", "purging", "legacy") for k in r["keys"]}

    def fetch(k: str) -> tuple[str, bytes | None]:
        if k in optional and store.blobs.head(k) is None:
            return k, None
        data = store.blobs.get(k)
        size, want = targets[k]
        if want and sha256(data) != want:
            raise _refuse(f"hash mismatch while backing up {k}", "storage_error")
        if size is not None and len(data) != size:
            raise _refuse(f"size mismatch while backing up {k}", "storage_error")
        return k, data

    groups: dict[str, list[str]] = defaultdict(list)
    for k in sorted(targets):
        groups[_gen(k)].append(k)
    index: dict[str, Any] = {"plan": plan_id, "shards": {}, "absent": [], "tables": {}}
    n = 0
    for g in sorted(groups):
        for part in _chunks(groups[g], SHARD):
            name = f"{n:05d}-{g[:40]}.tar"
            n += 1
            path = ds[0] / name
            hashes = {}
            with tarfile.open(path, "w") as tar:
                for k, data in _pmap(fetch, part, int(cc["workers"])):
                    if data is None:
                        index["absent"].append(k)
                        continue
                    _add(tar, k, data)
                    hashes[k] = sha256(data)
            index["shards"][name] = {"sha256": _file_sha(path), "objects": hashes}

    if m["scope"] == "retirement":
        dumps = {t: store.select(t) for t in m["options"]["tables"]}
        for t, rows in dumps.items():
            if len(rows) != m["options"]["tables"][t]:
                raise _refuse(f"{t} changed since planning; plan again")
        sets = list(m["options"]["test_sets"])
        dumps["metric_set_versions"] = store.select("metric_set_versions", id=sets)
        dumps["metric_set_members"] = store.select("metric_set_members", metric_set_version_id=sets)
        gens = store.select("derived_generation_runs", metric_set_version_id=sets)
        gens += [g for g in store.select("derived_generation_runs", artifact_profile="series_only")
                 if g["metric_set_version_id"] not in sets]
        dumps["derived_generation_runs"] = gens
        dumps["derived_object_index"] = [r for part in _chunks([r["id"] for r in m["rows"]], 1000)
                                         for r in store.select("derived_object_index", id=list(part))]
        for t, rows in dumps.items():
            name = f"table-{t}.json.gz"
            (ds[0] / name).write_bytes(gz(canonical_json(rows)))
            index["tables"][name] = {"sha256": _file_sha(ds[0] / name), "rows": len(rows)}

    raw = canonical_json(index)
    (ds[0] / "index.json").write_bytes(raw)
    for d in ds[1:]:
        for name in [*index["shards"], *index["tables"], "index.json"]:
            shutil.copyfile(ds[0] / name, d / name)
    out = {**m, "backup": {"sha256": sha256(raw), "plan": plan_id, "created_at": _iso(as_utc(now)),
                           "copies": len(ds), "keep_days": int(cc["backup_retention_days"])}}
    verify_backup(out, ds, cfg=cfg)
    # 1 世代分を試験復元する。
    if index["shards"]:
        with tempfile.TemporaryDirectory() as tmp:
            first = next(iter(index["shards"]))
            restore(ds[-1], Path(tmp), shard=first)
    return out


def _read_index(d: Path, want: str | None = None) -> dict[str, Any]:
    p = d / "index.json"
    if not p.is_file():
        raise _refuse(f"backup index missing in {d.name}")
    raw = p.read_bytes()
    if want and sha256(raw) != want:
        raise _refuse(f"backup index mismatch in {d.name}")
    return json.loads(raw)


def verify_backup(m: Mapping[str, Any], dests: Sequence[Path], *, cfg: Mapping[str, Any] | None = None) -> None:
    cc = (cfg or lifecycle.load())["cleanup"]
    b = m.get("backup")
    if not b:
        raise _refuse("manifest has no backup")
    if b["plan"] != manifest_hash({k: v for k, v in m.items() if k != "backup"}):
        raise _refuse("backup belongs to another plan")
    targets = set(_targets(m))
    for d in _check_dests(dests, int(cc["backup_copies"])):
        index = _read_index(d, b["sha256"])
        seen = set(index["absent"])
        for name, meta in {**index["shards"], **index["tables"]}.items():
            p = d / name
            if not p.is_file() or _file_sha(p) != meta["sha256"]:
                raise _refuse(f"backup file corrupt or missing: {d.name}/{name}")
        for name, meta in index["shards"].items():
            got = {k: sha256(v) for k, v in _members(d / name)}
            if got != meta["objects"]:
                raise _refuse(f"backup content mismatch: {d.name}/{name}")
            seen |= set(got)
        if seen != targets:
            raise _refuse("backup does not cover the manifest")


def restore(src: Path, out: Path, *, match: str = "", shard: str | None = None) -> int:
    """退避からローカルディレクトリへ復元し、ハッシュを照合する。"""
    index = _read_index(src)
    n = 0
    for name, meta in index["shards"].items():
        if shard and name != shard:
            continue
        for k, data in _members(src / name):
            if match not in k:
                continue
            if sha256(data) != meta["objects"].get(k):
                raise _refuse(f"corrupt backup member: {k}", "storage_error")
            p = _safe_path(out, k)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
            if sha256(p.read_bytes()) != meta["objects"][k]:
                raise _refuse(f"restore verification failed: {k}", "storage_error")
            n += 1
    return n


# ---------------------------------------------------------------- 実行

def _validate(store: LedgerStore, m: Mapping[str, Any], c: Mapping[str, Any]) -> None:
    """一覧の中身を設定と突き合わせ直す。"""
    scope, cc = m["scope"], c["cleanup"]
    if m["environment"] != _env(store):
        raise _refuse("manifest was built for another environment")
    if scope in NEEDS_MIGRATION and MIGRATED not in store.markers():
        raise _refuse("legacy migration is not complete")
    allowed = {"old_caches": cc["old_cache_prefixes"], "unindexed_series": cc["unindexed_series"]["prefixes"],
               "retirement": cc["retirement"]["unindexed_prefixes"]}.get(scope)
    if scope in ("legacy_rows", "mark_migrated") and m["objects"]:
        raise _refuse("unexpected objects in manifest")
    if scope in ("legacy_objects", "unindexed_series", "mark_migrated") and m["rows"]:
        raise _refuse("unexpected rows in manifest")
    cut = parse_ts(cc["unindexed_series"]["modified_before"])
    for k, _, _, mod in m["objects"]:
        ok = k.startswith(tuple(allowed)) if allowed is not None else _legacy_prefix(k, c)
        if not ok or not k.startswith(tuple(m["prefixes"])):
            raise _refuse(f"key outside the allowed prefixes: {k[:120]}")
        if scope == "unindexed_series":
            t = parse_ts(mod)
            if t is None or cut is None or t >= cut or not _embedded(k):
                raise _refuse(f"object is not eligible: {k[:120]}")
    for r in m["rows"]:
        if scope == "retirement":
            continue
        table = r["id"].split(":")[0]
        if table not in LEGACY_TABLES:
            raise _refuse(f"unknown legacy row {r['id']}")
        if scope == "old_caches" and (table not in ("cache_index", "cache_pointers")
                                      or not all(k.startswith(tuple(cc["old_cache_prefixes"])) for k in r["keys"])):
            raise _refuse(f"row is not an old cache: {r['id']}")


def _remaining(store: LedgerStore, m: Mapping[str, Any]) -> tuple[list[list[Any]], dict[str, BlobInfo]]:
    """まだ残っている実体。計画後に変わっていれば中止する。"""
    if not m["objects"]:
        return [], {}
    found = _scan(store, m["prefixes"])
    left = []
    for o in m["objects"]:
        b = found.get(o[0])
        if b is None:
            continue
        if b.size != o[1] or (o[2] and b.etag != o[2]):
            raise _refuse(f"object changed since planning: {o[0][:120]}")
        left.append(o)
    return left, found


def _check_unindexed(store: LedgerStore, m: Mapping[str, Any], keys: list[str], c: Mapping[str, Any]) -> list[str]:
    """対象が索引にも committed manifest にも無いことを確かめ、事後確認用の生存キーを返す。"""
    if m["scope"] == "unindexed_series":
        index = [r for p in m["prefixes"] for r in _prefix_index(store, p)]
        owned = {r[1] for r in index} | _manifest_refs(store, index, keys, int(c["cleanup"]["workers"]))
        clash = owned & set(keys)
        live = [r[1] for r in index if r[2] == "committed"]
    else:
        clash = _indexed(store, keys)
        live = []
    if clash:
        raise _refuse(f"{len(clash)} target keys are referenced by the index, e.g. {sorted(clash)[0][:120]}")
    return live


def _delete_objects(store: LedgerStore, keys: list[str], trial: int) -> tuple[int, dict[str, str]]:
    done = 0
    failed: dict[str, str] = {}
    batches = [keys[:trial], *_chunks(keys[trial:], BATCH)]
    for i, part in enumerate(batches):
        if not part:
            continue
        r = store.blobs.delete(part)
        done += len(r.deleted)
        failed.update(r.failed)
        if i == 0 and not failed:
            still = [k for k in part[:: max(1, len(part) // 20)] if store.blobs.head(k) is not None]
            if still:
                failed[still[0]] = "object still present after trial deletion"
        if failed:
            break
    return done, failed


def apply(store: LedgerStore, m: Mapping[str, Any], digest: str, now: datetime, *, approve: str | None = None,
          dests: Sequence[Path] = (), limit: int | None = None, cfg: Mapping[str, Any] | None = None) -> Outcome:
    """approve が無ければ検査だけ行う。"""
    try:
        return _apply(store, m, digest, as_utc(now), approve, dests, limit, cfg or lifecycle.load())
    except Exception as exc:
        return failure(exc)


def _apply(store: LedgerStore, m: Mapping[str, Any], digest: str, now: datetime, approve: str | None,
           dests: Sequence[Path], limit: int | None, c: Mapping[str, Any]) -> Outcome:
    cc, scope = c["cleanup"], m["scope"]
    if digest != manifest_hash(m):
        raise _refuse("manifest hash mismatch")
    if approve is not None and approve != digest:
        raise _refuse("approved hash does not match the manifest", "invalid_request")
    if limit is not None and limit <= 0:
        raise _refuse("--limit must be positive", "invalid_request")
    _validate(store, m, c)
    dry = approve is None
    info: dict[str, Any] = {"scope": scope, "manifest_sha256": digest, "dry_run": dry, "count": m["count"],
                            "bytes": m["bytes"]}

    if scope in NEEDS_BACKUP or m.get("backup"):
        verify_backup(m, dests, cfg=c)
        wait = int(cc[scope]["wait_days"]) if scope in NEEDS_BACKUP else 0
        made = parse_ts(m["backup"]["created_at"])
        assert made is not None
        ready = made + timedelta(days=wait)
        info["deletable_after"] = _iso(ready)
        if now < ready and not dry:
            raise _refuse(f"waiting period ends at {_iso(ready)}")

    left, _ = _remaining(store, m)
    keys = [o[0] for o in left]
    live = _check_unindexed(store, m, keys, c)

    rows: list[dict[str, Any]] = []
    current: dict[str, Item] = {}
    if scope == "retirement":
        have = {x["id"]: x for x in store.pages("store_retire_candidates", lambda x: x["id"], limit=10000)}
        rows = [r for r in m["rows"] if r["id"] in have]
        if any(have[r["id"]]["key"] != r["keys"][0] for r in rows):
            raise _refuse("retirement rows changed since planning")
    elif m["rows"]:
        current = {it.id: it for it in _legacy(store)}
        rows = [r for r in m["rows"] if r["id"] in current]
        if any(list(current[r["id"]].keys) != r["keys"] for r in rows):
            raise _refuse("legacy rows changed since planning")
    info["remaining"] = len(rows) + len(keys)
    if dry:
        return Outcome.of(**info)

    params: dict[str, Any] = {"count": m["count"], "bytes": m["bytes"], **m["options"]}
    if m.get("backup"):
        params["backup_sha256"] = m["backup"]["sha256"]
    run = store.call("store_cleanup_approve", p_sha256=digest, p_scope=scope, p_params=params)

    if scope == "mark_migrated":
        store.set_marker(MIGRATED, {"manifest_sha256": digest, **m["options"]})
        store.call("store_cleanup_finish", p_sha256=digest, p_result={"marked": True})
        return Outcome.of(**info)

    budget = limit if limit is not None else len(rows) + len(keys)
    take_rows = rows[:budget]
    take_keys = keys[:budget - len(take_rows)]
    be = LedgerBackend(store)
    failed: dict[str, str] = {}
    purged = freed = 0
    skipped: dict[str, int] = {}

    if scope == "retirement":
        for part in _chunks(take_rows, BATCH):
            sizes = {r["id"]: r["size"] for r in part}
            claimed = store.call("store_retire_claim", p_sha256=digest, p_ids=list(sizes))
            res = store.blobs.delete([x["key"] for x in claimed])
            failed.update(res.failed)
            ok = [x["id"] for x in claimed if x["key"] not in res.failed]
            if ok:
                store.call("store_retire_complete", p_sha256=digest, p_ids=ok)
            purged += len(ok)
            freed += sum(sizes[i] for i in ok)
            if failed:
                break
    elif take_rows:
        ex = execute(be, run["run_id"], now, [current[r["id"]] for r in take_rows], 100)
        purged, freed, failed, skipped = ex.purged, ex.bytes, dict(ex.failed), dict(ex.skipped)

    deleted = 0
    if take_keys and not failed:
        deleted, errs = _delete_objects(store, take_keys, min(int(cc["trial_batch"]), BATCH))
        failed.update(errs)
        size = {o[0]: o[1] for o in left}
        freed += sum(size[k] for k in take_keys[:deleted])

    remaining = len(rows) + len(keys) - purged - deleted
    info.update(purged=purged, deleted=deleted, failed=len(failed), failures=dict(list(failed.items())[:10]),
                skipped=skipped, remaining=remaining, freed_bytes=freed)
    be.finish(run["run_id"], now, {"purged": purged + deleted, "failed": len(failed),
                                   "skipped": sum(skipped.values()), "bytes": freed, "detail": info})
    if failed:
        return Outcome.of(["maintenance_task_failed"], **info)
    if remaining:
        return Outcome.of(["gc_backlog"], **info)

    if m["objects"]:
        after = _scan(store, m["prefixes"])
        still = [o[0] for o in m["objects"] if o[0] in after]
        lost = [k for k in live if k not in after]
        info.update(post_remaining=len(still), post_missing_live=len(lost))
        if still or lost:
            return Outcome.of(["maintenance_task_failed"], **info, error="post-deletion check failed")
    store.call("store_cleanup_finish", p_sha256=digest, p_result=info)
    return Outcome.of(**info)


# ---------------------------------------------------------------- CLI

def main(argv: Sequence[str] | None = None, *, store: LedgerStore | None = None,
         now: datetime | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m stockradar.store.cleanup", description="一回限りの削除")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="削除一覧を作る（何も消さない）")
    p.add_argument("scope", choices=SCOPES)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--table", action="append", default=[])
    p.add_argument("--prefix", action="append", default=[])
    p.add_argument("--keep", action="append", default=[])
    p.add_argument("--include-kept", action="store_true")
    b = sub.add_parser("backup", help="退避と照合を行い、退避情報入りの一覧を書く")
    b.add_argument("manifest", type=Path)
    b.add_argument("--dest", type=Path, action="append", required=True)
    b.add_argument("--out", type=Path, required=True)
    a = sub.add_parser("apply", help="--approve が無ければ検査のみ")
    a.add_argument("manifest", type=Path)
    a.add_argument("--approve")
    a.add_argument("--dest", type=Path, action="append", default=[])
    a.add_argument("--limit", type=int)
    r = sub.add_parser("restore", help="退避からローカルへ復元する")
    r.add_argument("--dest", type=Path, required=True)
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--match", default="")
    args = ap.parse_args(argv)
    t = now or datetime.now(timezone.utc)

    def emit(m: dict[str, Any], path: Path) -> Outcome:
        raw = manifest_bytes(m)
        path.write_bytes(raw)
        return Outcome.of(manifest=path.name, manifest_sha256=sha256(raw), scope=m["scope"], count=m["count"],
                          bytes=m["bytes"], kept=len(m["kept"]))

    try:
        if args.cmd == "restore":
            out = Outcome.of(restored=restore(args.dest, args.out, match=args.match))
        else:
            loaded = load_manifest(args.manifest) if args.cmd != "plan" else None
            s = store or open_store()
            if args.cmd == "plan":
                out = emit(build_plan(s, args.scope, t, tables=args.table, prefixes=args.prefix,
                                      include_kept=args.include_kept, keep=args.keep), args.out)
            elif args.cmd == "backup":
                assert loaded is not None
                out = emit(create_backup(s, loaded[0], args.dest, t), args.out)
            else:
                assert loaded is not None
                out = apply(s, loaded[0], loaded[1], t, approve=args.approve, dests=args.dest, limit=args.limit)
    except Exception as exc:
        out = failure(exc)
    print(json.dumps(out.to_dict(), ensure_ascii=False, default=str))
    return 1 if out.failed else 0


if __name__ == "__main__":
    sys.exit(main())
