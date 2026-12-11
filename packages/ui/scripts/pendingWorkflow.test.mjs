// A switched-off workflow's page (components/jobs/PendingWorkflowReview.tsx)
// offers "Turn on" only to whom the server lets switch it: its creator or the
// account owner (`can_change` from GET /workflows/custom/{name}).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const SOURCE = readFileSync(new URL("../src/components/jobs/PendingWorkflowReview.tsx", import.meta.url), "utf8");

test("Turn on is offered only when the caller can change the workflow", () => {
  // Missing or false hides it: the page never offers what the server refuses.
  assert.match(SOURCE, /const canChange = definition\.can_change === true;/);
  assert.match(SOURCE, /\{\.\.\.\(canChange \? \{ pending: \{ onActivated \} \} : \{ readOnly: true \}\)\}/);
  assert.equal(SOURCE.match(/pending=\{/g), null);
});

test("anyone else is told who can turn it on, as the account owner", () => {
  assert.match(SOURCE, /Only the person who created it or the account owner can turn it on\./);
  assert.doesNotMatch(SOURCE, /principal can turn/);
});
