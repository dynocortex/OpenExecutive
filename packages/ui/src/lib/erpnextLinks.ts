// A link to an ERPNext document (a made draft's "Open in ERPNext"): in a
// host's frame, opened in the host's own desk; anywhere else, a new tab.
//
// In embedded mode (components/embed/EmbedProvider.tsx) the frame's host is
// the origin its `init` came from. A link on exactly that origin is the
// host's own page, so the frame asks the host to open it
// (`open {kind: "host", route}`, lib/embed.ts) rather than open a second
// ERPNext in a tab. Only a desk route goes: `/desk/...` or `/app/...`, as the
// host itself requires (oe_connector's oe_embed.bundle.js, DESK_ROUTE_RE),
// so a route the host would refuse stays a plain link. Any other origin, or
// outside embedded mode, keeps the link as it was.
//
// No imports, so `npm test` can exercise this.

export type ErpnextLink = { kind: "host"; route: string } | { kind: "tab"; href: string };

// The host's own rule, kept in step with oe_embed.bundle.js's DESK_ROUTE_RE.
const DESK_ROUTE_RE = /^\/(?:desk|app)\/[A-Za-z0-9_\-./%]*(?:\?[^#\s]*)?$/;
// An encoded dot, slash or backslash in a path: no desk route needs one.
const ENCODED_SEPARATOR_RE = /%(?:2e|2f|5c)/i;

/** How to open `href` (an absolute http(s) URL): in the host, or in a new tab. */
export function erpnextLink(href: string, hostOrigin: string | null): ErpnextLink {
  const tab: ErpnextLink = { kind: "tab", href };
  if (!hostOrigin) return tab;
  let url: URL;
  try {
    url = new URL(href);
  } catch {
    return tab;
  }
  if (url.origin !== hostOrigin || url.username || url.password) return tab;
  const route = `${url.pathname}${url.search}`;
  if (!DESK_ROUTE_RE.test(route) || route.includes("..") || route.includes("//")) return tab;
  // Left encoded by the parser, `%2e%2e%2f` would pass the checks above.
  if (ENCODED_SEPARATOR_RE.test(url.pathname)) return tab;
  return { kind: "host", route };
}

// A record an ERP alert names (a `doc` cell of What moved, or the card's own
// document): only its DocType and name come from the event, both ERPNext's
// data, partly written by outsiders. The address is made here, from the
// configured origin alone, and a record that doesn't make a plain desk form
// address makes none: it stays text. ERPNext decides who may open it.

export type ErpnextRecord = { doctype: string; name: string };

// A DocType's name: words of plain letters and digits, as ERPNext's are.
const DOCTYPE_RE = /^[A-Za-z][A-Za-z0-9_-]*(?: [A-Za-z0-9_-]+)*$/;
const MAX_RECORD_PART = 140;

/**
 * The desk's address (`https://host/desk`) links are made under, or null when
 * the configuration doesn't name one: OE_DESK_BASE's own origin and route, or
 * else the one origin in OE_HOST_ORIGINS. With several and no desk base,
 * nothing says which is ERPNext. Both are checked where they are read
 * (https, except on this machine).
 */
export function erpnextDeskRoot(deskBase: string | null, hostOrigins: readonly string[]): string | null {
  if (deskBase) {
    const url = new URL(deskBase);
    return `${url.origin}/${url.pathname.startsWith("/app/") ? "app" : "desk"}`;
  }
  return hostOrigins.length === 1 ? `${hostOrigins[0]}/desk` : null;
}

/** The record's form in the desk at `deskRoot`, or null when it can't be linked. */
export function erpnextRecordHref(deskRoot: string | null, record: unknown): string | null {
  if (!deskRoot || typeof record !== "object" || record === null) return null;
  const { doctype, name } = record as Partial<Record<"doctype" | "name", unknown>>;
  if (typeof doctype !== "string" || doctype.length > MAX_RECORD_PART || !DOCTYPE_RE.test(doctype)) return null;
  if (typeof name !== "string" || !name || name.length > MAX_RECORD_PART || name !== name.trim()) return null;
  // A browser or proxy reads `.` and `..` between slashes as steps in the path.
  if (name.split(/[\\/]/).some((part) => part === "." || part === "..")) return null;
  // As Frappe's router spells a DocType in an address.
  const slug = doctype.toLowerCase().replace(/ /g, "-");
  try {
    return `${deskRoot}/${slug}/${encodeURIComponent(name)}`;
  } catch {
    // Half of a character pair: no address can carry it.
    return null;
  }
}
