// The chat says it's AI by its message box, once, to everyone who can write.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const read = (path) => readFileSync(new URL(`../src/${path}`, import.meta.url), "utf8");
const chat = read("components/Chat.tsx");
const notice = read("lib/aiNotice.ts");

test("the notice says AI in words", () => {
  assert.match(notice, /AI_NOTICE = "You're talking to AI\. [^"]+"/);
});

test("the chat shows it once, as text, beside the message box", () => {
  assert.equal(chat.split("{AI_NOTICE}").length - 1, 1);
  const line = chat.slice(chat.indexOf("<p id={AI_NOTICE_ID}"), chat.indexOf("{AI_NOTICE}"));
  assert.ok(line.length > 0 && line.length < 200, "its own paragraph");
  // Never hidden at a screen size, or from a screen reader.
  assert.doesNotMatch(line, /hidden|sr-only|aria-hidden|opacity/);
  assert.ok(chat.indexOf("<p id={AI_NOTICE_ID}") > chat.indexOf('aria-label="Message"'));
});

test("a screen reader hears it at the box", () => {
  const box = chat.slice(chat.indexOf("ref={textareaRef}"), chat.indexOf('style={{ minHeight: "24px" }}'));
  assert.match(box, /aria-describedby=\{AI_NOTICE_ID\}/);
});

test("Home's box, which starts a chat, says it too", () => {
  const home = read("components/Briefing.tsx");
  assert.equal(home.split("{AI_NOTICE}").length - 1, 1);
  assert.match(home, /aria-describedby=\{HOME_AI_NOTICE_ID\}/);
  const line = home.slice(home.indexOf("<p id={HOME_AI_NOTICE_ID}"), home.indexOf("{AI_NOTICE}"));
  assert.ok(line.length > 0 && line.length < 200);
  assert.doesNotMatch(line, /hidden|sr-only|aria-hidden|opacity/);
});
