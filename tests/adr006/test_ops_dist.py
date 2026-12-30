from __future__ import annotations

import copy
import hashlib
import itertools
import json
import re
from dataclasses import replace
from datetime import date

import pytest

from stockradar.core.outcome import PipelineError
from stockradar.core.settings import load_config
from stockradar.ops import dist as D
from stockradar.ops import drive as G
from stockradar.ops import dropbox as X
from stockradar.ops.common import exit_code
from stockradar.ops.http import FakeHttp, HttpError, Response, TransportError, json_response
from stockradar.ops.mirror import TARGETS, FakeMirror, MirrorError, load_distribution
from stockradar.ops.r2mirror import R2Mirror
from stockradar.store.blobs import MemoryBlobs
from stockradar.store.fake import FakeStore

pytestmark = pytest.mark.unit

CFG = load_distribution()
DAY = date(2027, 1, 13)
CSV = "indicators_event_enriched_20270113.csv"
XLSX = "2027-01-13_Daily.xlsx"
MONTHLY = {n: b"code,name\n" for n in CFG["kinds"]["monthly"]["files"]}
CASES = [("published_csv", "2027-01-13", DAY, {CSV: b"a,b\n"}),
         ("published_xlsx", "2027-01-13", DAY, {XLSX: b"PK"}),
         ("monthly", "2027-01", date(2027, 1, 1), MONTHLY)]
COMBOS = [c for n in range(4) for c in itertools.combinations(TARGETS, n)]


def mirrors(failing=()):
    ms = {t: FakeMirror() for t in TARGETS}
    for t in failing:
        ms[t].fail_put = True
    return ms


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
@pytest.mark.parametrize("failing", COMBOS)
def test_all_combinations_and_resend(case, failing):  # F57
    kind, slot, day, files = case
    store, ms = FakeStore(), mirrors(failing)
    obj = store.put(kind, slot, next(iter(files.values())))
    out = D.distribute(store, obj, files, day, mirrors=ms)
    assert out.status == {0: "success", 3: "failed"}.get(len(failing), "degraded")
    assert {f"mirror_{t}_failed" for t in failing} <= set(out.reasons)
    assert store.mirrors(obj.id) == {t: t not in failing for t in TARGETS}
    loader = (lambda s, o: files) if kind == "monthly" else None
    if failing:
        assert D.resend_failed(store, mirrors=ms, loader=loader, today=DAY).status == "degraded"
    for m in ms.values():
        m.fail_put = False
    assert D.resend_failed(store, mirrors=ms, loader=loader, today=DAY).status == "success"
    assert store.failed_mirrors() == []
    assert all(len(m.puts) == len(files) for m in ms.values())


def test_paths_idempotency_and_replacement():
    store, ms = FakeStore(), mirrors()
    obj = store.put("published_csv", "2027-01-13", b"v1")
    D.distribute(store, obj, {CSV: b"v1"}, DAY, mirrors=ms)
    D.distribute(store, obj, {CSV: b"v1"}, DAY, mirrors=ms)
    key = f"0011_work/2027-01/2027-01-13/{CSV}"
    assert ms["r2"].puts == [key]
    new = store.put("published_csv", "2027-01-13", b"v2", expected=obj.sha256)
    D.distribute(store, new, {CSV: b"v2"}, DAY, mirrors=ms)
    assert all(m.files == {key: b"v2"} for m in ms.values())
    x = store.put("published_xlsx", "2027-01-13", b"x")
    D.distribute(store, x, {XLSX: b"x"}, DAY, mirrors=ms, targets=["drive"])
    assert f"0012_paid/2027-01/{XLSX}" in ms["drive"].files and store.mirrors(x.id) == {"drive": True}


def test_resend_uses_monthly_bundle():
    from stockradar.selection.bundle import pack_monthly

    store, ms = FakeStore(), mirrors(["dropbox"])
    obj = store.put("monthly", "2027-01", pack_monthly({**MONTHLY, "evidence.csv": b"e"}, {}))
    D.distribute(store, obj, MONTHLY, date(2027, 1, 1), mirrors=ms)
    ms["dropbox"].fail_put = False
    assert D.resend_failed(store, mirrors=ms, today=DAY).status == "success"
    assert set(ms["dropbox"].files) == {f"0011_work/2027-01/2027-01-01/{n}" for n in MONTHLY}


