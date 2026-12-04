import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  actionsOutcome,
  AUTO_RETURN_MS,
  HOST_RETURN_MS,
  BACK_TO_LIST,
  DECIDED_HEADING,
  PROPOSAL_SUMMARY,
  returnsOnItsOwn,
  visibleCardNumber,
} from "../src/lib/cardDecided.ts";

const SRC = join(dirname(fileURLToPath(import.meta.url)), "..", "src");

test("a decided card is headed by its outcome", () => {
  assert.equal(DECIDED_HEADING.approved, "Approved");
  assert.equal(DECIDED_HEADING.declined, "Declined");
  assert.equal(DECIDED_HEADING.failed, "Couldn't approve");
  assert.equal(PROPOSAL_SUMMARY, "What was proposed");
  assert.equal(BACK_TO_LIST, "Back to everything waiting for you");
});

test("a success goes back to the list on its own, a failure stays", () => {
  assert.equal(returnsOnItsOwn("approved"), true);
  assert.equal(returnsOnItsOwn("declined"), true);
  assert.equal(returnsOnItsOwn("failed"), false);
  assert.equal(returnsOnItsOwn(null), false);
  assert.equal(returnsOnItsOwn(undefined), false);
  // Long enough to read the outcome, short enough not to wait on it.
  assert.ok(AUTO_RETURN_MS >= 1500 && AUTO_RETURN_MS <= 3000);
});

test("an action card is approved unless something didn't happen", () => {
  assert.equal(actionsOutcome(["done", "skipped"]), "approved");
  assert.equal(actionsOutcome(["done", "waiting"]), "approved");
  assert.equal(actionsOutcome(["done", "failed"]), "failed");
});

test("a card number in text a person reads is found", () => {
  for (const text of ["Approve card #74", "Card 74", "card no. 74", "#74 is waiting", "Decision 12 was approved", "cards #3"]) {
    assert.notEqual(visibleCardNumber(text), null, text);
  }
  for (const text of [
    "Match bank line ACC-BTN-2026-06024 with ACC-PAY-2026-30221",
    "3 cards are waiting",
    "Invoice ACC-SINV-2026-00012 #section",
    "Card",
    "Approved",
  ]) {
    assert.equal(visibleCardNumber(text), null, text);
  }
});

function sources(dir) {
  const out = [];
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) out.push(...sources(path));
    else if (/\.(tsx|ts)$/.test(name)) out.push(path);
  }
  return out;
}

// Text a person reads that would carry a card's number: "Card ${id}",
// "card #${...}", "#${decisionId}". A card is named by what it is about; its
// id may sit only in a URL, a key or a hidden attribute.
const RENDERED_CARD_NUMBER = /(?:\b(?:card|alert|request)\s*#?\s*|(?<!person\s)#)\$\{\s*(?:[\w.?]*\b(?:id|alertId|alert_id|decision_id|decisionId|instance_id)\b)|\balert #\{/i;

test("no card's number is rendered in the UI's own text", () => {
  const hits = [];
  for (const path of sources(SRC)) {
    const lines = readFileSync(path, "utf8").split(/\r?\n/);
    lines.forEach((line, i) => {
      // URLs and paths carry ids; text doesn't.
      if (/\b(?:href|src|key|fetch|router\.push|\/cards\/|\/decisions\/|\/alerts\/|`\/)/.test(line)) return;
      if (RENDERED_CARD_NUMBER.test(line)) hits.push(`${relative(SRC, path)}:${i + 1}: ${line.trim()}`);
    });
  }
  assert.deepEqual(hits, []);
});

test("both card pages go back on success only, never to a host on their own", () => {
  for (const page of ["app/cards/[id]/page.tsx", "app/cards/alert/[id]/page.tsx"]) {
    const text = readFileSync(join(SRC, page), "utf8");
    assert.match(text, /useCardPageReturn\(/, page);
    assert.doesNotMatch(text, /router\.push\("\/"\)/, page);
    assert.doesNotMatch(text, /usePageCrumb\([^)]*Card \$\{/, page);
  }
  const hook = readFileSync(join(SRC, "components/cards/Decided.tsx"), "utf8");
  const body = hook.slice(hook.indexOf("export function useCardPageReturn"));
  assert.match(body, /returnsOnItsOwn\(decided\)/);
  // The way back to a host's page is offered, never followed on its own.
  assert.match(body, /\|\| back\) return;/);
  assert.match(body, /router\.push\("\/"\)/);
  assert.match(body, /AUTO_RETURN_MS/);
  // In a frame: told once, after the pause, to exactly the origin that sent init.
  assert.match(body, /postMessage\(cardDecidedMessage\(outcome\), hostOrigin\)/);
  assert.match(body, /HOST_RETURN_MS/);
  // The only message it sends, so no second call can go to "*".
  assert.equal(body.split("postMessage(").length - 1, 1);
  assert.doesNotMatch(body, /postMessage\([\s\S]*?,\s*["'`]\*["'`]\s*\)/);
});

test("the host is told after the outcome has been seen, sooner than the page's own return", () => {
  assert.ok(HOST_RETURN_MS >= 1000 && HOST_RETURN_MS <= AUTO_RETURN_MS);
});
