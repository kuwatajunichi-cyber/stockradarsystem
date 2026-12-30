"""実行経路の結合テスト用の環境。本物のモジュールに Fake の入出力をつなぐ。"""
from __future__ import annotations

import contextlib
import io
import json
import zipfile
from datetime import date, datetime, time, timezone
from functools import lru_cache

from stockradar.core import calendar, interrupt
from stockradar.core.codec import gz, read_csv, sha256
from stockradar.engine import api as engine
from stockradar.events import api as events
from stockradar.events.fake import FakeSource
from stockradar.events.model import make_event
from stockradar.ops import dist
from stockradar.ops.github import FakeGitHub
from stockradar.ops.http import FakeHttp, json_response
from stockradar.ops.mirror import FakeMirror, enabled_targets
from stockradar.ops.notify import Notifier, NotifyResult
from stockradar.pipeline import cli
from stockradar.pipeline.context import Deps
from stockradar.pipeline.migrate import FakeLegacy
from stockradar.pipeline.releases import FakeReleases
from stockradar.prices import api as prices
from stockradar.selection import api as selection
from stockradar.selection.bundle import FILES, member_csv
from stockradar.selection.delisted_seed import seed_rows
from stockradar.store.api import MetricSet
from stockradar.store.fake import FakeStore
from tests.fixtures.adr006.engine import synth

CODES = ["6001", "6002", "6003", "6004"]
SPIKE = "6001"
END = date(2027, 1, 8)
BUILT = date(2026, 12, 29)
D0, D1, D2 = date(2026, 12, 30), date(2027, 1, 4), date(2027, 1, 5)
SET = MetricSet(synth.SET_ID, "test", synth.V11, "active")
DELISTED_URL = "https://www.jpx.co.jp/listing/stocks/delisted/index.html"


@lru_cache(maxsize=1)
def market() -> dict:
    n = 420
    data = {}
    for i, c in enumerate(CODES):
        df = synth.bars(i, n, END)
        if c == SPIKE:
            for d in (D0, D1, D2):
                df.loc[str(d), "Volume"] = df["Volume"].median() * 40
        data[c] = df
    topix = synth.bars(900, n, END)
    for s in ("1475.T", "1306.T", "1308.T", "1348.T"):
        data[s] = topix.copy()
    data["^N225"] = synth.bars(901, n, END)
    return data


def provider(now: date = D1, **kw) -> prices.FakeProvider:
    return prices.FakeProvider.from_raw(market(), now=now, **kw)


@lru_cache(maxsize=1)
def stores() -> tuple[bytes, bytes]:
    p = provider(BUILT)
    a = prices.build_initial(CODES, p, now=at(BUILT))
    b = prices.update_index(None, BUILT, p, now=at(BUILT))
    assert not a.outcome.failed, a.outcome
    assert not b.outcome.failed, b.outcome
    return a.store.to_bytes(), b.store.to_bytes()


def members(codes=CODES) -> dict[str, bytes]:
    return {FILES["core"]: member_csv({c: f"会社{c}" for c in codes}),
            FILES["ipo"]: member_csv({"7001": "新規"}), FILES["illiquid"]: member_csv({"7002": "閑散"})}


def at(day: date, hour: int = 8) -> datetime:
    return datetime.combine(day, time(hour), timezone.utc)


def add_monthly(store, slot: str, codes=CODES):
    return store.put("monthly", slot, selection.pack_monthly(members(codes), {}))


def add_patch(store, day: date, reasons=("ok",)):
    m = store.list("monthly", end=f"{day:%Y-%m}")[-1]
    return store.put("universe_daily", day.isoformat(), gz(members()[FILES["core"]]),
                     meta={"monthly_slot": m.slot, "monthly_id": m.id, "reasons": list(reasons), "removed": []})


def fake_render(csv: bytes, day: date) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(zipfile.ZipInfo("a", (2026, 1, 1, 0, 0, 0)), csv)
    return buf.getvalue()


def event(day: date, code: str = SPIKE):
    return make_event(code, "tdnet", datetime.combine(day, time(10)), "業績予想の修正に関するお知らせ",
                      f"https://www.release.tdnet.info/inbs/1401{day:%Y%m%d}000001.pdf",
                      has_xbrl=False, has_update_history=False)


