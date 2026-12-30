"""対象抽出・重複除去・順位付け・行の組み立て（I/O なし）。"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any

import pandas as pd

from stockradar.core.links import safe_url
from stockradar.core.outcome import PipelineError
from stockradar.event_causes.scoring import RankedCandidate, classify_cause_type, rank_candidates
from stockradar.event_causes.selection_rules import evaluate_any_of
from stockradar.events.config import TOP_N, ScoringConfig
from stockradar.events.model import Event, RowStatus, norm_code
from stockradar.utils.research_prompt_block import format_research_prompt_block
from stockradar.utils.stock_name_shortener import shorten_stock_name

SLOTS = ("title", "url", "source", "score")
LEGACY_COLUMNS: list[str] = ["event_cause_type", "research_prompt_block",
                             *[f"event_news_{i}_{s}" for i in range(1, TOP_N + 1) for s in SLOTS]]
EVENT_COLUMNS: list[str] = [*LEGACY_COLUMNS, "event_status"]
SCORE_COLUMNS = frozenset(c for c in LEGACY_COLUMNS if c.endswith("_score"))
URL_COLUMNS = tuple(c for c in LEGACY_COLUMNS if c.endswith("_url"))

UNKNOWN_CAUSE_TEXT = "材料不明・需給起因疑い"
CAUSE_UNAVAILABLE = "U"
CAUSE_NOT_COLLECTED = "N"
NOTE_KEY = "イベント情報の取得状況"
NOTES = {
    RowStatus.UNAVAILABLE: "ニュース・開示情報を取得できませんでした。材料の有無は未確認です。",
    RowStatus.NOT_COLLECTED: "ニュース・開示情報の収集は停止中です。材料の有無は未確認です。",
}

SUMMARY_COLUMNS = ["date", "code", "name", "z_value", "cause_type", "top_score", "top_source", "top_event_type",
                   "top_title", "candidate_count", "scoring_mode", "event_status"]
CANDIDATE_COLUMNS = ["date", "code", "rank", "cause_type", "cause_score", "score_time_proximity",
                     "score_source_reliability", "score_issuer_specificity", "score_disclosure_channel",
                     "score_category_signal", "score_document_structure", "score_name_match",
                     "score_confidence_base", "event_source", "event_published_at", "event_title", "event_url",
                     "event_type", "event_source_category"]


def cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    try:
        if pd.isna(v):
            return ""
    except (TypeError, ValueError):
        return str(v)
    return str(v).strip()


def number(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def rule_columns(rules: Mapping[str, Any]) -> list[str]:
    return [str(r.get("column") or ("candle_labels" if r["type"] == "candle_labels_contains_any" else ""))
            for r in rules["any_of"]]


def frame_codes(frame: pd.DataFrame) -> list[str]:
    return [norm_code(cell(v) if not isinstance(v, (int, float)) else v) for v in frame["code"].tolist()]


def check_frame(frame: pd.DataFrame, cfg: ScoringConfig) -> list[str]:
    if not isinstance(frame, pd.DataFrame):
        raise PipelineError("input_invalid", "frame must be a DataFrame")
    missing = [c for c in ["code", *rule_columns(cfg.rules)] if c not in frame.columns]
    if missing:
        raise PipelineError("input_invalid", f"missing columns: {missing}")
    codes = frame_codes(frame)
    if any(not c for c in codes):
        raise PipelineError("input_invalid", "empty code")
    if len(set(codes)) != len(codes):
        raise PipelineError("input_invalid", "duplicate codes")
    return codes


@dataclass(frozen=True)
class Target:
    pos: int
    code: str
    name: str
    z: float | None
    price_change: float | None
    prompt: str


def _prompt(row: pd.Series, code: str) -> str:
    rec = row.to_dict()
    rec["code"] = code
    d = rec.get("date")
    if isinstance(d, (datetime, date)) and not pd.isna(d):
        rec["date"] = d.strftime("%Y-%m-%d")
    return format_research_prompt_block(pd.Series(rec, dtype=object))


def select_targets(frame: pd.DataFrame, codes: list[str], cfg: ScoringConfig) -> list[Target]:
    if frame.empty:
        return []
    cols = rule_columns(cfg.rules)
    z_col = next((c for c in cols if c.startswith("z_turnover_")), "")
    view = frame[list(dict.fromkeys(cols))]
    out = []
    for pos, rec in enumerate(view.to_dict("records")):
        if not evaluate_any_of(pd.Series(rec, dtype=object), cfg.rules):
            continue
        row = frame.iloc[pos]
        out.append(Target(pos, codes[pos], cell(row.get("name")), number(rec.get(z_col)),
                          number(row.get("price_change_pct")), _prompt(row, codes[pos])))
    return out


def priority(targets: Iterable[Target]) -> tuple[str, ...]:
    """予算切れに備え、異常度の大きい銘柄から取得する。"""
    return tuple(t.code for t in sorted(targets, key=lambda t: (-abs(t.z or 0.0), t.code)))


# ---------------------------------------------------------------- 重複除去

_RE_DOC = re.compile(r"(?:/inbs/|/disclosures/pdf/\d{8}/)(\d{18})(?:\.pdf|/|$)")
_RE_PUNCT = re.compile(r"[\W_]+")


def disclosure_id(url: str) -> str | None:
    m = _RE_DOC.search(url)
    return m[1] if m else None


def _title_key(title: str) -> str:
    return _RE_PUNCT.sub("", unicodedata.normalize("NFKC", title).lower())


def _is_disclosure(ev: Event) -> bool:
    return ev.source == "tdnet" or disclosure_id(ev.url) is not None or ev.source_category == "開示"


def _better(old: Event, new: Event) -> Event:
    if old.source == "tdnet":
        return old
    if new.source == "tdnet" or new.confidence_base > old.confidence_base:
        return new
    return old


def dedupe(events: Iterable[Event]) -> tuple[list[Event], int]:
    """同一イベントと、複数の提供元に現れた同じ開示をまとめる。TDnet を優先する。"""
    items = list(events)
    # 1) 完全一致（旧実装と同じ鍵）
    exact: dict[tuple[str, str, str], Event] = {}
    for ev in items:
        k = (ev.code, ev.published_at, ev.title.strip())
        exact[k] = _better(exact[k], ev) if k in exact else ev
    # 2) 開示書類 ID の一致
    by_doc: dict[tuple[str, str], tuple[str, str, str]] = {}
    for k, ev in list(exact.items()):
        doc = disclosure_id(ev.url)
        if doc is None:
            continue
        prev = by_doc.get((ev.code, doc))
        if prev is None:
            by_doc[(ev.code, doc)] = k
            continue
        exact[prev] = _better(exact[prev], ev)
        del exact[k]
    # 3) 提供元をまたぐ、同日・同表題（表記揺れを無視）の開示
    by_title: dict[tuple[str, str, str], tuple[str, str, str]] = {}
    for k, ev in list(exact.items()):
        if not _is_disclosure(ev):
            continue
        tk = (ev.code, ev.published_at[:10], _title_key(ev.title))
        prev = by_title.get(tk)
        if prev is None:
            by_title[tk] = k
            continue
        old = exact[prev]
        a, b = disclosure_id(old.url), disclosure_id(ev.url)
        if old.source == ev.source or (a and b and a != b):
            continue
        exact[prev] = _better(old, ev)
        del exact[k]
    out = sorted(exact.values(), key=lambda e: (e.code, e.published_at, e.source))
    return out, len(items) - len(out)


def sanitize(events: Iterable[Event]) -> tuple[list[Event], int]:
    out, rejected = [], 0
    for ev in events:
        if ev.url:
            url = safe_url(ev.url)
            if url is None:
                rejected += 1
            if url != ev.url:
                ev = replace(ev, url=url or "")
        out.append(ev)
    return out, rejected


# ---------------------------------------------------------------- 順位付け

def aliases_for(name: str, extra: Iterable[str]) -> list[str]:
    out: list[str] = []
    for a in ([name, shorten_stock_name(name)] if name else []) + list(extra):
        a = a.strip()
        if a and a not in out:
            out.append(a)
    return out


@dataclass(frozen=True)
class Ranked:
    target: Target
    cause: str
    candidates: tuple[RankedCandidate, ...]


def rank(targets: Iterable[Target], events: Iterable[Event], run_date: date, cfg: ScoringConfig) -> list[Ranked]:
    by_code: dict[str, list[Event]] = defaultdict(list)
    for ev in events:
        by_code[ev.code].append(ev)
    out = []
    for t in targets:
        cands = rank_candidates(run_date, by_code.get(t.code, []), price_change_pct=t.price_change,
                                weights=cfg.weights, mode=cfg.mode,
                                target_name_aliases=aliases_for(t.name, cfg.aliases.get(t.code, ())))
        cause = classify_cause_type(cands, decision_threshold=cfg.decision_threshold, mode=cfg.mode,
                                    a_threshold=cfg.a_threshold)
        out.append(Ranked(t, cause, tuple(cands)))
    return out


# ---------------------------------------------------------------- 行

def blank_row(status: RowStatus = RowStatus.NOT_TARGET) -> dict[str, Any]:
    row: dict[str, Any] = {c: (math.nan if c in SCORE_COLUMNS else "") for c in LEGACY_COLUMNS}
    row["event_status"] = status.value
    return row


def with_note(prompt: str, status: RowStatus) -> str:
    obj = json.loads(prompt) if prompt else {}
    obj[NOTE_KEY] = NOTES[status]
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def missing_row(prompt: str, status: RowStatus) -> dict[str, Any]:
    row = blank_row(status)
    row["event_cause_type"] = CAUSE_UNAVAILABLE if status == RowStatus.UNAVAILABLE else CAUSE_NOT_COLLECTED
    row["research_prompt_block"] = with_note(prompt, status)
    return row


def build_row(r: Ranked, complete: bool) -> dict[str, Any]:
    """候補があれば found。なければ全提供元が完全なときだけ none。"""
    if r.cause == "C":
        if not complete:
            return missing_row(r.target.prompt, RowStatus.UNAVAILABLE)
        row = blank_row(RowStatus.NONE)
        row["event_news_1_title"] = UNKNOWN_CAUSE_TEXT
    else:
        row = blank_row(RowStatus.FOUND)
        for i, c in enumerate(r.candidates[:TOP_N], start=1):
            row[f"event_news_{i}_title"] = c.event.title
            row[f"event_news_{i}_url"] = safe_url(c.event.url) or ""
            row[f"event_news_{i}_source"] = c.event.source
            row[f"event_news_{i}_score"] = c.cause_score
    row["event_cause_type"] = r.cause
    row["research_prompt_block"] = r.target.prompt
    return row


def assemble(frame: pd.DataFrame, rows: Mapping[int, dict[str, Any]]) -> pd.DataFrame:
    out = frame.drop(columns=[c for c in EVENT_COLUMNS if c in frame.columns]).copy()
    if "code" in out.columns:
        out["code"] = pd.Series([cell(v) if not isinstance(v, (int, float)) else norm_code(v)
                                 for v in out["code"].tolist()], index=out.index, dtype=object)
    blank = blank_row()
    n = len(out)
    cols = {}
    for c in EVENT_COLUMNS:
        vals = [rows[i][c] if i in rows else blank[c] for i in range(n)]
        cols[c] = pd.Series(vals, index=out.index, dtype="float64" if c in SCORE_COLUMNS else object)
    return pd.concat([out, pd.DataFrame(cols, index=out.index)], axis=1)


def summary_frame(ranked: Iterable[tuple[Ranked, str]], run_date: date, mode: str) -> pd.DataFrame:
    recs = []
    for r, status in ranked:
        top = r.candidates[0] if r.candidates else None
        recs.append([run_date.isoformat(), r.target.code, r.target.name, r.target.z, r.cause,
                     top.cause_score if top else 0.0, top.event.source if top else "",
                     top.event.event_type if top else "", top.event.title if top else "",
                     len(r.candidates), mode, status])
    return pd.DataFrame(recs, columns=SUMMARY_COLUMNS)


def candidates_frame(ranked: Iterable[Ranked], run_date: date) -> pd.DataFrame:
    recs = []
    for r in ranked:
        for i, c in enumerate(r.candidates, start=1):
            e = c.event
            recs.append([run_date.isoformat(), r.target.code, i, r.cause, c.cause_score, c.score_time_proximity,
                         c.score_source_reliability, c.score_issuer_specificity, c.score_disclosure_channel,
                         c.score_category_signal, c.score_document_structure, c.score_name_match,
                         c.score_confidence_base, e.source, e.published_at, e.title, e.url, e.event_type,
                         e.source_category])
    return pd.DataFrame(recs, columns=CANDIDATE_COLUMNS)
