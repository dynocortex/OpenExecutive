// Which paths the middleware skips, and which it lets through without a
// session.
//
// `config.matcher` in src/middleware.ts is a negative lookahead: every entry
// in it is a path the middleware never sees (and so gets neither the session
// check nor the pages' security headers). An entry with no terminator
// excludes every path that merely *starts with* it — `api/auth` used to skip
// `/api/authorizations`, and `favicon.ico` skipped `/favicon.icoX` and (the dot
// being unescaped) `/faviconXico` — so a future route with such a prefix would
// be served with no session check at all.
//
// The matcher is not a plain RegExp: Next rewrites it through its vendored
// path-to-regexp, which is where escaping goes wrong (`\\.` in the TS source is
// right; `\\\\.` would match a literal backslash). So this compiles the string
// with Next's own functions — the ones that write middleware-manifest.json and
// match requests against it — instead of re-implementing them. middleware.ts
// itself can't be imported here (`@/` aliases, next-auth), and Next only reads
// a literal matcher anyway, so the literal is read from the source.
import assert from "node:assert/strict";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { createRequire } from "node:module";
import test from "node:test";
import { iconAlias, SESSION_FREE_PATH } from "../src/lib/middlewarePaths.ts";

const require = createRequire(import.meta.url);
const { getMiddlewareMatchers } = require("next/dist/build/analysis/get-page-static-info.js");
const { getMiddlewareRouteMatcher } = require("next/dist/shared/lib/router/utils/middleware-route-matcher.js");

