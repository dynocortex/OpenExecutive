// A deployment's own tab icon and header mark (OE_BRAND_ICON_PATH): an SVG
// file mounted into the UI's container, checked once at startup
// (lib/brandIcon.server.ts, src/instrumentation.ts) and refused there if it
// isn't plain drawing. /icon.svg serves it to everyone, signed in or not, with
// a policy that runs and loads nothing (next.config.ts), and the header shows
// it as an image; this check is the second line, so a file that could do more
// than draw never gets that far.
//
// An allowlist, not a search for bad things: a few drawing elements, their
// presentation and geometry attributes, references only to ids in the same
// file. No script, event handler, style, foreignObject, image, link, external
// or data URL, DOCTYPE, entity or character reference.
//
// No imports, so `npm test` can exercise it (scripts/brandIcon.test.mjs).

export const MAX_BRAND_ICON_BYTES = 64 * 1024;

const ELEMENTS = new Set([
  "svg", "g", "defs", "symbol", "use", "title", "desc",
  "path", "circle", "ellipse", "rect", "line", "polyline", "polygon",
  "mask", "clipPath", "linearGradient", "radialGradient", "stop",
]);
// The only elements that may hold text, and nothing else.
const TEXT_ELEMENTS = new Set(["title", "desc"]);
// Namespaces the root may declare, each with its one value.
const NAMESPACES: Record<string, string> = {
  xmlns: "http://www.w3.org/2000/svg",
  "xmlns:xlink": "http://www.w3.org/1999/xlink",
};
const ATTRIBUTE_NAME = /^[A-Za-z][A-Za-z0-9-]*$/;
const LOCAL_REF = /^#[A-Za-z_][\w.-]*$/;
const LOCAL_URL = /url\(\s*#[A-Za-z_][\w.-]*\s*\)/g;
const TAG = /<(\/?)([A-Za-z][\w.:-]*)((?:\s+[^\s=<>/"']+\s*=\s*(?:"[^"<]*"|'[^'<]*'))*)\s*(\/?)>/y;
const ATTR = /\s+([^\s=<>/"']+)\s*=\s*(?:"([^"<]*)"|'([^'<]*)')/g;

function checkAttributes(attrs: string, isRoot: boolean): string | null {
  const seen = new Set<string>();
  ATTR.lastIndex = 0;
  for (let m = ATTR.exec(attrs); m !== null; m = ATTR.exec(attrs)) {
    const key = m[1];
    const value = m[2] ?? m[3] ?? "";
    if (seen.has(key)) return `a repeated ${key}`;
    seen.add(key);
    if (key in NAMESPACES) {
      if (!isRoot || value !== NAMESPACES[key]) return `the namespace ${key}="${value}"`;
      continue;
    }
    if (key === "href" || key === "xlink:href") {
      if (!LOCAL_REF.test(value)) return `${key} to anything but an id in the file`;
      continue;
    }
    if (!ATTRIBUTE_NAME.test(key)) return `the attribute ${key}`;
    if (/^on/i.test(key)) return `the event handler ${key}`;
    if (key.toLowerCase() === "style") return "a style attribute";
    if (/[\\]|javascript:|data:|@import|expression\s*\(/i.test(value)) return `${key} with a link or code in it`;
    if (/url\s*\(/i.test(value.replace(LOCAL_URL, ""))) return `${key} with a url() to anything but an id in the file`;
  }
  if (isRoot && !seen.has("xmlns")) return "an <svg> without the SVG namespace";
  return null;
}

/** Why `svg` can't be a brand icon, or null when it is plain drawing. */
export function checkBrandIcon(svg: string): string | null {
  if (svg.length > MAX_BRAND_ICON_BYTES) return "larger than 64 KB";
  let s = svg.replace(/^\uFEFF/, "").replace(/^\s*<\?xml[^?<>]*\?>/, "");
  s = s.replace(/<!--(?:(?!--)[\s\S])*-->/g, "");
  if (s.includes("<!")) return "a DOCTYPE, entity, CDATA section or malformed comment";
  if (s.includes("<?")) return "a processing instruction";
  if (s.includes("&")) return "a character or entity reference";
  const stack: string[] = [];
  let root = false;
  let i = 0;
  while (i < s.length) {
    const lt = s.indexOf("<", i);
    const text = s.slice(i, lt === -1 ? s.length : lt);
    const inText = stack.length > 0 && TEXT_ELEMENTS.has(stack[stack.length - 1]);
    if (text.trim() && !inText) return "text outside <title> or <desc>";
    if (lt === -1) break;
    TAG.lastIndex = lt;
    const m = TAG.exec(s);
    if (!m) return "markup that isn't a plain element";
    const [whole, close, name, attrs, selfClose] = m;
    i = lt + whole.length;
    if (!ELEMENTS.has(name)) return `the element <${name}>`;
    if (close) {
      if (attrs || selfClose) return "a malformed closing tag";
      if (stack.pop() !== name) return `an unbalanced </${name}>`;
      continue;
    }
    if (stack.length === 0) {
      if (root) return "more than one root element";
      if (name !== "svg") return "a root element other than <svg>";
      root = true;
    } else if (inText) {
      return "an element inside <title> or <desc>";
    }
    const problem = checkAttributes(attrs, stack.length === 0);
    if (problem) return problem;
    if (!selfClose) stack.push(name);
  }
  if (!root) return "no <svg> element";
  if (stack.length > 0) return `an unclosed <${stack[stack.length - 1]}>`;
  return null;
}

/** What goes beside the product's name in the header and on the sign-in
 * page: the deployment's icon when it has one; else Open Executive's own mark,
 * only under its own name; else nothing. */
export function headerMark(
  brandIconUrl: string | null | undefined,
  product: string,
  defaultProduct: string,
): "brand" | "own" | "none" {
  if (brandIconUrl) return "brand";
  return product === defaultProduct ? "own" : "none";
}
