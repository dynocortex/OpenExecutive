import assert from "node:assert/strict";
import test from "node:test";

import { shownUserText } from "../src/lib/handoffText.ts";

test("a hand-off's note for the Executive, with the card's id, isn't shown", () => {
  const seed =
    "Tell me about this proposal:\n\nRenew the Northwind contract\n\n" +
    '[Discuss mode — alert_id=74] This proposal is NOT YET approved. ... call ack_alert(alert_id=74, status="ack").';
  const shown = shownUserText(seed);
  assert.equal(shown, "Tell me about this proposal:\n\nRenew the Northwind contract");
  assert.doesNotMatch(shown, /alert_id|74|Discuss mode/);
});

test("a message with no hand-off note is shown as written", () => {
  for (const text of ["Approve card 74", "Why did sales drop?\n\nAsk about [brackets] too", ""]) {
    assert.equal(shownUserText(text), text);
  }
});