def delisted_page(rows=(("2026/12/01", "9999"),), year=2026):
    body = "".join(f"<tr><td>{d}</td><td>社</td><td>{c}</td><td>プライム</td><td>理由</td></tr>" for d, c in rows)
    head = "".join(f"<th>{h}</th>" for h in ("上場廃止日", "銘柄名", "コード", "市場区分", "上場廃止理由"))
    return selection.FakeFetcher({DELISTED_URL: (
        f'<select class="backnumber"><option value="index.html" selected>{year}年</option></select>'
        f"<table><tr>{head}</tr>{body}</table>")})


def delisted_site(extra=()):
    """同梱の一覧と矛盾しない、2026・2027 年の上場廃止一覧。"""
    rows = [*seed_rows(), (date(2026, 8, 3), "9998"), *extra]
    base = DELISTED_URL.rsplit("/", 1)[0] + "/"
    files = {2027: "index.html", 2026: "archives-01.html"}
    head = "".join(f"<th>{h}</th>" for h in ("上場廃止日", "銘柄名", "コード", "市場区分", "上場廃止理由"))
    pages = {}
    for year, name in files.items():
        opts = "".join(f'<option value="{n}"{" selected" if y == year else ""}>{y}年</option>'
                       for y, n in files.items())
        body = "".join(f"<tr><td>{d:%Y/%m/%d}</td><td>社</td><td>{c}</td><td>プライム</td><td>理由</td></tr>"
                       for d, c in rows if min(d.year, 2027) == year)
        pages[base + name] = f'<select class="backnumber">{opts}</select><table><tr>{head}</tr>{body}</table>'
    return selection.FakeFetcher(pages)


class World:
    def __init__(self, day: date = D1, store=None, seed: bool = True):
        self.now = at(day)
        self.store = store or FakeStore(SET, self.now)
        if seed:
            p, i = stores()
            self.store.put("price_store", "current", p)
            self.store.put("index_store", "current", i)
            add_monthly(self.store, "2026-12")
            add_monthly(self.store, "2027-01")
            for d in calendar.sessions(D0, END):
                add_patch(self.store, d)
        self.mirrors = {t: FakeMirror() for t in enabled_targets()}
        self.tdnet = FakeSource("tdnet", [event(D0)])
        self.kabutan = FakeSource("kabutan")
        self.deps = Deps(store=self.store, prices=prices, engine=engine, events=events, selection=selection,
                         provider=provider(day), distribute=self.distribute, render=fake_render,
                         now=lambda: self.now, sources=[self.tdnet, self.kabutan], headroom=lambda: 10**10,
                         run_key="t-1", delisted_fetcher=delisted_site())
        self.runs = 1

    def distribute(self, store, obj, files, day):
        return dist.distribute(store, obj, files, day, mirrors=self.mirrors)

    def go(self, day: date, hour: int = 8) -> Deps:
        """時計を進め、新しい実行にする。"""
        self.now = at(day, hour)
        self.deps.provider.now = day
        return self.again()

    def again(self) -> Deps:
        self.runs += 1
        self.deps.run_key = f"t-{self.runs}"
        self.deps.cache = {}
        return self.deps

    def shared_writes(self) -> list[str]:
        return [w for w in self.store.writes if not w.startswith("run_artifact:")]

    def frame(self, day: date):
        return read_csv(self.store.read(self.store.get("daily_input", day.isoformat())))

    def gen(self, day: date, profile: str):
        return self.store.generation(SET.id, day, profile)


ENV = {k: "x" for k in ("R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET", "R2_ACCOUNT_ID", "DROPBOX_APP_KEY",
                        "DROPBOX_APP_SECRET", "DROPBOX_REFRESH_TOKEN", "GDRIVE_OAUTH_CLIENT_ID",
                        "GDRIVE_OAUTH_CLIENT_SECRET", "GDRIVE_OAUTH_REFRESH_TOKEN", "GDRIVE_FOLDER_ID_WORK",
                        "GDRIVE_FOLDER_ID_PAID", "SUPABASE_PUBLISHABLE_KEY")}
ENV["SUPABASE_URL"] = "https://example.supabase.co"


