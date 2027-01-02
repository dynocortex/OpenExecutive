// A made draft's "Open in ERPNext" (lib/erpnextLinks.ts): in a host's frame,
// a document on the host's own origin opens in its desk; anything else stays
// a new-tab link.
import assert from "node:assert/strict";
import test from "node:test";
import { openMessage } from "../src/lib/embed.ts";
import { erpnextDeskRoot, erpnextLink, erpnextRecordHref } from "../src/lib/erpnextLinks.ts";

const HOST = "http://erp.dynocortex.localhost:8088";
const DOC = `${HOST}/app/material-request/MAT-MR-2026-00012`;

test("in a frame, the host's own document is opened by the host", () => {
  const link = erpnextLink(DOC, HOST);
  assert.deepEqual(link, { kind: "host", route: "/app/material-request/MAT-MR-2026-00012" });
  // What the card sends the host instead of navigating.
  assert.deepEqual(openMessage(link), {
    protocol: "oe-embed/v1",
    type: "open",
    kind: "host",
    route: "/app/material-request/MAT-MR-2026-00012",
  });
  assert.deepEqual(erpnextLink(`${HOST}/desk/todo/abc?x=1`, HOST), { kind: "host", route: "/desk/todo/abc?x=1" });
});

test("another origin, or outside a frame, stays a new-tab link", () => {
  for (const [href, origin] of [
    [DOC, null],
    [DOC, "https://erp.example.com"],
    [DOC.replace("http:", "https:"), HOST],
    [DOC.replace(":8088", ":8089"), HOST],
    ["https://evil.example/app/x", HOST],
  ]) {
    assert.deepEqual(erpnextLink(href, origin), { kind: "tab", href });
  }
});

test("only a desk route is sent; the host refuses anything else", () => {
  for (const path of ["/", "/login", "/api/method/frappe.auth.get_logged_user", "/files/x.pdf", "/desk//x"]) {
    const href = `${HOST}${path}`;
    assert.equal(erpnextLink(href, HOST).kind, "tab", path);
  }
  assert.equal(erpnextLink(`http://user:pw@erp.dynocortex.localhost:8088/app/x`, HOST).kind, "tab");
  assert.equal(erpnextLink("not a url", HOST).kind, "tab");
});

const ROOT = "https://erp.example.com/desk";

test("the desk's address comes from the configuration, or there is none", () => {
  const one = ["https://erp.example.com"];
  const two = [...one, "https://other.example.com"];
  assert.equal(erpnextDeskRoot(null, one), ROOT);
  assert.equal(erpnextDeskRoot("https://erp.example.com/desk/assistant", two), ROOT);
  assert.equal(erpnextDeskRoot("https://erp.example.com/app/assistant", two), "https://erp.example.com/app");
  // Which of two is ERPNext isn't said; nothing configured names none.
  assert.equal(erpnextDeskRoot(null, two), null);
  assert.equal(erpnextDeskRoot(null, []), null);
  assert.equal(erpnextRecordHref(null, { doctype: "Asset", name: "A-1" }), null);
});

test("a record opens its own form, its name always one part of the path", () => {
  const href = (doctype, name) => erpnextRecordHref(ROOT, { doctype, name });
  assert.equal(href("Asset", "ACC-ASS-2027-00011"), `${ROOT}/asset/ACC-ASS-2027-00011`);
  assert.equal(href("Repost Item Valuation", "abc"), `${ROOT}/repost-item-valuation/abc`);
  for (const name of [
    "A/B", "A?x=1", "A#top", "50% off", "a..b", "a\\b", "https://other.example.com/x", "//other.example.com",
    "javascript:alert(1)", '"><b>', "Caf\u00e9 & S\u00f8n",
  ]) {
    const url = new URL(href("Item", name));
    assert.equal(url.origin, "https://erp.example.com", name);
    assert.equal(url.search + url.hash, "", name);
    const parts = url.pathname.split("/");
    assert.deepEqual(parts.slice(0, 3), ["", "desk", "item"], name);
    assert.equal(parts.length, 4, name);
    assert.equal(decodeURIComponent(parts[3]), name);
  }
});

test("a record that makes no plain address stays text", () => {
  for (const name of ["", " ", " A", ".", "..", "../x", "a/../../api", "a\\..\\b", "\ud800", "x".repeat(141), 7, null]) {
    assert.equal(erpnextRecordHref(ROOT, { doctype: "Item", name }), null, JSON.stringify(name));
  }
  for (const doctype of ["", "..", "Item/x", "Item?x", "Item#", "https://x", "Item ", "It\u00e9m", "x".repeat(141), null]) {
    assert.equal(erpnextRecordHref(ROOT, { doctype, name: "A" }), null, JSON.stringify(doctype));
  }
  for (const record of [null, undefined, "Item A", 3]) assert.equal(erpnextRecordHref(ROOT, record), null);
});

test("in a frame, the host opens the record; a name its desk route can't carry gets a tab", () => {
  const root = `${HOST}/desk`;
  const opens = (name) => erpnextLink(erpnextRecordHref(root, { doctype: "Asset", name }), HOST).kind;
  assert.equal(opens("ACC-ASS-2027-00011"), "host");
  assert.equal(opens("My asset"), "host");
  for (const name of ["A/B", "a..b", "a\\b"]) assert.equal(opens(name), "tab", name);
});
