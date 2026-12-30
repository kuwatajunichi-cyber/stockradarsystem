from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

from stockradar.core.codec import csv_bytes, read_csv
from stockradar.core.outcome import PipelineError
from stockradar.events import api
from stockradar.events.api import EVENT_COLUMNS
from stockradar.events.config import load_events_config
from stockradar.events.fake import DisabledSource, FakeSource
from stockradar.events.model import from_record, make_event, to_record
from stockradar.events.ranking import (CANDIDATE_COLUMNS, LEGACY_COLUMNS, NOTE_KEY, SUMMARY_COLUMNS,
                                       UNKNOWN_CAUSE_TEXT, dedupe)

pytestmark = pytest.mark.unit
FIX = Path(__file__).parents[1] / "fixtures" / "adr006" / "events"
D = date(2026, 12, 14)
TURL = "https://www.release.tdnet.info/inbs/140120261214000001.pdf"
KURL = "https://kabutan.jp/disclosures/pdf/20261214/140120261214000001/"


def frame(*rows):
    rows = rows or (("9999", "テスト工業", 3.0), ("999A", "サンプル", 4.0), ("1000", "対象外", 1.0))
    return pd.DataFrame({"date": "2026-12-14", "code": [r[0] for r in rows], "name": [r[1] for r in rows],
                         "z_turnover_60": [r[2] for r in rows]})


def tev(code="9999", at=datetime(2026, 12, 14, 10), title="業績予想の修正に関するお知らせ", url=TURL):
    return make_event(code, "tdnet", at, title, url, has_xbrl=False, has_update_history=False)


def kev(code="9999", at=datetime(2026, 12, 14, 10), title="テスト工業が上昇", url=None, cat="材料"):
    return make_event(code, "kabutan", at, title, url or f"https://kabutan.jp/stock/news?code={code}&b=n1",
                      source_category=cat)


def run(f=None, *sources, **kw):
    return api.enrich(frame() if f is None else f, D, sources=list(sources), today=D, **kw)


def statuses(res):
    return res.frame["event_status"].tolist()


def test_columns():
    assert len(EVENT_COLUMNS) == 15 and EVENT_COLUMNS[-1] == "event_status"
    assert EVENT_COLUMNS[:3] == ["event_cause_type", "research_prompt_block", "event_news_1_title"]


def test_normal():
    f = frame()
    res = run(f, FakeSource("tdnet", [tev()]), FakeSource("kabutan"))
    assert list(res.frame.columns) == [*f.columns, *EVENT_COLUMNS]
    assert statuses(res) == ["found", "none", "not_target"]
    assert res.outcome.status == "success"
    r = res.frame.iloc[0]
    assert (r.event_cause_type, r.event_news_1_url, r.event_news_1_source) == ("B", TURL, "tdnet")
    assert res.frame.iloc[1].event_news_1_title == UNKNOWN_CAUSE_TEXT
    assert res.frame.iloc[2].event_cause_type == ""
    assert api.coverage(res.manifest) == {"sources": {"tdnet": "complete", "kabutan": "complete"},
                                          "lookback_days": 20, "cutoff": "15:30"}
    assert json.loads(res.artifacts["event_manifest.json"])["targets"] == 2
    assert len(f.columns) == 4  # 入力は変更しない


def _assert_artifacts(res):
    assert list(read_csv(res.artifacts["event_cause_summary.csv"]).columns) == SUMMARY_COLUMNS
    assert list(read_csv(res.artifacts["event_cause_candidates.csv"]).columns) == CANDIDATE_COLUMNS
    assert list(read_csv(csv_bytes(res.frame)).columns)[-15:] == EVENT_COLUMNS


def test_zero_targets():
    src = FakeSource("tdnet", status="failed")
    for f in (frame(("1000", "x", 0.1)), frame().iloc[:0]):
        res = run(f, src)
        assert res.outcome.status == "success" and src.calls == []
        assert set(statuses(res)) <= {"not_target"}
        assert res.artifacts["events.jsonl"] == b""
        _assert_artifacts(res)