def test_resend_skips_expired_and_reports_unreadable():
    store, ms = FakeStore(), mirrors()
    old = store.put("published_csv", "2026-08-03", b"a")
    bad = store.put("published_csv", "2027-01-12", b"b")
    store.record_mirror(old.id, "r2", False)
    store.record_mirror(bad.id, "r2", False)
    del store.blobs[bad.key]
    out = D.resend_failed(store, mirrors=ms, today=DAY)
    assert out.reasons == ("mirror_r2_failed",) and len(out.detail["resend_skipped"]) == 1


def test_invalid_input():
    store = FakeStore()
    obj = store.put("published_csv", "2027-01-13", b"a")
    for o, files, day, kw in [
        (replace(obj, status="pending"), {CSV: b"a"}, DAY, {}),
        (obj, {}, DAY, {}), (obj, {CSV: b""}, DAY, {}), (obj, {"../a.csv": b"a"}, DAY, {}),
        (obj, {"a.txt": b"a"}, DAY, {}), (obj, {CSV: b"a"}, date(2027, 1, 14), {}),
        (obj, {CSV: b"a"}, DAY, {"targets": ["github"]}),
        (store.put("quality", "2027-01-13", b"q"), {CSV: b"a"}, DAY, {}),
        (store.put("monthly", "2027-01", b"m"), {**MONTHLY, "evidence.csv": b"e"}, date(2027, 1, 1), {}),
    ]:
        with pytest.raises(PipelineError):
            D.distribute(store, o, files, day, mirrors=mirrors(), **kw)
    assert not store.mirror_state


def test_missing_credentials_and_disabled_targets():
    store = FakeStore()
    obj = store.put("published_csv", "2027-01-13", b"a")
    assert "mirrors_all_failed" in D.distribute(store, obj, {CSV: b"a"}, DAY, env={}).reasons
    cfg = copy.deepcopy(CFG)
    for c in cfg["targets"].values():
        c["enabled"] = False
    assert D.distribute(store, obj, {CSV: b"a"}, DAY, env={}, config=cfg).reasons == ("check_skipped",)


def test_config_matches_storage_ledger():
    life = load_config("storage_lifecycle.yaml")
    assert CFG["paths"]["physical"] == life["mirror_aliases"]
    assert all(m["retention"]["months"] == CFG["retention"]["months"] for m in life["mirrors"].values())


# ---- cleanup

def seeded():
    ms = mirrors()
    for m in ms.values():
        m.files = {"0011_work/2026-09/2026-09-01/a.csv": b"a", "0011_work/2026-10/2026-10-01/a.csv": b"a",
                   "0012_paid/2026-08/x.xlsx": b"x"}
    return ms


def test_cleanup():
    ms = seeded()
    out = D.cleanup_mirrors(DAY, True, mirrors=ms)
    assert (out.detail["targeted"], out.detail["deleted"], out.detail["cutoff"]) == (6, 0, "2026-10")
    out = D.cleanup_mirrors(DAY, False, mirrors=ms)
    assert out.status == "success" and out.detail["deleted"] == 6
    assert all(list(m.files) == ["0011_work/2026-10/2026-10-01/a.csv"] for m in ms.values())
    assert D.cleanup_mirrors(DAY, False, mirrors=ms).detail["targeted"] == 0


def test_cleanup_failures_are_nonzero():
    ms = seeded()
    ms["r2"].fail_delete.add("0011_work/2026-09")
    ms["dropbox"].fail_list = True
    out = D.cleanup_mirrors(DAY, False, mirrors=ms)
    assert exit_code(out) != 0 and out.detail["deleted"] == 3 and out.detail["failed"] == 3
    cfg = copy.deepcopy(CFG)
    cfg["retention"]["max_months_per_run"] = 1
    out = D.cleanup_mirrors(DAY, False, mirrors=seeded(), config=cfg)
    assert out.reasons == ("gc_limit_exceeded",) and out.detail["deleted"] == 0


