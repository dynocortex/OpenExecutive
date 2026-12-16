// The deployment's icon end to end (lib/brandIcon.server.ts and
// app/icon.svg/route.ts), so a lost icon is caught here rather than on a
// deployment: with OE_BRAND_ICON_PATH set to a good SVG, the header gets its
// address and /icon.svg serves that file; unset, the default is served; and a
// deployment with a name of its own (OE_PRODUCT_NAME) and no icon says so, in
// its startup log and on /icon.svg (X-Brand-Mark), and still starts.
import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { register } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";

// The app's "@/…" imports, as tsconfig.json maps them, to src/….
register(
  "data:text/javascript," +
    encodeURIComponent(`
      const SRC = ${JSON.stringify(new URL("../src/", import.meta.url).href)};
      export async function resolve(specifier, context, next) {
        if (specifier.startsWith("@/")) return next(SRC + specifier.slice(2) + ".ts", context);
        return next(specifier, context);
      }`),
);
const server = await import("../src/lib/brandIcon.server.ts");
const { GET } = await import("../src/app/icon.svg/route.ts");
const { DEFAULT_ICON_SVG } = await import("../src/lib/defaultIcon.ts");

const LOADED = Symbol.for("openexecutive.brandIcon");
const ICON = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48"><circle cx="24" cy="24" r="20" fill="#123456"/></svg>';
const dir = mkdtempSync(path.join(tmpdir(), "brand-icon-"));
const iconFile = path.join(dir, "brand.svg");
writeFileSync(iconFile, ICON);
test.after(() => rmSync(dir, { recursive: true, force: true }));

/** A fresh start with these settings: the icon is read once per process,
 * so the one already read is dropped. */
function start(env) {
  for (const key of ["OE_BRAND_ICON_PATH", "OE_PRODUCT_NAME"]) {
    if (env[key] === undefined) delete process.env[key];
    else process.env[key] = env[key];
  }
  delete globalThis[LOADED];
}

/** What the startup hook logs, with console.warn caught. */
function startupWarnings() {
  const seen = [];
  const warn = console.warn;
  console.warn = (...args) => seen.push(args.join(" "));
  try {
    server.checkBrandIconOrExit();
    server.warnIfBrandIconMissing();
  } finally {
    console.warn = warn;
  }
  return seen;
}

test("a deployment's icon: the header gets its address and /icon.svg serves it", async () => {
  start({ OE_BRAND_ICON_PATH: iconFile, OE_PRODUCT_NAME: "Acme Desk" });
  assert.match(server.brandIconUrl() ?? "", /^\/icon\.svg\?v=[0-9a-f]{12}$/);
  assert.equal(server.iconUrl(), server.brandIconUrl());
  const res = GET();
  assert.equal(res.status, 200);
  assert.equal(res.headers.get("content-type"), "image/svg+xml; charset=utf-8");
  assert.equal(res.headers.get("x-brand-mark"), "brand");
  assert.equal(await res.text(), ICON);
  assert.notEqual(ICON, DEFAULT_ICON_SVG);
  assert.deepEqual(startupWarnings(), []);
});

test("unset, under Open Executive's own name: the default, and no warning", async () => {
  start({});
  assert.equal(server.brandIconUrl(), null);
  assert.match(server.iconUrl(), /^\/icon\.svg\?v=[0-9a-f]{12}$/);
  const res = GET();
  assert.equal(res.headers.get("x-brand-mark"), "own");
  assert.equal(await res.text(), DEFAULT_ICON_SVG);
  assert.deepEqual(startupWarnings(), []);
});

test("a name of its own and no icon: it starts, warns, and /icon.svg says none", async () => {
  start({ OE_PRODUCT_NAME: "Acme Desk" });
  assert.equal(server.brandIconUrl(), null);
  const res = GET();
  assert.equal(res.headers.get("x-brand-mark"), "none");
  assert.equal(await res.text(), DEFAULT_ICON_SVG);
  const warnings = startupWarnings();
  assert.equal(warnings.length, 1);
  assert.match(warnings[0], /^\[brand icon\] OE_PRODUCT_NAME is set to "Acme Desk" but OE_BRAND_ICON_PATH is not/);
  // A blank path is unset too.
  start({ OE_BRAND_ICON_PATH: "  ", OE_PRODUCT_NAME: "Acme Desk" });
  assert.equal(server.brandMark(), "none");
  // A name the app can't use falls back to its own, which shows its own mark.
  start({ OE_PRODUCT_NAME: "<b>Acme</b>" });
  assert.equal(server.brandMark(), "own");
  assert.equal(server.missingBrandIconWarning(), null);
});

test("a file that can't be used still stops the start, never a quiet fallback", () => {
  const notSvg = path.join(dir, "mark.png");
  writeFileSync(notSvg, "\u0089PNG not a drawing");
  for (const [file, why] of [
    [path.join(dir, "missing.svg"), /ENOENT/],
    [notSvg, /OE_BRAND_ICON_PATH/],
    ["brand.svg", /must be an absolute path/],
  ]) {
    start({ OE_BRAND_ICON_PATH: file, OE_PRODUCT_NAME: "Acme Desk" });
    assert.throws(() => server.brandIcon(), why, file);
    const errors = [];
    const { error } = console;
    const { exit } = process;
    console.error = (...args) => errors.push(args.join(" "));
    process.exit = (code) => {
      throw new Error(`exit ${code}`);
    };
    try {
      delete globalThis[LOADED];
      assert.throws(() => server.checkBrandIconOrExit(), /exit 1/, file);
    } finally {
      console.error = error;
      process.exit = exit;
    }
    assert.match(errors[0] ?? "", /^\[brand icon\] .*; not starting$/, file);
  }
});
