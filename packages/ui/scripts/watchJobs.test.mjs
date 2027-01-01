import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import {
  REREAD_DELAYS_MS,
  RUN_NOW_FALLBACK,
  RUN_NOW_REFUSALS,
  canRunNow,
  lastRunLine,
  runNowRefusal,
  runSettled,
} from "../src/lib/watchJobs.ts";

const JOB = { id: "collections", title: "Collections", enabled: true, runs_at: "07:00", card_cap_day: 5, last_run: null };
const ON = { master_switch: true, jobs: [JOB] };
const RUN = { day: "2026-11-16", slot: "", status: "done", cards: 2, error: "" };

test("every code the run-now route answers has its own words", () => {
  for (const code of [
    "job_off", "paused", "held", "already_running", "run_now_cap",
    "unknown_job", "run_now_unavailable", "not_yours", "no_principal",
  ]) {
    assert.equal(runNowRefusal(code, "Acme"), RUN_NOW_REFUSALS[code].replace("{product}", "Acme"), code);
  }
  assert.match(runNowRefusal("job_off", "Acme"), /Turn the job on first/);
  assert.match(runNowRefusal("already_running", "Acme"), /running now/);
  assert.match(runNowRefusal("run_now_cap", "Acme"), /3 times today/);
  assert.match(runNowRefusal("paused", "Acme"), /^Acme is paused/);
});

test("an unknown, missing or inherited code gets the fixed fallback, never the server's text", () => {
  for (const code of ["<b>Acme Ltd</b> isn't yours", "", null, undefined, 42, "toString", "__proto__"]) {
    assert.equal(runNowRefusal(code, "Acme"), RUN_NOW_FALLBACK, String(code));
  }
});

test("a run on request reads as such, with its time, never as a schedule slot", () => {
  assert.equal(lastRunLine({ ...RUN, slot: "now@14:05:09" }), "Last run 2026-11-16, run on request at 14:05: done, 2 notices.");
  assert.equal(lastRunLine({ ...RUN, run_now: true }), "Last run 2026-11-16, run on request: done, 2 notices.");
  assert.doesNotMatch(lastRunLine({ ...RUN, slot: "now@14:05:09" }), /now@|at now/);
});

test("a run says its cards to approve and its notices apart", () => {
  assert.equal(lastRunLine({ ...RUN, cards: 1, draft_cards: 5 }), "Last run 2026-11-16: done, 5 cards to approve, 1 notice.");
  assert.equal(lastRunLine({ ...RUN, cards: 0, draft_cards: 1 }), "Last run 2026-11-16: done, 1 card to approve.");
  assert.equal(lastRunLine({ ...RUN, cards: 0, draft_cards: 0 }), "Last run 2026-11-16: done, nothing new.");
});

test("a scheduled run names its slot, and a once-a-day run its day", () => {
  assert.equal(lastRunLine({ ...RUN, slot: "09:00", cards: 1 }), "Last run 2026-11-16 at 09:00: done, 1 notice.");
  assert.equal(lastRunLine(RUN), "Last run 2026-11-16: done, 2 notices.");
  assert.equal(lastRunLine(null), "Hasn't run yet.");
  assert.equal(lastRunLine({ ...RUN, status: "running" }), "Running now (started 2026-11-16).");
});

test("a failed run's reason comes from a known code, else plain 'it failed'", () => {
  assert.equal(lastRunLine({ ...RUN, status: "failed", error: "read_timeout" }), "Last run 2026-11-16: didn't finish, ERPNext didn't answer in time.");
  const odd = lastRunLine({ ...RUN, status: "failed", error: "Customer 'Acme' not found" });
  assert.equal(odd, "Last run 2026-11-16: didn't finish, it failed.");
  assert.equal(lastRunLine({ ...RUN, status: "failed", error: "constructor" }), "Last run 2026-11-16: didn't finish, it failed.");
  assert.equal(lastRunLine({ ...RUN, status: "capped", error: "cost_cap_job" }), "Last run 2026-11-16: stopped at a spend limit.");
});

test("the button is offered only for a job that's on, not running, under the master switch", () => {
  assert.equal(canRunNow(ON, JOB), true);
  assert.equal(canRunNow({ ...ON, master_switch: false }, JOB), false);
  assert.equal(canRunNow(ON, { ...JOB, enabled: false }), false);
  assert.equal(canRunNow(ON, { ...JOB, last_run: { ...RUN, status: "running" } }), false);
});

