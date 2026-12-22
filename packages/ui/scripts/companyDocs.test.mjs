import assert from "node:assert/strict";
import test from "node:test";
import {
  filterDocs,
  formatInterval,
  formatSize,
  mergeDocs,
  recordLabel,
  recordSearchText,
} from "../src/lib/companyDocs.ts";

const upload = (filename, secs, domain = "general") => ({
  filename,
  size_bytes: 2048,
  modified_at: secs,
  domain,
});
const synced = (id, name, synced_at, modified_at = null, indexed = true) => ({
  id,
  name,
  url: `https://docs.google.com/d/${id}`,
  synced_at,
  modified_at,
  indexed,
});

test("uploads, Drive files and Notion pages merge into one list, newest first", () => {
  const rows = mergeDocs(
    [upload("plan.pdf", Date.parse("2026-09-01T00:00:00Z") / 1000)],
    [synced("d1", "Budget", "2026-09-30T10:00:00Z", "2026-09-29T00:00:00Z")],
    [synced("n1", "OKRs", "2026-09-15T00:00:00Z")],
  );
  assert.deepEqual(
    rows.map((r) => [r.source, r.name]),
    [
      ["drive", "Budget"],
      ["notion", "OKRs"],
      ["upload", "plan.pdf"],
    ],
  );
  assert.equal(rows[0].editedAt, "2026-09-29T00:00:00Z");
  assert.equal(rows[2].sizeBytes, 2048);
});

test("the catch-all domain is not shown as a tag; a real one is", () => {
  const rows = mergeDocs([upload("a.md", 1), upload("b.md", 2, "finance")], [], []);
  assert.deepEqual(
    rows.map((r) => [r.name, r.domain]),
    [
      ["b.md", "finance"],
      ["a.md", null],
    ],
  );
});

test("rows without dates sort by name and unreadable files stay listed", () => {
  const rows = mergeDocs([], [synced("d2", "Zeta", null, null, false), synced("d1", "Alpha", null)], []);
  assert.deepEqual(rows.map((r) => r.name), ["Alpha", "Zeta"]);
  assert.equal(rows[1].indexed, false);
});

test("an unreadable synced file carries the sync's reason; a readable one never does", () => {
  const rows = mergeDocs(
    [],
    [
      { ...synced("d1", "Scan", null, null, false), unreadable_reason: "OCR is turned off" },
      { ...synced("d2", "Notes", null), unreadable_reason: "stale" },
    ],
    [synced("n1", "Page", null, null, false)],
  );
  const by = Object.fromEntries(rows.map((r) => [r.name, r.unreadableReason]));
  assert.deepEqual(by, { Scan: "OCR is turned off", Notes: null, Page: null });
});

test("filter by source and by name", () => {
  const rows = mergeDocs([upload("Board deck.pdf", 1)], [synced("d1", "Budget", null)], []);
  assert.deepEqual(filterDocs(rows, "drive", "").map((r) => r.name), ["Budget"]);
  assert.deepEqual(filterDocs(rows, "all", "board").map((r) => r.name), ["Board deck.pdf"]);
});

test("sizes and intervals read naturally", () => {
  assert.equal(formatSize(512), "512 B");
  assert.equal(formatSize(2048), "2.0 KB");
  assert.equal(formatSize(3 * 1024 * 1024), "3.0 MB");
  assert.equal(formatInterval(60), "every hour");
  assert.equal(formatInterval(120), "every 2 hours");
  assert.equal(formatInterval(15), "every 15 min");
});

test("an upload linked to an ERP record carries its record and whether the viewer may change it", () => {
  const record = { doctype: "Customer", name: "Metro Transit Works", company: "", tagged_at: "2026-11-30T14:02:11Z" };
  const [linked, plain] = mergeDocs(
    [
      { ...upload("metro-supply.pdf", 2000), record, may_tag: true },
      upload("plan.pdf", 1000),
    ],
    [],
    [],
  );
  assert.deepEqual(linked.record, record);
  assert.equal(linked.mayTag, true);
  assert.equal(plain.record, null);
  assert.equal(plain.mayTag, false);
  assert.equal(recordLabel(record), "Linked to Customer Metro Transit Works");
  assert.equal(
    recordLabel({ ...record, doctype: "Sales Order", name: "SO-0001", company: "Acme" }),
    "Linked to Sales Order SO-0001 (Acme)",
  );
  assert.equal(recordLabel(null), null);
});

test("a standing rule the viewer may not delete has no Delete; an older API's list keeps it", () => {
  const [rule, plain, synced_] = mergeDocs(
    [
      { ...upload("who-owns-what.md", 3000), standing: true, may_delete: false },
      upload("plan.pdf", 2000),
    ],
    [synced("d1", "Budget", "1970-01-01T00:00:01Z")],
    [],
  );
  assert.equal(rule.standing, true);
  assert.equal(rule.mayDelete, false);
  assert.equal(plain.mayDelete, true);
  assert.equal(synced_.mayDelete, false);
});

test("the record search drops the ERP's wildcards and blank text", () => {
  assert.equal(recordSearchText("  Metro  "), "Metro");
  assert.equal(recordSearchText("Met%ro_"), "Metro");
  assert.equal(recordSearchText("a\\b"), "ab");
  assert.equal(recordSearchText(" %_ "), null);
  assert.equal(recordSearchText("x".repeat(80))?.length, 60);
});

test("drops count only on the panel's own DOM, not a side panel portal", async () => {
  const { dropLandsOnPanel, dragLeavesPanel } = await import("../src/lib/companyDocs.ts");
  const child = { id: "row" };
  const portal = { id: "viewer" };
  const panel = { contains: (n) => n === child };
  assert.equal(dropLandsOnPanel(panel, child), true);
  assert.equal(dropLandsOnPanel(panel, portal), false);
  assert.equal(dropLandsOnPanel(panel, null), false);
  // Crossing into a child keeps the highlight; leaving the panel clears it.
  assert.equal(dragLeavesPanel(panel, child), false);
  assert.equal(dragLeavesPanel(panel, portal), true);
  assert.equal(dragLeavesPanel(panel, null), true);
});

test("one upload batch at a time", async () => {
  const { acceptsDrop } = await import("../src/lib/companyDocs.ts");
  assert.equal(acceptsDrop(false, 2), true);
  assert.equal(acceptsDrop(true, 2), false);
  assert.equal(acceptsDrop(false, 0), false);
});

test("the big drop box shows only with no documents and no upload running", async () => {
  const { showEmptyDropBox } = await import("../src/lib/companyDocs.ts");
  assert.equal(showEmptyDropBox({ loaded: true, count: 0, uploading: false }), true);
  assert.equal(showEmptyDropBox({ loaded: true, count: 0, uploading: true }), false);
  assert.equal(showEmptyDropBox({ loaded: true, count: 3, uploading: false }), false);
  assert.equal(showEmptyDropBox({ loaded: false, count: 0, uploading: false }), false);
  assert.equal(showEmptyDropBox({ loaded: true, count: 0, uploading: false, canAdd: false }), false);
});
