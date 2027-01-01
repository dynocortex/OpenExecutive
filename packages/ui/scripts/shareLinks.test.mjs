import assert from "node:assert/strict";
import test from "node:test";
import { UNKNOWN_SHARER, shareLinkRows } from "../src/lib/shareLinks.ts";

const links = [
  { id: "alert:1", shared_by: 1, created_at: "2026-12-01T10:00:00Z" },
  { id: "alert:2", shared_by: 2, created_at: "2026-12-03T10:00:00Z" },
  { id: "run:abc", shared_by: 9, created_at: null },
];

test("rows are newest first, titled where the owner can open the document", () => {
  const rows = shareLinkRows(links, new Map([["alert:1", "Board memo"]]), new Map([[2, "Dana Ruiz"]]), 1);
  assert.deepEqual(
    rows.map((r) => [r.id, r.title, r.sharedBy]),
    [
      ["alert:2", null, "Dana Ruiz"],
      ["alert:1", "Board memo", "You"],
      ["run:abc", null, UNKNOWN_SHARER],
    ],
  );
});

test("a document the owner can't open keeps its row, so it can be stopped", () => {
  const [row] = shareLinkRows([links[1]], new Map(), new Map());
  assert.equal(row.id, "alert:2");
  assert.equal(row.title, null);
});

test("the Documents page shows Share links to the owner only, and the nav drops Documents for a demo person", async () => {
  const { readFileSync } = await import("node:fs");
  const read = (path) => readFileSync(new URL(`../src/${path}`, import.meta.url), "utf8");
  const page = read("app/artifacts/page.tsx");
  assert.match(page, /isPrincipal === true && \(\s*<Link\s+href="\/artifacts\/links"/);
  assert.match(page, /if \(isDemo === true\) router\.replace\("\/"\)/);
  assert.match(read("app/artifacts/[id]/page.tsx"), /if \(isDemo === true\) router\.replace\("\/"\)/);
  assert.match(read("app/artifacts/links/page.tsx"), /stopSharingArtifact/);
  // Archive, Restore and Delete follow the server's can_change on both pages.
  assert.match(page, /item\.can_change/);
  assert.match(read("app/artifacts/[id]/page.tsx"), /art\.can_change && \(/);
});
