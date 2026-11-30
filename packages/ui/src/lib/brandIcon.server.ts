import { createHash } from "node:crypto";
import { readFileSync, statSync } from "node:fs";
import { isAbsolute } from "node:path";
import { checkBrandIcon, MAX_BRAND_ICON_BYTES } from "@/lib/brandIcon";
import { DEFAULT_ICON_SVG } from "@/lib/defaultIcon";

// Server-only: OE_BRAND_ICON_PATH, read once (a restart makes a new file
// live, as for OE_PRODUCT_NAME). src/instrumentation.ts reads it at startup
// and stops the server on a file that fails lib/brandIcon.ts's check, so a
// running UI only ever serves a checked icon or the default one.

export interface BrandIcon {
  svg: string;
  /** In the icon's address, so a new file isn't hidden by a cached one. */
  version: string;
}

const versionOf = (svg: string): string => createHash("sha256").update(svg).digest("hex").slice(0, 12);

/** The icon at `raw` (OE_BRAND_ICON_PATH): null when unset; throws, saying
 * why, when the file can't be read or isn't plain drawing. */
export function readBrandIcon(raw: string | undefined): BrandIcon | null {
  const path = (raw ?? "").trim();
  if (!path) return null;
  if (!isAbsolute(path)) throw new Error("OE_BRAND_ICON_PATH must be an absolute path");
  const stat = statSync(path);
  if (!stat.isFile()) throw new Error("OE_BRAND_ICON_PATH is not a file");
  if (stat.size > MAX_BRAND_ICON_BYTES) throw new Error("OE_BRAND_ICON_PATH is larger than 64 KB");
  let svg: string;
  try {
    svg = new TextDecoder("utf-8", { fatal: true }).decode(readFileSync(path));
  } catch {
    throw new Error("OE_BRAND_ICON_PATH is not UTF-8 text");
  }
  const problem = checkBrandIcon(svg);
  if (problem) throw new Error(`OE_BRAND_ICON_PATH holds ${problem}`);
  return { svg, version: versionOf(svg) };
}

let loaded: BrandIcon | null | undefined;

/** The deployment's icon, or null for the default. */
export function brandIcon(): BrandIcon | null {
  if (loaded === undefined) loaded = readBrandIcon(process.env.OE_BRAND_ICON_PATH);
  return loaded;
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
  return `/icon.svg?v=${brandIcon()?.version ?? versionOf(DEFAULT_ICON_SVG)}`;
}

/** The header mark's address: only for a deployment's own icon. */
export function brandIconUrl(): string | null {
  const icon = brandIcon();
  return icon ? `/icon.svg?v=${icon.version}` : null;
}
