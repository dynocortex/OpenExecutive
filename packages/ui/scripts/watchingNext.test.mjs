import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { nextLabel, watchingLine } from "../src/lib/watchingNext.ts";

const now = new Date(2026, 10, 10, 15, 0); // Tue Nov 10, 3 pm local

test("says when it acts next in plain words", () => {
  assert.equal(nextLabel(new Date(2026, 10, 10, 17, 30).toISOString(), now), "today at 5:30 pm");
  assert.equal(nextLabel(new Date(2026, 10, 11, 9, 0).toISOString(), now), "tomorrow at 9 am");
  assert.equal(nextLabel(new Date(2026, 10, 13, 9, 0).toISOString(), now), "on Friday at 9 am");
  assert.equal(nextLabel(new Date(2026, 10, 30, 9, 0).toISOString(), now), "on Nov 30");
  assert.equal(nextLabel(new Date(2026, 10, 10, 14, 0).toISOString(), now), "soon");
  assert.equal(nextLabel(null, now), "");
  assert.equal(nextLabel("nope", now), "");
});

test("the line joins what it does with when", () => {
  const at = new Date(2026, 10, 11, 9, 0).toISOString();
  assert.equal(watchingLine({ detail: "I follow up with Priya Nair", at }, now), "I follow up with Priya Nair tomorrow at 9 am");
  assert.equal(watchingLine({ detail: "Standing job", at: null }, now), "Standing job");
});

test("Home shows Watching next under Done for you", () => {
  // The guide's Today page describes it there, with Stop on each line.
  const home = readFileSync(new URL("../src/components/Briefing.tsx", import.meta.url), "utf8");
  assert.match(home, /import WatchingNext from "\.\/briefing\/WatchingNext";/);
  const done = home.indexOf("<DoneForYou");
  const watching = home.indexOf("<WatchingNext items={today?.watching ?? []} />");
  assert.ok(done > 0 && watching > done, "Watching next comes right after Done for you");
});

test("Home puts a card a teammate waits on first and says why a booking waited", () => {
  const home = readFileSync(new URL("../src/components/Briefing.tsx", import.meta.url), "utf8");
  assert.match(home, /const queue: QueueItem\[\] = waitedOnFirst<QueueItem>\(\[/);
  assert.match(home, /waited: Boolean\(p\.waiting_on\),/);
  assert.match(home, /waited: group\.some\(\(p\) => Boolean\(p\.waiting_on\)\),/);
  const card = readFileSync(new URL("../src/components/briefing/ProposalCard.tsx", import.meta.url), "utf8");
  assert.match(card, /\{`\$\{askerName\(proposal\.waiting_on\)\} asked`\}/);
  assert.match(card, /offered\.some\(\(a\) => a\.key === "approve"\) && proposal\.waiting_because/);
  assert.match(card, /Waiting because:<\/span> \{proposal\.waiting_because\}/);
});