def test_zero_candidates_is_not_degraded():
    # 候補なしの比率では判定しない（X14）
    res = run(None, FakeSource("tdnet"))
    assert res.outcome.status == "success" and statuses(res)[:2] == ["none", "none"]
    _assert_artifacts(res)


@pytest.mark.parametrize("status,reason", [("failed", "events_unavailable"), ("blocked", "events_blocked"),
                                           ("truncated", "events_truncated"), ("partial", "events_partial")])
def test_failure_injection(status, reason):
    res = run(None, FakeSource("tdnet", status=status))
    assert res.outcome.status == "degraded" and res.outcome.reasons == (reason,)
    assert statuses(res) == ["unavailable", "unavailable", "not_target"]
    r = res.frame.iloc[0]
    assert r.event_cause_type == "U" and r.event_news_1_title == ""
    assert NOTE_KEY in json.loads(r.research_prompt_block)
    assert res.manifest["sources"]["tdnet"]["failures"] == 2
    _assert_artifacts(res)


def test_partial_failure_keeps_found():
    res = run(None, FakeSource("tdnet", [tev()]), FakeSource("kabutan", status="blocked"))
    assert statuses(res)[:2] == ["found", "unavailable"]
    assert res.outcome.reasons == ("events_blocked",)
    res = run(None, FakeSource("kabutan", gaps={"999A": "failed"}))
    assert statuses(res)[:2] == ["none", "unavailable"] and res.outcome.reasons == ("events_partial",)


def test_source_exception_degrades():
    res = run(None, FakeSource("tdnet", error=RuntimeError("boom")))
    assert res.outcome.reasons == ("events_unavailable",)
    assert "RuntimeError" in res.manifest["sources"]["tdnet"]["details"][0]


def test_all_disabled():
    for srcs in ([DisabledSource("tdnet"), DisabledSource("kabutan")], []):
        res = run(None, *srcs)
        assert res.outcome.status == "success" and res.outcome.reasons == ("events_disabled",)
        assert statuses(res) == ["not_collected", "not_collected", "not_target"]
        assert res.frame.iloc[0].event_cause_type == "N"
        _assert_artifacts(res)


def test_all_disabled_from_env(monkeypatch):
    monkeypatch.setenv("EVENTS_DISABLED_SOURCES", "all")
    res = api.enrich(frame(), D, today=D)
    assert api.coverage(res.manifest)["sources"] == {"tdnet": "disabled", "kabutan": "disabled"}


def test_window_cutoff_and_categories():
    evs = [tev(at=datetime(2026, 12, 14, 15, 30), title="a", url=TURL.replace("01.pdf", "11.pdf")),
           tev(at=datetime(2026, 12, 14, 15, 31), title="b", url=TURL.replace("01.pdf", "12.pdf")),
           tev(at=datetime(2026, 11, 24, 0, 0), title="c", url=TURL.replace("01.pdf", "13.pdf")),
           tev(at=datetime(2026, 11, 23, 23, 59), title="d", url=TURL.replace("01.pdf", "14.pdf"))]
    res = run(None, FakeSource("tdnet", evs), FakeSource("kabutan", [kev(cat="特集")]))
    titles = [json.loads(x)["title"] for x in res.artifacts["events.jsonl"].decode().splitlines()]
    assert titles == ["c", "a"] and res.manifest["excluded_by_category"] == 1


def test_dedupe_rules():
    assert dedupe([kev(url=KURL, title="別表記"), tev()])[0] == [tev()]
    assert dedupe([kev(title=tev().title), tev()])[0] == [tev()]
    loose = kev(at=datetime(2026, 12, 14, 10, 5), title="業績予想の修正に関する お知らせ。", cat="開示")
    assert dedupe([loose, tev()])[0] == [tev()]
    # 書類 ID が違う開示、開示でない記事は残す
    assert dedupe([kev(at=datetime(2026, 12, 14, 11), title=tev().title, url=KURL.replace("01/", "02/")), tev()])[1] == 0
    assert dedupe([kev(at=datetime(2026, 12, 14, 11), title=tev().title), tev()])[1] == 0


