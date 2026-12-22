// Light mode: a pale text colour (50 to 400) on a light tint can't be read,
// so on these screens every one needs a darker shade beside its `dark:` one.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const FILES = [
  "../src/components/executive/PausedBanner.tsx",
  "../src/components/askoe/AskOEPanel.tsx",
  "../src/app/audit/page.tsx",
];

for (const file of FILES) {
  const text = readFileSync(new URL(file, import.meta.url), "utf8");

  test(`${file}: no pale text colour is used in both modes`, () => {
    const pale = text.match(/(?<![\w:-])(?:hover:)?text-[a-z]+-(?:50|[1-4]00)\b/g) ?? [];
    assert.deepEqual(pale, []);
  });

  test(`${file}: each dark-mode pale shade has a light-mode shade before it`, () => {
    for (const m of text.matchAll(/dark:((?:hover:)?)text-([a-z]+)-(?:50|[1-4]00)\b/g)) {
      const before = text.slice(Math.max(0, m.index - 40), m.index);
      assert.match(before, new RegExp(`${m[1]}text-${m[2]}-[6-9]00(?:/\\d+)? $`), `${m[0]} in ${file}`);
    }
  });
}