test("the re-reads after a start are few and bounded", () => {
  assert.ok(REREAD_DELAYS_MS.length <= 5);
  for (let i = 1; i < REREAD_DELAYS_MS.length; i++) assert.ok(REREAD_DELAYS_MS[i] > REREAD_DELAYS_MS[i - 1]);
});

test("the re-reads stop once a new finished run shows", () => {
  assert.equal(runSettled(null, null), false);
  assert.equal(runSettled(null, { ...RUN, status: "running" }), false);
  assert.equal(runSettled(null, RUN), true);
  assert.equal(runSettled(RUN, RUN), false);
  assert.equal(runSettled({ ...RUN, slot: "09:00" }, { ...RUN, run_now: true }), true);
});

test("a missing slot reads as a once-a-day run, never a crash", () => {
  assert.equal(lastRunLine({ ...RUN, slot: null }), "Last run 2026-11-16: done, 2 notices.");
});

test("a failed run names ERPNext in the install's own words", () => {
  const failed = { ...RUN, status: "failed", error: "read_refused" };
  // A standalone install keeps the name, as the API's notices do.
  assert.equal(lastRunLine(failed), "Last run 2026-11-16: didn't finish, ERPNext refused a read.");
  assert.equal(
    lastRunLine({ ...failed, error: "read_timeout" }, "the ERP"),
    "Last run 2026-11-16: didn't finish, the ERP didn't answer in time.",
  );
  assert.equal(
    lastRunLine({ ...failed, error: "erpnext_not_connected" }, "the ERP"),
    "Last run 2026-11-16: didn't finish, the ERP isn't connected.",
  );
  assert.doesNotMatch(lastRunLine({ ...failed, error: "read_failed" }, "the ERP"), /\{erp\}/);
});

// ── Setting a job up (PUT /watch/jobs/{id}) ───────────────────────────────

import {
  SAVE_FALLBACK,
  SAVE_REFUSALS,
  bankAccountList,
  canSetUp,
  formFor,
  hasBankAccounts,
  hasCompany,
  reviewerChoices,
  saveRefusal,
  updateFor,
} from "../src/lib/watchJobs.ts";

const MATCHING = {
  ...JOB,
  id: "bank_matching",
  title: "Bank matching",
  enabled: false,
  settings: { company: "Acme Ltd", bank_accounts: ["Main - ACME"], amount_cap_day: 50000 },
  default_settings: { company: "", bank_accounts: [], amount_cap_day: 50000 },
  reviewer_person_id: 7,
};

test("the form starts from the job as it stands", () => {
  assert.deepEqual(formFor(MATCHING), {
    enabled: false, company: "Acme Ltd", bankAccounts: "Main - ACME", reviewerId: 7,
  });
  assert.equal(formFor({ ...MATCHING, reviewer_person_id: null }).reviewerId, null);
  assert.ok(hasCompany(MATCHING) && hasBankAccounts(MATCHING));
  const rules = { ...JOB, settings: { company: "" }, default_settings: { company: "" } };
  assert.ok(hasCompany(rules) && !hasBankAccounts(rules));
});

test("an older backend without settings offers no setup", () => {
  assert.equal(canSetUp(JOB), false);
  assert.equal(canSetUp(MATCHING), true);
});

test("a save carries exactly the job's keys, other settings as they are", () => {
  const sent = updateFor(MATCHING, {
    enabled: true, company: "  Acme GmbH ", bankAccounts: "Main - ACME\n\n  Savings - ACME \nMain - ACME", reviewerId: 9,
  });
  assert.deepEqual(sent, {
    enabled: true,
    settings: { company: "Acme GmbH", bank_accounts: ["Main - ACME", "Savings - ACME"], amount_cap_day: 50000 },
    reviewer_person_id: 9,
  });
  // A key missing from the job's current settings is sent at its default.
  const partial = { ...MATCHING, settings: { company: "X" } };
  assert.deepEqual(Object.keys(updateFor(partial, formFor(partial)).settings).sort(),
    ["amount_cap_day", "bank_accounts", "company"]);
  // An inherited key name never leaks in.
  assert.equal(Object.hasOwn(updateFor(MATCHING, formFor(MATCHING)).settings, "toString"), false);
});

