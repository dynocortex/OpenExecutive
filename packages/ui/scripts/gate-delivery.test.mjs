import assert from "node:assert/strict";
import test from "node:test";
import { gateDeliveryLine, gateReached } from "../src/lib/gateDelivery.ts";

// The paused-for-sign-off line (lib/gateDelivery), one per delivery state.
const STATES = ["sent", "self", "alerted", "suppressed", "failed", undefined, null];

test("only sent and self count as asked", () => {
  assert.deepEqual(STATES.filter(gateReached), ["sent", "self"]);
});

test("every state reads as words: no state code, no shouting, the name first", () => {
  for (const state of STATES) {
    const line = gateDeliveryLine(state, "Edda Vantrell");
    assert.match(line, /Edda Vantrell/, String(state));
    assert.doesNotMatch(line, /\((alerted|suppressed|failed|unknown|self|sent|null|undefined)\)|\bNOT\b/, `${state}: ${line}`);
  }
});

test("an alert says where the question is", () => {
  assert.equal(
    gateDeliveryLine("alerted", "Edda Vantrell"),
    "Edda Vantrell couldn't be reached in a chat app, so the question is on their Home as an alert.",
  );
});

test("a held-back question names every reason the guard holds one", () => {
  const line = gateDeliveryLine("suppressed", "Edda Vantrell");
  for (const reason of ["on leave", "outside their hours", "same message", "too many messages"]) {
    assert.ok(line.includes(reason), reason);
  }
});

test("a fallback name starts the sentence in capitals", () => {
  assert.match(gateDeliveryLine("failed", "someone on your team"), /^Someone on your team hasn't been asked/);
  assert.equal(gateDeliveryLine("sent", "someone on your team"), "Sent to someone on your team, waiting on their reply.");
});
