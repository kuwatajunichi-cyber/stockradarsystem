import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import { decodeBundle } from "../ui/lib/bundle-codec.js";
import { columnChoice, toggleColumn, visibleColumns } from "../ui/lib/columns.js";
import {
  EVENT_NOT_COLLECTED_TEXT, EVENT_UNAVAILABLE_TEXT, UNKNOWN_MATERIAL_TEXT,
  countRejectedLinks, coverageNote, eventNewsItems, eventNote, eventStatus, marketNote,
} from "../ui/lib/events.js";
import { EMBED_SANDBOX, embedOrigins, externalLinkHtml, linkTarget, safeUrl, setEmbedSrc, setExternalHref } from "../ui/lib/links.js";

const fixture = (p) => JSON.parse(fs.readFileSync(new URL(`../../../tests/fixtures/adr006/${p}`, import.meta.url), "utf8"));

test("bundle codec matches the Python fixture", () => {
  for (const name of ["bundle_codec.json", "web/bundle.json"]) {
    const { plain, encoded } = fixture(name);
    assert.deepEqual(decodeBundle(encoded), plain);
    assert.equal(decodeBundle(plain), plain);
  }
  assert.throws(() => decodeBundle({ encoding: "v9" }), /unsupported/);
});

test("link policy follows the shared cases", () => {
  const { accept, reject } = fixture("web/link_cases.json");
  for (const u of accept) assert.equal(safeUrl(u), u);
  for (const u of [...reject, null, 1, {}]) assert.equal(safeUrl(u), null, String(u));
  assert.equal(safeUrl("  https://kabutan.jp/ "), "https://kabutan.jp/");
});

test("links are embedded or opened per host", () => {
  assert.equal(linkTarget("https://kabutan.jp/stock/").mode, "embed");
  assert.equal(linkTarget("https://kabutan.jp/a.PDF").mode, "new_tab");
  assert.equal(linkTarget("https://minkabu.jp/stock/1").mode, "new_tab");
  assert.ok(embedOrigins().includes("https://kabutan.jp"));
  assert.equal(externalLinkHtml("javascript:alert(1)", "x"), "");
  assert.equal(externalLinkHtml('https://kabutan.jp/?a="b"&c', "x", "k"),
    '<a class="k" href="https://kabutan.jp/?a=&quot;b&quot;&amp;c" target="_blank" rel="noopener">x</a>');
  const a = {};
  assert.equal(setExternalHref(a, "http://kabutan.jp/"), null);
  assert.deepEqual(a, { href: "#", target: "_blank", rel: "noopener" });
  const attrs = { sandbox: EMBED_SANDBOX };
  const f = { setAttribute: (k, v) => { attrs[k] = v; }, removeAttribute: (k) => { delete attrs[k]; } };
  assert.equal(setEmbedSrc(f, "https://minkabu.jp/"), false);
  assert.equal(f.src, undefined);
  assert.equal(setEmbedSrc(f, "https://kabutan.jp/"), true);
  assert.equal(f.src, "https://kabutan.jp/");
  assert.equal(attrs.sandbox, undefined);
});

test("event_status wins and legacy rows fall back to text", () => {
  const news = [{ title: "見出し", url: "https://kabutan.jp/n" }];
  assert.equal(eventStatus({ event_news_bundle: news }), "found");
  assert.equal(eventStatus({ event_news_bundle: [{ title: UNKNOWN_MATERIAL_TEXT }] }), "none");
  assert.equal(eventStatus({ event_news_1_title: UNKNOWN_MATERIAL_TEXT }), "none");
  assert.equal(eventStatus({}), "not_target");
  assert.equal(eventStatus({ event_status: "unavailable", event_news_bundle: news }), "unavailable");
  assert.equal(eventStatus({ event_status: "bogus", event_news_bundle: news }), "found");
  assert.equal(eventNote({ event_status: "none" }), UNKNOWN_MATERIAL_TEXT);
  assert.equal(eventNote({ event_status: "unavailable" }), EVENT_UNAVAILABLE_TEXT);
  assert.equal(eventNote({ event_status: "not_collected", research_prompt_block: "{}" }), EVENT_NOT_COLLECTED_TEXT);
  assert.equal(eventNote({ event_status: "not_collected" }), "");
  assert.deepEqual(eventNewsItems({ event_status: "not_target", event_news_bundle: news }), []);
  const row = { event_status: "found", event_news_bundle: [...news, { title: "x", url: "javascript:1" }], link_yahoo: "http://x" };
  assert.deepEqual(eventNewsItems(row).map((i) => i.url), ["https://kabutan.jp/n", null]);
  assert.equal(countRejectedLinks([row]), 2);
});

test("market and coverage notes", () => {
  assert.equal(marketNote(null), "");
  assert.equal(marketNote({ ratio: 0.1, surge: false, note: null }), "");
  assert.equal(marketNote({ ratio: 0.2, surge: true, note: "注記" }), "注記");
  assert.match(marketNote({ ratio: 0.23, surge: true, note: null }), /23%/);
  const cov = (sources) => ({ sources, lookback_days: 20, cutoff: "15:30" });
  assert.equal(coverageNote(null, []), "");
  assert.equal(coverageNote(cov({}), []), "");
  assert.equal(coverageNote(cov({ tdnet: "complete", kabutan: "disabled" })), "");
  for (const s of ["partial", "truncated", "blocked", "failed", "???"]) assert.match(coverageNote(cov({ tdnet: s })), /TDnet/);
  assert.match(coverageNote(cov({ tdnet: "disabled" })), /収集されていません/);
  assert.match(coverageNote(cov({}), [{ event_status: "unavailable" }]), /取得できませんでした/);
  assert.match(coverageNote(null, [{ event_status: "not_collected" }]), /収集されていません/);
  assert.match(coverageNote(cov({ tdnet: "disabled" }), [{ event_status: "found" }, { event_status: "not_collected" }]), /一部の銘柄/);
});

test("column choice survives days without that column", () => {
  const all = () => true;
  assert.deepEqual(visibleColumns(columnChoice(null), ["a", "b"], all), ["a", "b"]);
  const c = toggleColumn(columnChoice({}), ["a", "b"], "x", true);
  assert.deepEqual(visibleColumns(c, ["a", "b"], (k) => k !== "x"), ["a", "b"]);
  const d = toggleColumn(c, ["a", "b"], "b", false);
  assert.deepEqual(visibleColumns(d, ["a", "b"], all), ["a", "x"]);
  assert.deepEqual(visibleColumns(d, ["a", "b", "new"], all), ["a", "x", "new"]);
  assert.deepEqual(columnChoice({ visibleKeys: d.keys, defaultKeysSnapshot: d.known }), d);
});
