import assert from "node:assert/strict";
import test from "node:test";
import { AUTO_PROCEED_BEFORE_ACTION, goesOnUnapprovedIntoAnAction, stepWarning } from "../src/lib/workflowGateWarnings.ts";
import { STEP_KIND_LABELS } from "../src/lib/workflowEditorWords.ts";

const gate = (extra = {}) => ({
  kind: "approval_gate", id: "ok", title: "OK", person_id: 1, question: "Go?", on_timeout: "auto_proceed", ...extra,
});
const action = { kind: "action", id: "do", title: "Do", goal: "Send it", tools: ["gmail__send"] };
const think = { kind: "specialist", id: "t", title: "Think", specialist: "cso", goal: "Look" };
const handOver = { kind: "synthesis", id: "s", title: "Hand over" };

test("a sign-off that goes on without the OK before a Do something step is flagged", () => {
  const steps = [think, gate(), action, handOver];
  assert.equal(goesOnUnapprovedIntoAnAction(steps, 1), true);
  assert.equal(stepWarning(steps, 1), AUTO_PROCEED_BEFORE_ACTION);
  assert.ok(AUTO_PROCEED_BEFORE_ACTION.includes(`the ${STEP_KIND_LABELS.action} step after it runs as if it had been approved`));
  assert.match(AUTO_PROCEED_BEFORE_ACTION, /Stop and flag it/);
});

test("a Do something step later on counts until a sign-off that holds the run", () => {
  assert.equal(goesOnUnapprovedIntoAnAction([gate(), think, action], 0), true);
  assert.equal(goesOnUnapprovedIntoAnAction([gate(), think, gate(), action], 0), true);
  assert.equal(goesOnUnapprovedIntoAnAction([gate(), gate({ expected_reply_shape: "free_text", on_timeout: "escalate" }), action], 0), true);
  assert.equal(goesOnUnapprovedIntoAnAction([gate(), think, gate({ on_timeout: "escalate" }), action], 0), false);
  assert.equal(goesOnUnapprovedIntoAnAction([gate(), think, gate({ on_timeout: "fail" }), action], 0), false);
  assert.equal(goesOnUnapprovedIntoAnAction([gate(), think, handOver], 0), false);
});

test("approve/reject is the default reply shape", () => {
  assert.equal(goesOnUnapprovedIntoAnAction([gate({ expected_reply_shape: "approve_reject" }), action], 0), true);
});

test("nothing is flagged for any other timeout, step order or reply shape", () => {
  assert.equal(goesOnUnapprovedIntoAnAction([gate({ on_timeout: "escalate" }), action], 0), false);
  assert.equal(goesOnUnapprovedIntoAnAction([gate({ on_timeout: "fail" }), action], 0), false);
  assert.equal(goesOnUnapprovedIntoAnAction([gate({ on_timeout: undefined }), action], 0), false);
  assert.equal(goesOnUnapprovedIntoAnAction([gate(), handOver], 0), false);
  assert.equal(goesOnUnapprovedIntoAnAction([gate()], 0), false);
  assert.equal(goesOnUnapprovedIntoAnAction([gate({ expected_reply_shape: "free_text" }), action], 0), false);
  assert.equal(goesOnUnapprovedIntoAnAction([action, gate()], 0), false);
  assert.equal(stepWarning([think, action], 5), "");
});
