import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { plainRefusal } from "../src/lib/refusal.ts";

const FALLBACK = "Couldn't approve it. Try again.";

test("a refusal shows the server's reason, as a string or a message", () => {
  assert.equal(plainRefusal(JSON.stringify({ detail: "Nothing to approve: it's for you to know." }), FALLBACK),
    "Nothing to approve: it's for you to know.");
  assert.equal(
    plainRefusal(JSON.stringify({ detail: { code: "separation_of_duties", message: "This one is for someone else to approve." } }), FALLBACK),
    "This one is for someone else to approve.");
});

test("never the status, the code or the raw body", () => {
  for (const body of ["", "Internal Server Error", "<html>502</html>", JSON.stringify({ detail: { code: "x" } }),
    JSON.stringify({ detail: [{ loc: ["body"], msg: "field required" }] }), "null"]) {
    assert.equal(plainRefusal(body, FALLBACK), FALLBACK);
  }
});

test("no request error in api.ts shows the HTTP status and body", () => {
  const api = readFileSync(new URL("../src/lib/api.ts", import.meta.url), "utf8");
  assert.doesNotMatch(api, /\$\{res\.statusText\}\$\{text \? ` — \$\{text\}`/);
});
