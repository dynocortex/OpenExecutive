import assert from "node:assert/strict";
import test from "node:test";
import {
  dayLabel,
  isMeetingRef,
  meetingWhen,
  outsideLabel,
  preparePath,
  wallTime,
} from "../src/lib/meetingsToPrepare.ts";

test("a ref is the API's shape and nothing else", () => {
  assert.ok(isMeetingRef("AbCdEfGhIjKlMnOpQrSt-_"));
  assert.ok(!isMeetingRef("short"));
  assert.ok(!isMeetingRef("a/b+c==AAAAAAAAAAAA"));
  assert.ok(!isMeetingRef("x".repeat(33)));
  assert.equal(preparePath("AbCdEfGhIjKlMnOpQrSt-_"), "/briefing/prepare/AbCdEfGhIjKlMnOpQrSt-_");
});

test("times read as the company wrote them", () => {
  assert.equal(wallTime("2026-12-02T14:00:00+01:00"), "14:00");
  assert.equal(wallTime("2026-12-02T09:05:00Z"), "09:05");
  assert.equal(wallTime("junk"), "");
});

test("today and tomorrow are the company's days", () => {
  // 23:30 UTC on Dec 1 is already Dec 2 in Prague (+01:00).
  const now = new Date("2026-12-01T23:30:00Z");
  assert.equal(dayLabel("2026-12-02", "2026-12-02T10:00:00+01:00", now), "Today");
  assert.equal(dayLabel("2026-12-03", "2026-12-03T10:00:00+01:00", now), "Tomorrow");
  assert.equal(dayLabel("2026-12-05", "2026-12-05T10:00:00+01:00", now), "2026-12-05");
  assert.equal(dayLabel("2026-12-01", "2026-12-01T10:00:00-05:00", now), "Today");
});

test("a row's when and its count", () => {
  const now = new Date("2026-12-02T08:00:00Z");
  const item = { day: "2026-12-02", start: "2026-12-02T14:00:00+01:00", end: "2026-12-02T15:00:00+01:00" };
  assert.equal(meetingWhen(item, now), "Today, 14:00–15:00");
  assert.equal(outsideLabel(1), "1 person from outside the company");
  assert.equal(outsideLabel(3), "3 people from outside the company");
});