const source = readFileSync(new URL("../src/middleware.ts", import.meta.url), "utf8");
const literal = source.match(/matcher:\s*\[\s*("(?:[^"\\]|\\.)*")\s*,?\s*\]/);
assert.ok(literal, "could not find a single string literal in middleware.ts config.matcher");

// next.config.ts sets neither basePath nor i18n, the only config this reads.
const matcher = getMiddlewareRouteMatcher(getMiddlewareMatchers([JSON.parse(literal[1])], {}));
const runsMiddleware = (pathname) => matcher(pathname, { headers: {}, cookies: {} }, {});

const gated = (pathname) => runsMiddleware(pathname) && !SESSION_FREE_PATH.test(pathname);

test("static assets skip the middleware", () => {
  // The app's icon too: every page links it, the sign-in page included, so a
  // signed-out tab gets it rather than a redirect to /signin.
  for (const path of ["/favicon.ico", "/icon.svg", "/_next/static/chunks/main.js", "/_next/image"]) {
    assert.equal(runsMiddleware(path), false, path);
  }
});

test("the icon the matcher skips is one handler that takes no input, and the only icon in app/", () => {
  // /icon.svg runs with no session check, so what answers it may read
  // nothing of the request: one GET with no parameter, nothing beside it.
  const app = new URL("../src/app/", import.meta.url);
  assert.ok(statSync(new URL("icon.svg", app)).isDirectory(), "app/icon.svg/ holds its handler");
  assert.deepEqual(readdirSync(new URL("icon.svg/", app)), ["route.ts"]);
  const route = readFileSync(new URL("icon.svg/route.ts", app), "utf8");
  assert.match(route, /export function GET\(\): Response \{/);
  assert.equal((route.match(/export /g) ?? []).length, 2, "GET and dynamic only");
  assert.match(route, /export const dynamic = "force-dynamic";/);
  assert.doesNotMatch(route, /request|headers\(|cookies\(|searchParams|params/i);
  const icons = readdirSync(app).filter((name) => /^(?:icon|favicon|apple-icon)(?:\.[^/]*)?$/.test(name));
  assert.deepEqual(icons, ["icon.svg"]);
  // public/ would be served first, in place of the reviewed file.
  assert.equal(existsSync(new URL("../public/icon.svg", import.meta.url)), false, "public/icon.svg");
});

test("the icon goes out with a policy that runs and loads nothing", () => {
  // Skipping the middleware skips the pages' policy; next.config.ts gives
  // the icon its own, so even an SVG that carried script could run none.
  const config = readFileSync(new URL("../next.config.ts", import.meta.url), "utf8");
  const entry = config.match(/source:\s*"\/icon\.svg",\s*headers:\s*\[([\s\S]*?)\]/);
  assert.ok(entry, "next.config.ts headers() entry for /icon.svg");
  assert.match(
    entry[1],
    /key:\s*"Content-Security-Policy",\s*value:\s*"default-src 'none'; frame-ancestors 'none'; sandbox"/,
  );
  assert.match(entry[1], /key:\s*"X-Content-Type-Options",\s*value:\s*"nosniff"/);
});

test("Auth.js routes and the sign-in page need no session but still get the middleware", () => {
  for (const path of [
    "/api/auth",
    "/api/auth/",
    "/api/auth/session",
    "/api/auth/providers",
    "/api/auth/callback/google",
    "/signin",
    "/signin/",
    // A host's page sends someone with no session here to get one.
    "/signin/sso",
    "/signin/sso/",
    // And its way out, with or without a session left.
    "/signout/sso",
    "/signout/sso/",
  ]) {
    assert.equal(runsMiddleware(path), true, path);
    assert.equal(gated(path), false, path);
  }
});

test("a path that only starts with an excluded entry is still gated", () => {
  for (const path of [
    "/api/authX",
    "/api/authorizations",
    "/api/auth-anything",
    "/favicon.icoX",
    "/faviconXico",
    "/favicon.ico/x",
    "/icon.svgX",
    "/iconXsvg",
    "/icon.svg/x",
    "/icon",
    "/icons/icon.svg",
    "/settings/icon.svg",
    "/signin-help",
    "/signin/done",
    // The way back needs the session it just got.
    "/signin/return",
    "/signin/sso/x",
    "/signin/ssox",
    "/signout",
    "/signout/sso/x",
    "/signout/ssox",
  ]) {
    assert.equal(gated(path), true, path);
  }
});

test("only the icon's own spelling serves it; every other one is refused", () => {
  // The middleware answers these 404 before anything else: they would reach
  // the icon's handler without next.config.ts's policy.
  for (const path of ["/%69con.svg", "/icon%2Esvg", "/icon%2esvg", "/ic%6Fn.svg", "/icon.svg"]) {
    assert.equal(iconAlias(path), true, path);
  }
  for (const path of ["/icon.svgX", "/icons/icon.svg", "/settings", "/%", "/%E0%A4%A", "/icon%252Esvg"]) {
    assert.equal(iconAlias(path), false, path);
  }
  // The icon's own spelling never runs the middleware, so iconAlias never
  // sees it there; the source wires the refusal in first.
  assert.equal(runsMiddleware("/icon.svg"), false);
  assert.match(source, /const \{ pathname \} = req\.nextUrl;\s*\/\/[^\n]*\n\s*if \(iconAlias\(pathname\)\) return new Response\(null, \{ status: 404 \}\);/);
});

test("a document's share link needs no session, and nothing else under /shared does", () => {
  const key = "AbCdEfGhIjKlMnOpQrStUvWxYz012-_9";
  for (const path of [`/shared/${key}`, `/shared/${key}/`]) {
    assert.equal(runsMiddleware(path), true, path);
    assert.equal(gated(path), false, path);
  }
  for (const path of [
    "/shared",
    "/shared/",
    `/shared/${key}x`,
    `/shared/${key.slice(1)}`,
    `/shared/${key}/more`,
    "/shared/../settings",
    `/sharedX/${key}`,
  ]) {
    assert.equal(gated(path), true, path);
  }
});

test("ordinary pages and API routes are gated", () => {
  for (const path of ["/", "/settings", "/api/backend/health"]) {
    assert.equal(gated(path), true, path);
  }
});
