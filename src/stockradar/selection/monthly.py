"""月次選定の実行。"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from functools import partial
from typing import Any

from stockradar.core import calendar as cal
from stockradar.core.codec import sha256
from stockradar.core.outcome import Outcome, PipelineError
from stockradar.selection.bundle import (
    EVIDENCE_FILE, FILES, MEMBERS, MonthlyBundle, list_monthly, load_bundle, load_core, member_csv,
    pack_monthly, require_id, unpack_monthly,
)
from stockradar.selection.common import (
    add_months, check_calendar, error_outcome, exceeds, month_of_slot, months_between, parse_month, slot_of,
)
from stockradar.selection.config import UniverseConfig, load_universe_config
from stockradar.selection.delisted_source import commit_delisted, resolve_delisted
from stockradar.selection.http import as_fetcher, live_fetcher
from stockradar.selection.listing import Listing, coerce_listing, fetch_listing
from stockradar.selection.rules import (
    Observation, Prior, check_gates, evidence_csv, observe, priors_from_evidence, select, summarize,
)
from stockradar.store.api import Store, StoredObject
from stockradar.utils.stock_name_shortener import shorten_stock_name

SCHEMA = "adr006_monthly_v1"
FetchFn = Callable[..., Mapping[str, Any]]


@dataclass
class MonthlyResult:
    outcome: Outcome
    files: dict[str, bytes] = field(default_factory=dict)
    obj: StoredObject | None = None


def _default_fetch(provider: Any, now: datetime | None, asof: date) -> tuple[FetchFn, Any]:
    from stockradar.prices.api import fetch_for_universe, settled_session

    if now is None:
        raise PipelineError("invalid_request", "now is required to fetch prices")
    if asof > settled_session(now):
        raise PipelineError("invalid_request", f"asof {asof} is not settled yet")

    if provider is None:
        from stockradar.prices.api import YFinanceProvider

        provider = YFinanceProvider()
    return partial(fetch_for_universe, now=now), provider


def _priors(bundle: MonthlyBundle) -> dict[str, Prior]:
    load_core(bundle)
    if bundle.evidence is not None:
        return priors_from_evidence(bundle.evidence)
    out: dict[str, Prior] = {}
    for m in MEMBERS:
        df = bundle.members(m)
        for c, n in zip(df["code"], df["name"], strict=True):
            out.setdefault(c, Prior(m, n, maybe_failed=(m == "ipo")))
    return out


def _observe_all(fetch: FetchFn, codes: list[str], asof: date, provider: Any,
                 cfg: UniverseConfig) -> dict[str, Observation]:
    if not codes:
        return {}
    res = fetch(codes, asof, provider, min_bars=cfg.selection.fetch_min_bars)
    if not isinstance(res, Mapping):
        raise PipelineError("internal_error", "fetch did not return a mapping")
    return {c: observe(res.get(c), asof, cfg.selection) for c in codes}


def _meta(manifest: Mapping[str, Any], digest: str, approved: bool) -> dict[str, Any]:
    return {
        "schema": SCHEMA, "month": manifest["month"], "asof": manifest["asof"],
        "jpx_as_of": manifest["jpx_as_of"], "counts": manifest["summary"]["counts"],
        "reasons": manifest["reasons"], "prev_id": manifest["prev_id"], "replaces": manifest["replaces"],
        "failed_gates": [g["gate"] for g in manifest["gates"] if not g["passed"]],
        "bundle_sha256": digest, "approved": approved,
    }


def _detail(manifest: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("month", "asof", "jpx_as_of", "prev_slot", "summary", "gates", "delisted")
    return {k: manifest[k] for k in keys if k in manifest}


def _existing(store: Store, obj: StoredObject) -> MonthlyResult:
    require_id(obj)
    b = load_bundle(store, obj)
    load_core(b)
    return MonthlyResult(Outcome.of(["already_complete"], monthly_id=obj.id, monthly_slot=obj.slot,
                                    original_reasons=list(b.manifest.get("reasons") or [])), b.public, obj)


def _approve(store: Store, slot: str, approve: str, current: StoredObject | None, prev: StoredObject | None,
             replace: str | None, dry_run: bool) -> MonthlyResult:
    if current is not None and current.sha256 == approve:
        return _existing(store, current)
    cand = store.get("monthly_candidate", slot)
    if cand is None:
        raise PipelineError("invalid_request", f"no candidate for {slot}")
    if cand.sha256 != approve:
        raise PipelineError("invalid_request", "approval hash does not match the candidate",
                            {"candidate_sha256": cand.sha256})
    data = store.read(cand)
    b = unpack_monthly(data)
    load_core(b)
    m = b.manifest
    if m.get("schema") != SCHEMA or m.get("month") != slot:
        raise PipelineError("input_invalid", "candidate manifest mismatch")
    if m.get("prev_id") != (prev.id if prev else None):
        raise PipelineError("storage_conflict", "previous monthly changed after the candidate was built")
    if m.get("replaces") != (current.sha256 if current else None):
        raise PipelineError("storage_conflict", "committed monthly changed after the candidate was built")
    reasons = list(m.get("reasons") or [])
    detail = {**_detail(m), "approved_sha256": approve}
    if dry_run:
        return MonthlyResult(Outcome.of(reasons, dry_run=True, **detail), b.public, None)
    obj = store.put("monthly", slot, data, meta=_meta(m, approve, True), expected=replace)
    return MonthlyResult(Outcome.of(reasons, monthly_id=obj.id, **detail), b.public, obj)


def _check_listing_age(lst: Listing, month: date, cfg: UniverseConfig) -> None:
    age = months_between(lst.as_of, month)
    if not 1 <= age <= cfg.listing.max_age_months:
        raise PipelineError("input_invalid", f"jpx listing as of {lst.as_of} is not usable for {slot_of(month)}")


def _run(store: Store, month: Any, provider: Any, listing: Any, approve: str | None, dry_run: bool,
         fetch: FetchFn | None, replace: str | None, delisted_fetcher: Any, listing_fetcher: Any,
         config: Any, now: datetime | None = None) -> MonthlyResult:
    target = parse_month(month)
    check_calendar(target)
    cfg = load_universe_config(config)
    slot = slot_of(target)
    if approve is not None and not str(approve).strip():
        raise PipelineError("invalid_request", "empty approval hash")

    current = store.get("monthly", slot)
    if replace is not None:
        if current is None or current.sha256 != replace:
            if not (approve and current is not None and current.sha256 == approve):
                raise PipelineError("storage_conflict", "replace hash does not match the committed monthly")
    elif current is not None and (approve is None or approve == current.sha256):
        return _existing(store, current)
    elif current is not None:
        raise PipelineError("storage_conflict", f"monthly {slot} is already committed; pass replace to overwrite")

    older = list_monthly(store, slot_of(add_months(target, -1)))
    prev = older[-1] if older else None
    if prev is not None:
        require_id(prev)
    if approve is not None:
        return _approve(store, slot, approve.strip(), current, prev, replace, dry_run)

    asof = cal.last_session_of_prev_month(target)
    reasons: list[str] = []
    priors: dict[str, Prior] = {}
    gap = 1
    if prev is not None:
        priors = _priors(load_bundle(store, prev))
        gap = months_between(month_of_slot(prev.slot), target)
        if gap > 1:
            reasons.append("universe_prev_missing")

    injected = listing is not None or fetch is not None
    if fetch is None:
        fetch, provider = _default_fetch(provider, now, asof)
    if listing is None:
        lf = as_fetcher(listing_fetcher) if listing_fetcher is not None else live_fetcher(cfg.http)
        lst = fetch_listing(lf, cfg.listing.page_url)
    else:
        lst = coerce_listing(listing)
    _check_listing_age(lst, target, cfg)
    names = {c: shorten_stock_name(str(n).strip()) for c, n in lst.names.items()}

    src = resolve_delisted(store, lst.as_of, asof, cfg, fetcher=delisted_fetcher, offline=injected)
    reasons += src.reasons
    delisted = {c: d for c, d in src.between(lst.as_of, asof).items() if c in names}
    if exceeds(len(delisted), len(names), cfg.delisted.max_removal_ratio):
        raise PipelineError("delisted_excess_removal", f"{len(delisted)} of {len(names)} listed codes delisted",
                            {"removed": sorted(delisted)})
    later = {c: d for c, d in src.between(asof + timedelta(days=1)).items() if c in names}

    codes = sorted(set(names) - set(delisted))
    obs = _observe_all(fetch, codes, asof, provider, cfg)
    for _ in range(cfg.selection.fetch_retries):
        retry = [c for c in codes if not obs[c].ok]
        if not retry or exceeds(len(retry), len(codes), cfg.selection.retry_max_ratio):
            break
        obs.update(_observe_all(fetch, retry, asof, provider, cfg))

    decisions = select(names, obs, priors, delisted, later, gap, cfg.selection, cfg.gates)
    summary = summarize(decisions)
    if summary["fetch_failed_counted"]:
        reasons.append("universe_fetch_carried")
    if not summary["counts"]["core"]:
        raise PipelineError("universe_gate_failed", "core is empty", {"summary": summary})
    gates = check_gates(summary, prev is not None, cfg.gates)

    files = {FILES[m]: member_csv({d.code: d.name for d in decisions if d.membership == m}) for m in MEMBERS}
    manifest = {
        "schema": SCHEMA, "month": slot, "asof": asof.isoformat(), "jpx_as_of": lst.as_of.isoformat(),
        "listing": {"source": lst.source, "sha256": lst.sha256, "count": len(names),
                    "warnings": list(lst.warnings)},
        "prev_slot": prev.slot if prev else None, "prev_id": prev.id if prev else None,
        "prev_sha256": prev.sha256 if prev else None, "replaces": replace,
        "params": {"selection": asdict(cfg.selection), "gates": asdict(cfg.gates)},
        "delisted": {"status": src.status, "error": (src.info.get("error") or {}).get("kind"),
                     "removed": len(delisted)},
        "summary": summary, "gates": gates, "reasons": list(Outcome.of(reasons).reasons),
    }
    data = pack_monthly({**files, EVIDENCE_FILE: evidence_csv(decisions)}, manifest)
    h = sha256(data)
    detail = _detail(manifest)

    if not dry_run:
        commit_delisted(store, src)
    if not all(g["passed"] for g in gates):
        failed = ", ".join(f"{g['gate']} {g['count']}/{g['base']} > {g['limit']}" for g in gates if not g["passed"])
        detail["error"] = f"{failed}; candidate sha256={h}"
        detail["candidate_sha256"] = h
        if not dry_run:
            old = store.get("monthly_candidate", slot)
            cand = store.put("monthly_candidate", slot, data, meta=_meta(manifest, h, False),
                             expected=old.sha256 if old else None)
            detail["candidate_id"] = cand.id
        return MonthlyResult(Outcome.of(["universe_gate_failed", *reasons], dry_run=dry_run, **detail))
    if dry_run:
        return MonthlyResult(Outcome.of(reasons, dry_run=True, bundle_sha256=h, **detail), files, None)
    obj = store.put("monthly", slot, data, meta=_meta(manifest, h, False), expected=replace)
    return MonthlyResult(Outcome.of(reasons, monthly_id=obj.id, **detail), files, obj)


def run_monthly(store: Store, month: date, *, provider: Any = None, listing: Any = None,
                approve: str | None = None, dry_run: bool = False, fetch: FetchFn | None = None,
                replace: str | None = None, delisted_fetcher: Any = None, listing_fetcher: Any = None,
                config: UniverseConfig | Mapping[str, Any] | None = None,
                now: datetime | None = None) -> MonthlyResult:
    """対象月の銘柄を選定して確定する。

    approve: 保存済み候補の sha256。再計算せずその候補を確定する。
    replace: 置き換える確定済み月次の sha256。
    fetch: fetch_for_universe と同じ形の関数。省略時は now（タイムゾーン付きの現在時刻）が必須。
    """
    try:
        return _run(store, month, provider, listing, approve, dry_run, fetch, replace, delisted_fetcher,
                    listing_fetcher, config, now)
    except PipelineError as e:
        return MonthlyResult(error_outcome(e))