def test_r2_mirror():
    blobs = MemoryBlobs()
    m = R2Mirror(blobs, CFG)
    d = "0011_work/2026-09/2026-09-01/"
    m.put(d, "a.csv", b"1", "text/csv")
    m.put(d, "a.csv", b"2", "text/csv")
    m.put(d, "b.csv", b"3", "text/csv")
    key = "011_work/2026-09/2026-09-01/a.csv"
    assert blobs.data[key] == b"2"
    blobs.fail_delete.add(key)
    out = D.cleanup_mirrors(DAY, False, targets=["r2"], mirrors={"r2": m})
    assert out.failed and out.detail["failed"] == 1
    blobs.fail_delete.clear()
    assert D.cleanup_mirrors(DAY, False, targets=["r2"], mirrors={"r2": m}).detail["deleted"] == 1
    assert not blobs.data


# ---- dropbox

def dropbox(handler):
    def h(c):
        return json_response(200, {"access_token": "t"}) if c.url == X.TOKEN_URL else handler(c)
    http = FakeHttp(h)
    env = {"DROPBOX_APP_KEY": "k", "DROPBOX_APP_SECRET": "s", "DROPBOX_REFRESH_TOKEN": "r"}
    return X.DropboxMirror.from_env(env, CFG, http=http, sleep=lambda s: None), http


def conflict(summary):
    return json_response(409, {"error_summary": summary})


def test_dropbox_upload():
    seq = [Response(429), Response(503), json_response(200, {})]
    m, http = dropbox(lambda c: seq.pop(0))
    m.put("0011_work/2027-01/2027-01-13/", CSV, b"a", "text/csv")
    arg = json.loads(http.calls[-1].headers["Dropbox-API-Arg"])
    assert arg == {"path": f"/011_work/2027-01/2027-01-13/{CSV}", "mode": "overwrite"} and not seq


def test_dropbox_cleanup_pagination_and_errors():  # F64
    def folder(n):
        return {".tag": "folder", "name": n}

    def h(c):
        if c.url == X.LIST_URL:
            if c.json["path"] == "/0012_paid":
                return conflict("path/not_found/..")
            return json_response(200, {"entries": [folder("2026-08"), folder("misc")], "has_more": True,
                                       "cursor": "c"})
        if c.url == X.CONTINUE_URL:
            return json_response(200, {"entries": [folder("2026-09"), folder("2026-07")], "has_more": False})
        return {"/011_work/2026-07": conflict("path_lookup/not_found/.."),
                "/011_work/2026-08": json_response(200, {}),
                "/011_work/2026-09": conflict("path_write/no_write_permission/..")}[c.json["path"]]

    m, _ = dropbox(h)
    out = D.cleanup_mirrors(DAY, False, targets=["dropbox"], mirrors={"dropbox": m})
    assert (out.detail["targeted"], out.detail["deleted"], out.detail["failed"]) == (3, 2, 1)
    assert exit_code(out) != 0


# ---- drive

class FakeDrive:
    def __init__(self, page=100):
        self.items: dict[str, dict] = {}
        self.page, self.n, self.lose = page, 0, 0
        self.trash_status = 200

    def add(self, parent, name, mime="text/csv", data=b"", can_trash=True):
        self.n += 1
        fid = f"f{self.n}"
        self.items[fid] = {"id": fid, "parent": parent, "name": name, "mime": mime, "data": data,
                           "modifiedTime": f"2027-01-01T00:00:{self.n:02d}Z", "trashed": False,
                           "capabilities": {"canTrash": can_trash}}
        return fid

    def live(self, name):
        return [i for i in self.items.values() if i["name"] == name and not i["trashed"]]

    def _done(self, fid):
        if self.lose:
            self.lose -= 1
            raise TransportError("lost")
        return json_response(200, {"id": fid, "md5Checksum": hashlib.md5(self.items[fid]["data"]).hexdigest()})

    def __call__(self, c):
        if c.url == G.TOKEN_URL:
            return json_response(200, {"access_token": "t"})
        if c.method == "GET":
            q = c.params["q"]
            parent = re.match(r"'([^']+)'", q).group(1)
            want_folder = "mimeType =" in q
            name = re.search(r"name = '([^']+)'", q)
            rows = [i for i in self.items.values() if i["parent"] == parent and not i["trashed"]
                    and (i["mime"] == G.FOLDER) == want_folder and (not name or i["name"] == name.group(1))]
            start = int(c.params.get("pageToken", 0))
            body = {"files": [{k: v for k, v in i.items() if k != "data"} for i in rows[start:start + self.page]]}
            if start + self.page < len(rows):
                body["nextPageToken"] = str(start + self.page)
            return json_response(200, body)
        fid = c.url.rsplit("/", 1)[-1]
        if c.url == G.FILES_URL:
            return self._done(self.add(c.json["parents"][0], c.json["name"], G.FOLDER))
        if c.url == G.UPLOAD_URL:
            parts = c.data.split(b"\r\n\r\n")
            meta = json.loads(parts[1].split(b"\r\n")[0])
            data = parts[2].rsplit(b"\r\n--", 1)[0]
            return self._done(self.add(meta["parents"][0], meta["name"], meta["mimeType"], data))
        if c.url.startswith(G.UPLOAD_URL):
            self.items[fid]["data"] = c.data
            return self._done(fid)
        if self.trash_status != 200:
            return json_response(self.trash_status, {})
        self.items[fid]["trashed"] = c.json["trashed"]
        return json_response(200, {"id": fid})


