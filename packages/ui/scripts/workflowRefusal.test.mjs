// Starting a workflow run that's refused shows the refusal as a sentence, not as "Workflow request failed".
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { plainRefusal } from "../src/lib/refusal.ts";

const api = readFileSync(new URL("../src/lib/api.ts", import.meta.url), "utf8");
const start = api.indexOf("export async function* runWorkflow(");
const run = api.slice(start, api.indexOf("const reader = response.body?.getReader();", start));

test("a 403 or 409 refusal shows as its sentence", () => {
  assert.match(run, /if \(response\.status === 403 \|\| response\.status === 409\) \{\s*const refusal = plainRefusal\(text, ""\);\s*if \(refusal\) throw new Error\(refusal\);/);
  assert.ok(run.indexOf("plainRefusal(") < run.indexOf("Workflow request failed"));
});

test("both shapes of a 409 are read", () => {
  const suspended = "This workflow is paused while its creator is suspended.";
  assert.equal(plainRefusal(JSON.stringify({ detail: suspended }), ""), suspended);
  assert.equal(plainRefusal(JSON.stringify({ detail: { code: "paused", message: "Paused until you resume." } }), ""), "Paused until you resume.");
});

test("anything without a sentence stays a request failure", () => {
  assert.equal(plainRefusal(JSON.stringify({ detail: { code: "paused" } }), ""), "");
  assert.equal(plainRefusal("not json", ""), "");
});
