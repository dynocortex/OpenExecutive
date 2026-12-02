// A watch notice's rows for its own reader on Home: Dismiss, then
// "Dismissed · Reopen" (lib/noticeRows.ts, components/briefing/NoticeRows.tsx).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  DISMISS_LABEL,
  DISMISS_TITLE,
  DISMISSED_LABEL,
  REOPEN_LABEL,
  ROW_GONE,
  rowOutcome,
  withLocal,
} from "../src/lib/noticeRows.ts";
import { cardActionFor } from "../src/lib/cardActions.ts";

const read = (path) => readFileSync(new URL(path, import.meta.url), "utf8");

test("a dismiss or reopen's status: done, gone, out of date or failed", () => {
  assert.equal(rowOutcome(200), "done");
  assert.equal(rowOutcome(404), "gone");
  assert.equal(rowOutcome(409), "refresh");
  for (const status of [400, 401, 403, 500, 0]) assert.equal(rowOutcome(status), "error");
});

test("a row dismissed or reopened here shows so until the next load, and nothing else changes", () => {
  const rows = [
    { row: "a".repeat(64), label: "Purchase Order PO-1", shown: true, dismissed: false },
    { row: "b".repeat(64), label: "Purchase Order PO-2", shown: false, dismissed: true },
  ];
  assert.deepEqual(withLocal(rows, {}), rows);
  const after = withLocal(rows, { ["a".repeat(64)]: true, ["b".repeat(64)]: false });
  assert.deepEqual(after.map((r) => r.dismissed), [true, false]);
  // Still listed, in the same order: nothing is removed on the client.
  assert.deepEqual(after.map((r) => r.label), ["Purchase Order PO-1", "Purchase Order PO-2"]);
  assert.equal(rows[0].dismissed, false);
});

test("the copy is plain, and a 404 names nobody", () => {
  assert.equal(DISMISS_LABEL, "Dismiss");
  assert.equal(DISMISS_TITLE, "Don't remind me about this one");
  assert.equal(`${DISMISSED_LABEL} · ${REOPEN_LABEL}`, "Dismissed · Reopen");
  assert.doesNotMatch(ROW_GONE, /notice|alert|404|reader|someone/i);
});

test("the calls go through the backend proxy, never as a card's approval", () => {
  const api = read("../src/lib/api.ts");
  assert.match(api, /fetch\(`\$\{API_BASE\}\/alerts\/\$\{alertId\}\/rows\/\$\{encodeURIComponent\(row\)\}\/dismiss`, \{ method: "POST" \}\)/);
  assert.match(api, /fetch\(`\$\{API_BASE\}\/alerts\/\$\{alertId\}\/rows\/\$\{encodeURIComponent\(row\)\}\/reopen`, \{ method: "POST" \}\)/);
  assert.equal(cardActionFor("POST", `/api/backend/alerts/7/rows/${"a".repeat(64)}/dismiss`), null);
});

test("Home's card lists the rows only when the payload has them", () => {
  const card = read("../src/components/briefing/ProposalCard.tsx");
  assert.match(card, /proposal\.rows && proposal\.rows\.length > 0 && \(\s*<NoticeRows alertId=\{proposal\.alert_id\} rows=\{proposal\.rows\}/);
  const rows = read("../src/components/briefing/NoticeRows.tsx");
  // A 409 reloads the card; a 404 says the neutral line.
  assert.match(rows, /outcome === "refresh"\) onChanged\?\.\(\)/);
  assert.match(rows, /outcome === "gone"\) setNote\(ROW_GONE\)/);
  const home = read("../src/components/Briefing.tsx");
  assert.equal((home.match(/onRowsChanged=\{refreshToday\}/g) ?? []).length, 2);
});
