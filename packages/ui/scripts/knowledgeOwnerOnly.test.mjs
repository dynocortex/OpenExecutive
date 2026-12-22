// The review queue's and the built-in playbooks' changes are the account
// owner's alone (api/routes/review.py, api/routes/knowledge.py), so the
// Knowledge page shows their write controls to the owner only, and to no one
// until it knows who is looking.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const read = (path) => readFileSync(new URL(`../src/components/${path}`, import.meta.url), "utf8");
const WORKSPACE = read("knowledge/KnowledgeWorkspace.tsx");
const QUEUE = read("ReviewQueue.tsx");
const EDITOR = read("knowledge/FileEditor.tsx");
const TREE = read("knowledge/SourceTree.tsx");

test("the workspace starts as nobody's and asks who the viewer is", () => {
  assert.match(WORKSPACE, /const \[isOwner, setIsOwner\] = useState\(false\)/);
  assert.match(WORKSPACE, /setIsOwner\(v\.is_principal === true\)/);
  assert.match(WORKSPACE, /\.catch\(\(\) => \{\s*if \(live\) setIsOwner\(false\);/);
  assert.match(WORKSPACE, /<ReviewQueue canCurate=\{isOwner\} \/>/);
  assert.equal((WORKSPACE.match(/canEdit=\{isOwner\}/g) ?? []).length, 2);
  assert.match(WORKSPACE, /selection\?\.kind === "new" && isOwner &&/);
});

test("the review queue defaults to read-only and gates each change on canCurate", () => {
  assert.match(QUEUE, /export default function ReviewQueue\(\{ canCurate = false \}/);
  for (const gate of [
    /\{canCurate && items\.length > 0 && \(\s*<Button onClick=\{\(\) => handleBulkApprove\(\)\}>/,
    /\{canCurate && curatable\.length > 0 && \(/,
    /\{canCurate && domains\.length > 0 && \(/,
    /\{canCurate && rejectModal && \(/,
    /item && canCurate && \(/,
    /\{canCurate && !editing && content != null && \(/,
    /\{canCurate && item\.status !== "approved" \? \(/,
  ]) {
    assert.match(QUEUE, gate);
  }
  // The corrections' menus and the new-correction box, in the panel and the
  // Annotations tab.
  assert.equal((QUEUE.match(/\{canCurate && \(\s*<OverflowMenu/g) ?? []).length, 3);
  assert.match(QUEUE, /\{canCurate && \(\s*<div className="flex gap-2">\s*<input/);
});

test("a playbook file is read-only for anyone but the owner", () => {
  assert.match(EDITOR, /const mode = canEdit \? chosenMode : "preview";/);
  assert.match(EDITOR, /\{canEdit && review\.status !== "approved" && \(/);
  assert.match(EDITOR, /\{canEdit && \(\s*<div className="flex items-center gap-2">/);
  assert.match(TREE, /\{canEdit && \(\s*<div className="grid grid-cols-2 gap-2">/);
});
