import assert from "node:assert/strict";
import test from "node:test";
import { mayShareChats } from "../src/lib/shareAction.ts";

test("a demo person is offered no Share", () => {
  assert.equal(mayShareChats({ person_id: 7, is_principal: false, is_demo: true }), false);
});

test("the principal and a teammate are", () => {
  assert.equal(mayShareChats({ person_id: 1, is_principal: true, is_demo: false }), true);
  assert.equal(mayShareChats({ person_id: 2, is_principal: false, is_demo: false }), true);
});

test("a viewer not known yet is offered nothing", () => {
  for (const viewer of [null, undefined, {}, { person_id: 2, is_principal: false }]) {
    assert.equal(mayShareChats(viewer), false, JSON.stringify(viewer));
  }
});

test("every Share action asks the same rule", async () => {
  // The chat row's menu, the open chat's header and Home's menu.
  const { readFileSync } = await import("node:fs");
  const read = (path) => readFileSync(new URL(`../src/components/${path}`, import.meta.url), "utf8");
  const row = read("sessions/ChatHistory.tsx");
  assert.match(row, /\.\.\.\(mayShare \? \[\{ label: "Share"/);
  assert.match(row, /panel === "share" && mayShare &&/);
  const chat = read("Chat.tsx");
  assert.match(chat, /\) : mayShare \? \(\s*<button/);
  assert.match(chat, /sharing && !member && mayShare &&/);
  const home = read("home/ChatHome.tsx");
  assert.match(home, /\.\.\.\(mayShare\s*\?\s*\[\s*\{\s*label: "Share"/);
  for (const source of [row, chat, home]) assert.match(source, /useMayShareChats\(\)/);
});
