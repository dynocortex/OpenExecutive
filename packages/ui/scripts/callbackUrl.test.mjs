import assert from "node:assert/strict";
import test from "node:test";

import { safeCallbackUrl, staysOnOrigin } from "../src/lib/callbackUrl.ts";

test("callbackUrl only ever leads to a path on this site", () => {
  assert.equal(safeCallbackUrl("/today?x=1"), "/today?x=1");
  assert.equal(safeCallbackUrl("/cards/42#top"), "/cards/42#top");
  assert.equal(safeCallbackUrl(undefined), "/");
  assert.equal(safeCallbackUrl(""), "/");
  for (const bad of [
    "//evil.example",
    "/\\evil.example",
    "/\t/evil.example",
    "/\n/evil.example",
    "/\r/evil.example",
    "/\u007f/evil.example",
    "/x\\y",
    "https://evil.example",
    "evil",
  ]) {
    assert.equal(safeCallbackUrl(bad), "/", JSON.stringify(bad));
  }
});

test("a path that resolves off-site goes home", () => {
  // Dot segments resolve to `//host`, which the next hop reads as another site.
  for (const bad of [
    "/.//evil.example",
    "/..//evil.example",
    "/x/..//evil.example",
    "/%2e//evil.example",
    "/%2E%2E//evil.example",
    "/%2f/evil.example",
    "/%5c/evil.example",
  ]) {
    const safe = safeCallbackUrl(bad);
    assert.equal(safe, "/", JSON.stringify(bad));
    assert.ok(staysOnOrigin(safe, "https://oe.example"), JSON.stringify(bad));
  }
  // Ordinary paths come back resolved, still on this site.
  assert.equal(safeCallbackUrl("/a/./b/../c?x=1#y"), "/a/c?x=1#y");
});

test("staysOnOrigin reads a path the way the browser will", () => {
  assert.equal(staysOnOrigin("/today?embed=1", "https://oe.example"), true);
  assert.equal(staysOnOrigin("//evil.example", "https://oe.example"), false);
  assert.equal(staysOnOrigin("https://evil.example/", "https://oe.example"), false);
});

test("a repeated callbackUrl parameter goes home", () => {
  assert.equal(safeCallbackUrl(["/today", "//evil.example"]), "/");
});
