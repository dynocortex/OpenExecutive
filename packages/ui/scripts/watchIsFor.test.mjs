import assert from "node:assert/strict";
import test from "node:test";
import { isForGoals, isForPeople } from "../src/lib/watchIsFor.ts";

test("a watch tells an active teammate, never a contact, demo, suspended or archived person, or the owner", () => {
  const people = [
    { id: 1, full_name: "Pat Owner", kind: "team", is_principal: true },
    { id: 2, full_name: "Zoe Ray", kind: "team", role: "Sales" },
    { id: 3, full_name: "Ann Lee", kind: "team" },
    { id: 4, full_name: "Dee Demo", kind: "team", demo: true },
    { id: 5, full_name: "Sue Off", kind: "team", suspended: true },
    { id: 6, full_name: "Arch Ived", kind: "team", archived: true },
    { id: 7, full_name: "Con Tact", kind: "contact" },
  ];
  assert.deepEqual(isForPeople(people), [
    { id: 3, label: "Ann Lee" },
    { id: 2, label: "Zoe Ray · Sales" },
  ]);
});

test("a watch serves an open goal, or the done one it serves now", () => {
  const goals = [
    { id: 1, key_result: "Win 20 customers", status: "on_track" },
    { id: 2, key_result: "Close the audit", status: "done" },
    { id: null, key_result: "Unsaved", status: "on_track" },
    { id: 3, key_result: "Cut churn", status: "at_risk" },
  ];
  assert.deepEqual(isForGoals(goals, null).map((g) => g.id), [3, 1]);
  assert.deepEqual(isForGoals(goals, 2).map((g) => g.id), [2, 3, 1]);
});
