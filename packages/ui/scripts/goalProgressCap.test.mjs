import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

test("the goal editor caps a teammate's progress where the API does", () => {
  const models = readFileSync(
    new URL("../../core/openexecutive/departments/models.py", import.meta.url),
    "utf8",
  );
  const api = models.match(/^TEAM_PROGRESS_MAX_CHARS = (\d+)$/m);
  assert.ok(api, "departments/models.py defines TEAM_PROGRESS_MAX_CHARS");
  const editor = readFileSync(new URL("../src/components/goals/GoalEditor.tsx", import.meta.url), "utf8");
  const ui = editor.match(/^const TEAM_PROGRESS_MAX_CHARS = (\d+);$/m);
  assert.ok(ui, "GoalEditor.tsx defines TEAM_PROGRESS_MAX_CHARS");
  assert.equal(ui[1], api[1]);
  assert.match(editor, /maxLength=\{progressOnly \? TEAM_PROGRESS_MAX_CHARS : undefined\}/);
});
