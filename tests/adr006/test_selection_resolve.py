from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from stockradar.core import calendar as cal
from stockradar.core.codec import gz
from stockradar.selection import api
from stockradar.selection.bundle import FILES, member_csv
from stockradar.store.fake import FakeStore

pytestmark = pytest.mark.unit

CORE = member_csv({str(6000 + i): f"社{i}" for i in range(10)})


def monthly(s, slot, core=CORE):
    return s.put("monthly", slot, api.pack_monthly({FILES["core"]: core}, {}))


def patch(s, day, m, reasons=("ok",)):
    return s.put("universe_daily", day.isoformat(), gz(CORE),
                 meta={"monthly_slot": m.slot, "monthly_id": m.id, "reasons": list(reasons), "removed": []})


def reasons(s, day, **kw):
    return api.resolve_universe(s, day, **kw).outcome.reasons


def test_fresh():
    s = FakeStore()
    m = monthly(s, "2027-01")
    patch(s, date(2027, 1, 4), m)
    u = api.resolve_universe(s, date(2027, 1, 4))
    assert u.outcome.reasons == ("ok",) and len(u.frame) == 10 and list(u.frame.columns)[:2] == ["code", "name"]
    assert u.meta["patch_date"] == "2027-01-04" and u.meta["freshness"] == "fresh"


@pytest.mark.parametrize("prev,first,fifth,sixth", [
    ("2026-12", date(2027, 1, 4), date(2027, 1, 8), date(2027, 1, 12)),   # 年末年始と成人の日
    ("2027-04", date(2027, 5, 6), date(2027, 5, 12), date(2027, 5, 13)),  # 大型連休
    ("2027-01", date(2027, 2, 1), date(2027, 2, 5), date(2027, 2, 8)),
])
def test_grace_and_expiry(prev, first, fifth, sixth):
    s = FakeStore()
    m = monthly(s, prev)
    for d in (first, fifth, sixth):
        patch(s, d, m, ("monthly_stale",))
    assert reasons(s, first) == ("monthly_stale",)
    assert reasons(s, fifth) == ("monthly_stale",)
    u = api.resolve_universe(s, sixth)
    assert u.outcome.reasons == ("monthly_expired",) and u.frame.empty
    assert api.run_patch(s, sixth, fetcher=api.FakeFetcher({})).reasons == ("monthly_expired",)


def test_two_months_missing_is_expired_on_first_session():
    s = FakeStore()
    monthly(s, "2026-11")
    assert reasons(s, date(2027, 1, 4)) == ("monthly_expired",)


def test_override():
    s = FakeStore()
    m = monthly(s, "2026-12")
    start = date(2027, 1, 12)
    end = cal.shift(start, 9)
    ov = {"start": start.isoformat(), "end": end.isoformat(), "reason": "調査中"}
    cfg = {"freshness": {"override": ov}}
    patch(s, start, m)
    assert reasons(s, start, config=cfg) == ("monthly_override",)
    assert reasons(s, start, override=ov) == ("monthly_override",)
    assert reasons(s, end, config=cfg)[0] == "monthly_override"
    assert reasons(s, cal.shift(end, 1), config=cfg) == ("monthly_expired",)
    too_long = {**ov, "end": cal.shift(start, 10).isoformat()}
    assert reasons(s, start, config={"freshness": {"override": too_long}}) == ("preflight_failed",)
    assert reasons(s, start, override={**ov, "reason": ""}) == ("preflight_failed",)


def test_missing_and_empty():
    d = date(2027, 1, 4)
    s = FakeStore()
    assert reasons(s, d) == ("monthly_missing",)
    monthly(s, "2027-02")
    assert reasons(s, d) == ("monthly_missing",)
    for body in (b"", b"code,name\n"):
        s2 = FakeStore()
        monthly(s2, "2027-01", body)
        assert reasons(s2, d) == ("monthly_missing",)
        assert api.run_patch(s2, d, fetcher=api.FakeFetcher({})).reasons == ("monthly_missing",)


def test_empty_id():
    s = FakeStore()
    m = monthly(s, "2027-01")
    s.objects[m.id] = replace(m, id="")
    assert reasons(s, date(2027, 1, 4)) == ("monthly_missing",)


def test_patch_fallback():
    s = FakeStore()
    m = monthly(s, "2027-01")
    u = api.resolve_universe(s, date(2027, 1, 5))
    assert u.outcome.reasons == ("patch_stale",) and u.meta["patch_date"] is None and len(u.frame) == 10
    patch(s, date(2027, 1, 4), m, ("delisted_source_stale",))
    patch(s, date(2027, 1, 6), m)
    u = api.resolve_universe(s, date(2027, 1, 5))
    assert set(u.outcome.reasons) == {"patch_stale", "delisted_source_stale"}
    assert u.meta["patch_date"] == "2027-01-04"


def test_patch_of_other_monthly_is_ignored():
    s = FakeStore()
    old = monthly(s, "2026-12")
    patch(s, date(2027, 1, 4), old, ("monthly_stale",))
    new = monthly(s, "2027-01")
    u = api.resolve_universe(s, date(2027, 1, 4))
    assert u.outcome.reasons == ("patch_stale",) and u.meta["monthly_id"] == new.id


def test_corrupt_and_storage_errors():
    s = FakeStore()
    s.put("monthly", "2027-01", b"junk")
    assert reasons(s, date(2027, 1, 4)) == ("input_invalid",)
    s = FakeStore()
    m = monthly(s, "2027-01")
    s.fail_on.add("get:universe_daily")
    assert reasons(s, date(2027, 1, 4)) == ("storage_error",)
    s.fail_on.clear()
    s.put("universe_daily", "2027-01-04", gz(b"code,name\n9999,x\n"),
          meta={"monthly_slot": m.slot, "monthly_id": m.id, "reasons": ["ok"], "removed": []})
    assert reasons(s, date(2027, 1, 4)) == ("input_invalid",)