test("only turning a job off sends nothing else, so the server always takes it", () => {
  const on = { ...MATCHING, enabled: true };
  assert.deepEqual(updateFor(on, { ...formFor(on), enabled: false }), { enabled: false });
  // Stray spaces and blank lines in the form are no change.
  assert.deepEqual(
    updateFor(on, { ...formFor(on), enabled: false, company: " Acme Ltd ", bankAccounts: "Main - ACME\n\n" }),
    { enabled: false },
  );
  // Anything else changed with it is sent, never dropped.
  for (const change of [{ company: "Acme GmbH" }, { bankAccounts: "Savings - ACME" }, { reviewerId: null }]) {
    const sent = updateFor(on, { ...formFor(on), enabled: false, ...change });
    assert.deepEqual(Object.keys(sent).sort(), ["enabled", "reviewer_person_id", "settings"], JSON.stringify(change));
  }
  // A job that stays on, or was off already, is sent whole.
  assert.ok(updateFor(on, formFor(on)).settings);
  assert.ok(updateFor(MATCHING, formFor(MATCHING)).settings);
});

test("bank accounts are one per line, trimmed, each once", () => {
  assert.deepEqual(bankAccountList(" A \r\nB\n\nA\n "), ["A", "B"]);
  assert.deepEqual(bankAccountList(""), []);
});

test("a reviewer is an active teammate, never the account owner or a demo account", () => {
  const people = [
    { id: 1, full_name: "Pat Owner", kind: "team", is_principal: true },
    { id: 2, full_name: "Zoe Ray", kind: "team", role: "Controller" },
    { id: 3, full_name: "Ann Lee", kind: "team" },
    { id: 4, full_name: "Dee Demo", kind: "team", demo: true },
    { id: 5, full_name: "Sue Off", kind: "team", suspended: true },
    { id: 6, full_name: "Arch Ived", kind: "team", archived: true },
    { id: 8, full_name: "Con Tact", kind: "contact" },
  ];
  assert.deepEqual(reviewerChoices(people), [
    { id: 3, full_name: "Ann Lee", role: undefined },
    { id: 2, full_name: "Zoe Ray", role: "Controller" },
  ]);
});

test("a refused save: our words by code, the API's own for a bad setting or reviewer", () => {
  for (const code of Object.keys(SAVE_REFUSALS)) assert.equal(saveRefusal(code, "ignored"), SAVE_REFUSALS[code]);
  assert.equal(saveRefusal("bad_reviewer", " A demo account can't review a job. "), "A demo account can't review a job.");
  assert.equal(saveRefusal("bad_settings", "Setting company isn't of its type or is out of bounds."),
    "Setting company isn't of its type or is out of bounds.");
  assert.equal(saveRefusal("bad_settings", "x".repeat(500)).length, 300);
  for (const [code, message] of [["bad_settings", ""], ["bad_reviewer", 42], ["oops", "server text"], ["", ""],
    [null, "x"], ["toString", "x"], ["__proto__", "x"]]) {
    assert.equal(saveRefusal(code, message), SAVE_FALLBACK, String(code));
  }
});

test("saving while the server's switch is off says so", () => {
  assert.equal(
    saveRefusal("master_off", "Watch jobs are turned off on this server."),
    "Watch jobs are off on this server. You can turn a job off, but not change anything else.",
  );
});

test("every code the save route can refuse with has a line of its own", () => {
  const route = readFileSync(
    new URL("../../core/openexecutive/api/routes/watch_jobs.py", import.meta.url),
    "utf8",
  );
  const codes = new Set([...route.matchAll(/_refuse\(\s*\d{3},\s*"(\w+)"/g)].map((m) => m[1]));
  codes.delete("run_now_unavailable"); // the run-now route's
  assert.ok(codes.has("master_off") && codes.has("bad_reviewer"), "the route's refusals were found");
  for (const code of codes) assert.notEqual(saveRefusal(code, "the API's words"), SAVE_FALLBACK, code);
});

test("a run woken by a change names ERPNext in the install's own words", () => {
  const woken = { ...RUN, woken: true };
  // A standalone install keeps the name.
  assert.equal(lastRunLine(woken), "Last run 2026-11-16, after a change in ERPNext: done, 2 notices.");
  assert.equal(lastRunLine(woken, "the ERP"), "Last run 2026-11-16, after a change in the ERP: done, 2 notices.");
  assert.equal(
    lastRunLine({ ...RUN, slot: "notice@abc" }, "the ERP"),
    "Last run 2026-11-16, after a change in the ERP: done, 2 notices.",
  );
});