@pytest.mark.parametrize("url", ["javascript:alert(1)", "http://www.release.tdnet.info/inbs/1.pdf",
                                 "https://www.release.tdnet.info.evil.example/x",
                                 "https://evil.example" "@www.release.tdnet.info/x", "https://kabutan.jp:8443/x"])
def test_unsafe_urls_removed(url):
    res = run(None, FakeSource("tdnet", [tev(url=url)]))
    assert res.frame.iloc[0].event_status == "found" and res.frame.iloc[0].event_news_1_url == ""
    assert res.manifest["urls_rejected"] == 1


def test_codes_are_strings():
    f = pd.DataFrame({"code": [1301, 7203], "z_turnover_60": ["3.5", ""]})
    src = FakeSource("tdnet", [tev(code="1301")])
    res = run(f, src)
    assert res.frame["code"].tolist() == ["1301", "7203"] and statuses(res) == ["found", "not_target"]
    f = pd.DataFrame({"date": [pd.Timestamp("2026-12-14")], "code": ["1301"], "z_turnover_60": [3.0]})
    assert '"2026-12-14"' in run(f, src).frame.iloc[0].research_prompt_block


def test_priority_order():
    src = FakeSource("kabutan")
    run(None, src)
    assert src.calls[0].codes == ("999A", "9999")


def test_alias_dictionary_used():
    cfg = load_events_config()
    cfg = replace(cfg, scoring=replace(cfg.scoring, aliases={"9999": ("べつめい",)}))
    res = run(None, FakeSource("kabutan", [kev(title="べつめいが上昇")]), config=cfg)
    assert read_csv(res.artifacts["event_cause_candidates.csv"]).iloc[0].score_name_match == "1.0"


@pytest.mark.parametrize("f", [pd.DataFrame({"code": ["1"]}), pd.DataFrame({"z_turnover_60": [1.0]}),
                               frame(("1000", "a", 3), ("1000", "b", 3)), frame(("", "a", 3))])
def test_invalid_input(f):
    with pytest.raises(PipelineError) as e:
        run(f, FakeSource("tdnet"))
    assert e.value.code == "input_invalid"


def test_unregistered_source_and_contract():
    with pytest.raises(PipelineError) as e:
        run(None, FakeSource("rogue"))
    assert e.value.code == "preflight_failed"
    with pytest.raises(PipelineError) as e:
        run(None, FakeSource("tdnet", [kev()]))
    assert e.value.code == "events_contract_violation"


def test_idempotent_and_corrupt_cache():
    a = run(None, FakeSource("tdnet", [tev()]))
    b = run(a.frame, FakeSource("tdnet", [tev()]), cache=a.cache)
    assert csv_bytes(a.frame) == csv_bytes(b.frame) and a.cache == b.cache
    assert run(None, FakeSource("tdnet"), cache=b"junk").manifest["cache_status"] == "discarded"


def test_fallback():
    res = api.fallback(frame(), D)
    assert statuses(res) == ["unavailable", "unavailable", "not_target"]
    assert res.outcome.status == "degraded" and res.outcome.reasons == ("events_job_failed",)
    assert res.cache is None
    assert set(api.coverage(res.manifest)["sources"].values()) == {"failed"}
    _assert_artifacts(res)
    assert statuses(api.fallback(frame().iloc[:0], D)) == []
    assert statuses(api.fallback(pd.DataFrame({"code": ["1000"]}), D)) == ["unavailable"]


def test_coverage_empty_manifest():
    assert api.coverage({}) == {"sources": {}, "lookback_days": 20, "cutoff": "15:30"}


# ------------------------------------------------------------ carry_over

def original():
    res = run(frame(("9999", "テスト工業", 3.0), ("999A", "サンプル", 1.0), ("1000", "対象外", 5.0),
                    ("2000", "旧", 3.0)), FakeSource("tdnet", [tev()]))
    return read_csv(csv_bytes(res.frame)).drop(columns=["event_status"])


