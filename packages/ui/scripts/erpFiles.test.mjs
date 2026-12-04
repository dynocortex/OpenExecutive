import assert from "node:assert/strict";
import test from "node:test";
import {
  FROM_ERP_FILES_NOTE,
  artifactErpFileLine,
  erpFileDownloadPath,
  erpFileKeptFor,
  erpFileReadOn,
  erpFileSubtitle,
  formatFileSize,
} from "../src/lib/erpFiles.ts";

const file = (over = {}) => ({
  id: "3f9c2a7e41b84d0c9e6a15b2d7f80c34",
  handle: "erp:3f9c2a7e41b84d0c9e6a15b2d7f80c34",
  name: "sales-invoice-lines-2025.csv",
  source_kind: "doctype",
  source_name: "Sales Invoice",
  grain: "one row per Sales Invoice Item",
  company: "Example Company",
  period_from: "2025-01-01",
  period_to: "2025-12-31",
  rows: 1342,
  bytes: 2_516_582,
  truncated: false,
  as_of: "2026-11-30T12:14:07-05:00",
  time_zone: "America/New_York",
  expires_at: "2026-12-07T17:14:07Z",
  created_at: "2026-11-30T17:14:09Z",
  ...over,
});

test("a file says what it holds in one line", () => {
  assert.equal(
    erpFileSubtitle(file()),
    "Sales Invoice · 1,342 rows · 2025-01-01 to 2025-12-31 · Example Company · 2.4 MB",
  );
  assert.equal(
    erpFileSubtitle(file({ rows: 1, truncated: true, period_from: null, company: null, bytes: 900 })),
    "Sales Invoice · 1 row, stopped at the limit · 900 bytes",
  );
});

test("it names the day it was read, as the ERP, never by the ERP's product name", () => {
  assert.equal(erpFileReadOn(file()), "Read from the ERP Nov 30, 2026");
  assert.equal(erpFileReadOn(file({ as_of: "not a date" })), "");
});

test("it names the day in the ERP's own time zone, never UTC's", () => {
  // 21:30 in New York on Nov 30 is already Dec 1 in UTC.
  const late = { as_of: "2026-11-30T21:30:00-05:00" };
  assert.equal(erpFileReadOn(file(late)), "Read from the ERP Nov 30, 2026");
  assert.equal(erpFileReadOn(file({ as_of: "2026-12-01T02:30:00Z" })), "Read from the ERP Nov 30, 2026");
  assert.equal(
    erpFileReadOn(file({ as_of: "2026-11-30T23:30:00Z", time_zone: "Asia/Tokyo" })),
    "Read from the ERP Dec 1, 2026",
  );
  // Without a zone this browser knows: the day as_of is written with.
  assert.equal(erpFileReadOn(file({ ...late, time_zone: null })), "Read from the ERP Nov 30, 2026");
  assert.equal(erpFileReadOn(file({ ...late, time_zone: "Not/A_Zone" })), "Read from the ERP Nov 30, 2026");
  for (const text of [erpFileReadOn(file()), erpFileSubtitle(file()), erpFileKeptFor(file())]) {
    assert.ok(!text.includes("ERPNext"), text);
  }
});

test("it counts down to its deletion, which use never moves", () => {
  const now = new Date("2026-12-01T17:14:07Z");
  assert.equal(erpFileKeptFor(file(), now), "Deleted in 6 days");
  assert.equal(erpFileKeptFor(file(), new Date("2026-12-06T17:14:06Z")), "Deleted in 1 day");
  assert.equal(erpFileKeptFor(file(), new Date("2026-12-07T10:00:00Z")), "Deleted within a day");
  // Under 24 hours left, even when that ends tomorrow.
  assert.equal(erpFileKeptFor(file(), new Date("2026-12-06T17:14:08Z")), "Deleted within a day");
  assert.equal(erpFileKeptFor(file(), new Date("2026-12-07T17:14:07Z")), "Deleted");
});

test("sizes and the download path", () => {
  assert.equal(formatFileSize(0), "0 bytes");
  assert.equal(formatFileSize(1), "1 byte");
  assert.equal(formatFileSize(12 * 1024), "12 KB");
  assert.equal(formatFileSize(-1), "");
  assert.equal(
    erpFileDownloadPath("3f9c2a7e41b84d0c9e6a15b2d7f80c34"),
    "/api/backend/erp-files/3f9c2a7e41b84d0c9e6a15b2d7f80c34/download",
  );
  assert.equal(erpFileDownloadPath("a/../b"), "/api/backend/erp-files/a%2F..%2Fb/download");
});

test("a document lists the ERP files it stands on, or that one expired", () => {
  assert.equal(
    artifactErpFileLine({
      handle: "erp:3f9c2a7e41b84d0c9e6a15b2d7f80c34", name: "sales-2025.csv",
      as_of: "2026-11-30T12:14:07-05:00", expires_at: "2026-12-07T17:14:07Z", expired: false,
    }),
    "sales-2025.csv · read from the ERP Nov 30, 2026",
  );
  assert.equal(artifactErpFileLine({ handle: "erp:00", expired: true }), "An ERP file that is no longer kept");
  assert.ok(!FROM_ERP_FILES_NOTE.includes("ERPNext"));
});
