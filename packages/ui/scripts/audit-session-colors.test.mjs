// The audit session graph in light mode: a pale text colour on a box's light
// tint can't be read, so each one needs `dark:` and a darker shade beside it.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const page = readFileSync(
  new URL("../src/app/audit/session/[id]/page.tsx", import.meta.url),
  "utf8",
);

test("every kind's text colour has a dark shade for light mode", () => {
  const texts = [...page.matchAll(/^ {4}text: "([^"]+)"/gm)].map((m) => m[1]);
  assert.ok(texts.length >= 10, `only ${texts.length} kinds found`);
  for (const text of texts) {
    assert.match(text, /^text-(\w+)-[789]00 dark:text-\1-[23]00$/);
  }
});

test("no pale text colour is used in both modes", () => {
  const pale = page.match(/(?<![\w:-])text-[a-z]+-(?:50|[1-4]00)\b/g) ?? [];
  assert.deepEqual(pale, []);
});