def test_carry_over_reuses_and_fetches_new():
    orig = original()
    orig.loc[0, "research_prompt_block"] = '{"orig":1}'
    f = frame(("9999", "テスト工業", 3.0), ("999A", "サンプル", 4.0), ("1000", "対象外", 1.0), ("2000", "旧", 3.0))
    src = FakeSource("tdnet", [tev(code="999A")])
    res = api.carry_over(f, orig, D, sources=[src], today=D)
    assert statuses(res) == ["found", "found", "not_target", "none"]
    assert src.calls[0].codes == ("999A",)
    out = read_csv(csv_bytes(res.frame))
    for c in LEGACY_COLUMNS:
        assert out.loc[0, c] == orig.loc[0, c] and out.loc[3, c] == orig.loc[3, c]
    assert (res.manifest["carried"], res.manifest["newly_targeted"]) == (2, 1)


def test_carry_over_nothing_new():
    src = FakeSource("tdnet")
    res = api.carry_over(frame(("9999", "x", 3.0)), original(), D, sources=[src], cache=b"keep", today=D)
    assert src.calls == [] and res.cache == b"keep" and res.outcome.status == "success"
    assert api.coverage(res.manifest)["sources"] == {}


def test_carry_over_out_of_range():
    res = api.carry_over(frame(), original(), D, sources=[FakeSource("tdnet", available_from=D)], today=D)
    assert statuses(res)[:2] == ["found", "unavailable"]
    assert res.manifest["sources"]["tdnet"]["out_of_range"] is True


def test_carry_over_sanitizes_and_retries_unavailable():
    orig = original()
    orig.loc[0, "event_news_1_url"] = "javascript:alert(1)"
    res = api.carry_over(frame(), orig, D, sources=[FakeSource("tdnet")], today=D)
    assert res.frame.loc[0, "event_news_1_url"] == "" and res.manifest["urls_rejected"] == 1
    prev = api.fallback(frame(), D).frame
    res = api.carry_over(frame(), prev, D, sources=[FakeSource("tdnet", [tev()])], today=D)
    assert statuses(res)[:2] == ["found", "none"]
    assert statuses(api.carry_over(frame(), pd.DataFrame(), D, sources=[FakeSource("tdnet")], today=D))[0] == "none"


# ------------------------------------------------------------ 旧実装との一致

def test_parity_with_legacy():
    recs = [json.loads(x) for x in (FIX / "parity_events.jsonl").read_text(encoding="utf-8").splitlines()]
    evs = [from_record(r) for r in recs]
    for r, e in zip(recs, evs, strict=True):
        bare = {k: r[k] for k in ("code", "source", "published_at", "title", "url", "source_category",
                                  "has_xbrl", "listing_exchange", "has_update_history")}
        assert to_record(from_record(bare)) == to_record(e)
    cfg = load_events_config()
    cfg = replace(cfg, scoring=replace(cfg.scoring, aliases={}))
    f = read_csv((FIX / "parity_input.csv").read_bytes())
    srcs = [FakeSource(n, [e for e in evs if e.source == n]) for n in ("tdnet", "kabutan")]
    res = api.enrich(f, D, sources=srcs, today=D, config=cfg)
    got = read_csv(csv_bytes(res.frame))
    want = read_csv((FIX / "parity_expected.csv").read_bytes())
    for c in LEGACY_COLUMNS:
        if c.endswith("_score"):
            assert pd.to_numeric(got[c]).round(6).fillna(-1).tolist() == \
                pd.to_numeric(want[c]).round(6).fillna(-1).tolist()
        else:
            assert got[c].tolist() == want[c].tolist(), c
    gc = read_csv(res.artifacts["event_cause_candidates.csv"])
    wc = read_csv((FIX / "parity_candidates.csv").read_bytes())
    assert gc.event_url.tolist() == wc.event_url.tolist()
    assert gc.cause_score.astype(float).tolist() == pytest.approx(wc.cause_score.astype(float).tolist())