GENV = {"GDRIVE_OAUTH_CLIENT_ID": "i", "GDRIVE_OAUTH_CLIENT_SECRET": "s", "GDRIVE_OAUTH_REFRESH_TOKEN": "r",
        "GDRIVE_FOLDER_ID_WORK": "work", "GDRIVE_FOLDER_ID_PAID": "paid"}
DIR = "0011_work/2027-01/2027-01-13/"


def gdrive(fake):
    return G.DriveMirror.from_env(GENV, CFG, http=FakeHttp(fake), sleep=lambda s: None)


def test_drive_requires_folder_ids():  # F103
    for k in ("GDRIVE_FOLDER_ID_WORK", "GDRIVE_FOLDER_ID_PAID"):
        with pytest.raises(MirrorError, match=k):
            G.DriveMirror.from_env({**GENV, k: ""}, CFG)


def test_drive_replaces_in_place():
    fake = FakeDrive()
    m = gdrive(fake)
    m.put(DIR, CSV, b"v1", "text/csv")
    fid = fake.live(CSV)[0]["id"]
    gdrive(fake).put(DIR, CSV, b"v2", "text/csv")
    assert [(i["id"], i["data"]) for i in fake.live(CSV)] == [(fid, b"v2")]
    newer = fake.add(fake.items[fid]["parent"], CSV, data=b"dup")
    m.put(DIR, CSV, b"v3", "text/csv")
    assert [(i["id"], i["data"]) for i in fake.live(CSV)] == [(newer, b"v3")]


def test_drive_lost_response_does_not_duplicate():
    fake = FakeDrive()
    fake.lose = 1
    m = gdrive(fake)
    m.put(DIR, CSV, b"v1", "text/csv")
    fake.lose = 1
    m.put(DIR, "other.csv", b"v1", "text/csv")
    assert len(fake.live("2027-01")) == 1 and len(fake.live("other.csv")) == 1


def test_drive_cleanup():  # F63
    fake = FakeDrive(page=1)
    for mo in ("2026-07", "2026-08", "2026-12"):
        fake.add("work", mo, G.FOLDER)
    locked = fake.add("paid", "2026-02", G.FOLDER, can_trash=False)
    out = D.cleanup_mirrors(DAY, False, targets=["drive"], mirrors={"drive": gdrive(fake)})
    assert (out.detail["targeted"], out.detail["deleted"], out.detail["failed"]) == (3, 2, 1)
    assert exit_code(out) != 0 and not fake.items[locked]["trashed"] and fake.live("2026-12")

    fake = FakeDrive()
    fake.add("work", "2026-07", G.FOLDER)
    fake.trash_status = 403
    out = D.cleanup_mirrors(DAY, False, targets=["drive"], mirrors={"drive": gdrive(fake)})
    assert exit_code(out) != 0


def test_drive_auth_failure():
    m = gdrive(lambda c: json_response(400, {}))
    with pytest.raises(HttpError):
        m.put(DIR, CSV, b"a", "text/csv")