class Pings(Notifier):
    def __init__(self):
        super().__init__(env={})
        self.sent: list[str] = []

    def send(self, pings, body="", rid=None):
        self.sent += [f"{p.check}:{p.signal}" for p in pings]
        return NotifyResult(sent=list(pings))


def ops_kw(w: World) -> dict:
    gh = FakeGitHub(workflows={"regenerate.yml": "active", "derived_backfill.yml": "active"})
    return {"github": gh, "http": FakeHttp(lambda c: json_response(200, {"disable_signup": True})),
            "mirrors": w.mirrors}


class Cli:
    """GitHub Actions 上の実行を模して CLI を呼ぶ。"""

    def __init__(self, w: World, tmp, **job_kw):
        self.w = w
        self.pings, self.legacy, self.releases = Pings(), FakeLegacy(), FakeReleases()
        self.env = {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_REF": "refs/heads/main",
                    "RUNNER_TEMP": str(tmp), "GITHUB_STEP_SUMMARY": str(tmp / "summary")}
        self.job_kw = job_kw
        self.timer, self.ctl = interrupt.ManualTimer(), None

    def _build(self, store, *, run_key, price_attempt=None):
        d = self.w.again()
        d.run_key, d.price_attempt = run_key, price_attempt
        return d

    def next_run(self) -> "Cli":
        self.env["GITHUB_RUN_ID"] = str(int(self.env["GITHUB_RUN_ID"]) + 1)
        return self

    def _controller(self):
        self.ctl = interrupt.Controller(self.timer, signals=False)
        return self.ctl

    def __call__(self, *argv: str) -> tuple[int, dict]:
        rt = cli.Runtime(open_store=lambda: self.w.store, build=self._build, legacy=lambda s: self.legacy, releases=lambda: self.releases,
                         now=lambda: self.w.now, env=self.env, notifier=self.pings, check_env=ENV,
                         job_kw=self.job_kw, controller=self._controller)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(list(argv), rt)
        text = buf.getvalue().strip()
        return code, json.loads(text.splitlines()[-1]) if text else {}


# ---- 旧構成のデータ

A, B = date(2026, 12, 28), date(2026, 12, 29)


def legacy_csv(day, codes=CODES):
    return ("date,code,name\n" + "".join(f"{day},{c},会社{c}\n" for c in codes)).encode()


def legacy_source():
    src = FakeLegacy()
    keys = {"monthly_snapshots_schema_version": 1}
    for part, name in FILES.items():
        k = f"monthly/t/{name}"
        src.blobs[k] = members()[name]
        keys[part] = {"object_key": k, "sha256": sha256(src.blobs[k])}
    src.blobs["monthly/t/manifest.json"] = json.dumps({"monthly_tag": "monthly-20261201-1"}).encode()
    keys["manifest"] = {"object_key": "monthly/t/manifest.json"}
    src.tables["monthly_snapshots"] = [{"id": "m1", "monthly_tag": "monthly-20261201-1", "status": "committed",
                                        "snapshot_date": "2026-12-01", "committed_at_utc": "x", "object_keys": keys}]
    src.blobs["published/b.csv"] = legacy_csv(B)
    src.tables["publish_status"] = [{"run_date": str(B), "status": "committed", "logical_kind": "indicators_csv",
                                     "object_key": "published/b.csv", "sha256": sha256(src.blobs["published/b.csv"])}]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for c in CODES:
            z.writestr(f"{c}.csv", market()[c].loc[:str(B)].rename_axis("Date").to_csv())
    k = "cache/ohlc-store-zip-v2/objects/sha256=a.zip"
    src.blobs[k], src.stamps[k] = buf.getvalue(), "2026-12-29T07:00:00+00:00"
    src.tables["cache_pointers"] = [{"cache_key": "ohlc-store-zip-v2", "object_key": k}]
    return src


def releases(tmp):
    d = tmp / "rel" / "daily-202612"
    d.mkdir(parents=True)
    (d / f"indicators_event_enriched_{A:%Y%m%d}.csv").write_bytes(legacy_csv(A))
    (d / "indicators_20260401.csv").write_bytes(b"too old")
    m = tmp / "rel" / "monthly-20260601-5"
    m.mkdir()
    for n, b in members().items():
        (m / n).write_bytes(b)
    return tmp / "rel"
