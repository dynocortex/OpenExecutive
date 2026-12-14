import { createHash } from "node:crypto";
import { readFileSync, statSync } from "node:fs";
import { isAbsolute } from "node:path";
import { cleanBrandIcon, headerMark, MAX_BRAND_ICON_BYTES } from "@/lib/brandIcon";
import { DEFAULT_ICON_SVG } from "@/lib/defaultIcon";
import { DEFAULT_PRODUCT_NAME, productName } from "@/lib/productName";

// Server-only: OE_BRAND_ICON_PATH, read and checked once, when the server
// starts (src/instrumentation.ts), which stops the server on a file that
// can't be used. The checked icon is kept on globalThis, which the startup
// hook and the pages share in one process, so nothing is read again: a file
// changed or removed later changes nothing until a restart.

export interface BrandIcon {
  /** The checked text, as served (lib/brandIcon.ts, cleanBrandIcon). */
  svg: string;
  /** In the icon's address, so a new file isn't hidden by a cached one. */
  version: string;
}

const versionOf = (svg: string): string => createHash("sha256").update(svg).digest("hex").slice(0, 12);
const DEFAULT_VERSION = versionOf(DEFAULT_ICON_SVG);

/** The icon at `raw` (OE_BRAND_ICON_PATH): null when unset; throws, saying
 * why, when the file can't be read or isn't plain drawing. */
export function readBrandIcon(raw: string | undefined): BrandIcon | null {
  const path = (raw ?? "").trim();
  if (!path) return null;
  if (!isAbsolute(path)) throw new Error("OE_BRAND_ICON_PATH must be an absolute path");
  const stat = statSync(path);
  if (!stat.isFile()) throw new Error("OE_BRAND_ICON_PATH is not a file");
  // Before reading it, so a huge file is never read whole; and after, in
  // case it grew in between.
  if (stat.size > MAX_BRAND_ICON_BYTES) throw new Error("OE_BRAND_ICON_PATH is larger than 64 KB");
  const bytes = readFileSync(path);
  if (bytes.length > MAX_BRAND_ICON_BYTES) throw new Error("OE_BRAND_ICON_PATH is larger than 64 KB");
  let text: string;
  try {
    text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    throw new Error("OE_BRAND_ICON_PATH is not UTF-8 text");
  }
  const cleaned = cleanBrandIcon(text);
  if (cleaned.problem !== undefined) throw new Error(`OE_BRAND_ICON_PATH holds ${cleaned.problem}`);
  return { svg: cleaned.svg, version: versionOf(cleaned.svg) };
}

const LOADED = Symbol.for("openexecutive.brandIcon");
type Holder = { [LOADED]?: BrandIcon | null };

/** The deployment's icon, or null for the default. */
export function brandIcon(): BrandIcon | null {
  const holder = globalThis as Holder;
  if (!(LOADED in holder)) holder[LOADED] = readBrandIcon(process.env.OE_BRAND_ICON_PATH);
  return holder[LOADED] ?? null;
}

/** At startup (src/instrumentation.ts, Node.js only): read the icon, and
 * stop the server, saying why, when it can't be used. */
export function checkBrandIconOrExit(): void {
  try {
    brandIcon();
  } catch (err) {
    console.error(`[brand icon] ${err instanceof Error ? err.message : String(err)}; not starting`);
    process.exit(1);
  }
}

/** What /icon.svg serves. */
export function iconSvg(): string {
  return brandIcon()?.svg ?? DEFAULT_ICON_SVG;
}

/** The tab icon's address, versioned by its content. */
export function iconUrl(): string {
  return `/icon.svg?v=${brandIcon()?.version ?? DEFAULT_VERSION}`;
}

/** The header mark's address: only for a deployment's own icon. */
export function brandIconUrl(): string | null {
  const icon = brandIcon();
  return icon ? `/icon.svg?v=${icon.version}` : null;
}

/** What the header and /signin show beside the product's name, as the pages
 * decide it (lib/brandIcon.ts, headerMark): "brand", the deployment's icon;
 * "own", Open Executive's mark under its own name; "none", no mark at all,
 * which is what a deployment with a name of its own (OE_PRODUCT_NAME) gets
 * when OE_BRAND_ICON_PATH is unset. /icon.svg reports it (X-Brand-Mark), so a
 * deploy's check can catch a lost icon. */
export function brandMark(): "brand" | "own" | "none" {
  return headerMark(brandIconUrl(), productName(process.env.OE_PRODUCT_NAME), DEFAULT_PRODUCT_NAME);
}

/** Why the deployment shows no mark, or null when it shows one. */
export function missingBrandIconWarning(): string | null {
  if (brandMark() !== "none") return null;
  return (
    `OE_PRODUCT_NAME is set to "${productName(process.env.OE_PRODUCT_NAME)}" but OE_BRAND_ICON_PATH is not, ` +
    "so the header and the sign-in page show no mark and the tab shows the default icon; " +
    "set OE_BRAND_ICON_PATH to the deployment's SVG"
  );
}

/** At startup, after checkBrandIconOrExit: say so in the log when a
 * deployment with a name of its own has no icon. It still starts. */
export function warnIfBrandIconMissing(): void {
  const warning = missingBrandIconWarning();
  if (warning) console.warn(`[brand icon] ${warning}`);
}
