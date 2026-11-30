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
// file, and no function in a value but url(#id), a colour or a transform. No
// script, event handler, style, filter, foreignObject, image, link, external
// or data URL, DOCTYPE, entity, character reference, processing instruction,
// control character or encoding but UTF-8. What is served is the text this
// checked (cleanBrandIcon): its comments and XML declaration taken out, so
// nothing the check skipped over reaches a browser.
//
// No imports, so `npm test` can exercise it (scripts/brandIcon.test.mjs).

export const MAX_BRAND_ICON_BYTES = 64 * 1024;
// <use> copies an element, and mask= / clip-path= draw one through
// another: a few of them in all, never a <use> inside an element that can
// itself be copied, and never a mask or clip inside a mask or clip, so a
// small file can't expand into billions of shapes.
const MAX_COPIES = 32;
const COPY_ATTRIBUTES = new Set(["mask", "clip-path"]);
const COPY_ELEMENTS = new Set(["mask", "clipPath"]);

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
const hasOwn = (o: object, key: string): boolean => Object.prototype.hasOwnProperty.call(o, key);
const REFUSED_ATTRIBUTES = new Set(["style", "filter", "cursor"]);
const TRANSFORM_ATTRIBUTES = new Set(["transform", "gradientTransform", "patternTransform"]);
const ATTRIBUTE_NAME = /^[A-Za-z][A-Za-z0-9-]*$/;
const LOCAL_REF = /^#[A-Za-z_][\w.-]*$/;
// XML's whitespace, which is narrower than JavaScript's \s.
const WS = "[ \\t\\r\\n]";
const NOT_SPACE = /[^ \t\r\n]/;
const LOCAL_URL = /url\([ \t\r\n]*#[A-Za-z_][\w.-]*[ \t\r\n]*\)/g;
const COLOUR = /(?:rgba?|hsla?)\([0-9.,%/ +-]*\)/gi;
const TRANSFORM = /(?:matrix|translate|scale|rotate|skewX|skewY)\([0-9eE.,+\- \t\r\n]*\)/g;
const TAG = new RegExp(
  `<(/?)([A-Za-z][\\w.:-]*)((?:${WS}+[^\\s=<>/"']+${WS}*=${WS}*(?:"[^"<]*"|'[^'<]*'))*)${WS}*(/?)>`,
  "y",
);
const ATTR = new RegExp(`${WS}+([^\\s=<>/"']+)${WS}*=${WS}*(?:"([^"<]*)"|'([^'<]*)')`, "g");
// C0 and C1 controls but tab, newline and return; a byte-order mark past the
// first character; the two non-characters.
const CONTROL = /[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F-\u009F\uFEFF\uFFFE\uFFFF]/;
const DECLARATION = /^<\?xml[ \t\r\n][^?<>]*\?>/;
const ENCODING = /encoding[ \t\r\n]*=[ \t\r\n]*["']([^"']*)["']/;

interface Scope {
  isRoot: boolean;
  xlink: boolean;
  /** Inside a <mask> or <clipPath>. */
  inCopy: boolean;
  /** <use>, mask= and clip-path= so far. */
  copies: number;
}

function checkAttributes(attrs: string, scope: Scope): string | null {
  const seen = new Set<string>();
  ATTR.lastIndex = 0;
  for (let m = ATTR.exec(attrs); m !== null; m = ATTR.exec(attrs)) {
    const key = m[1];
    const value = m[2] ?? m[3] ?? "";
    if (seen.has(key)) return `a repeated ${key}`;
    seen.add(key);
    // Names are matched in any case first, so an HREF or XMLNS is held to
    // the same rule (or refused) rather than passing as a plain attribute.
    const lower = key.toLowerCase();
    if ((lower === "href" || lower === "xlink:href") && key !== lower) return `the attribute ${key}`;
    if ((lower.startsWith("xmlns") || lower.startsWith("xml:") || lower.startsWith("xlink:")) &&
        !hasOwn(NAMESPACES, key) && key !== "xlink:href") return `the attribute ${key}`;
    if (value.includes("://") || /^[ 	
]*\/\//.test(value)) return `${key} with an address in it`;
    if (hasOwn(NAMESPACES, key)) {
      if (!scope.isRoot || value !== NAMESPACES[key]) return `the namespace ${key}="${value}"`;
      if (key === "xmlns:xlink") scope.xlink = true;
      continue;
    }
    if (key === "href" || key === "xlink:href") {
      if (key === "xlink:href" && !scope.xlink) return "xlink:href without the xlink namespace on <svg>";
      if (!LOCAL_REF.test(value)) return `${key} to anything but an id in the file`;
      continue;
    }
    if (!ATTRIBUTE_NAME.test(key)) return `the attribute ${key}`;
    if (COPY_ATTRIBUTES.has(key)) {
      if (scope.inCopy) return `a ${key} inside a <mask> or <clipPath>`;
      scope.copies += 1;
      if (scope.copies > MAX_COPIES) return `more than ${MAX_COPIES} <use>, mask and clip-path in all`;
    }
    if (/^on/i.test(key)) return `the event handler ${key}`;
    if (REFUSED_ATTRIBUTES.has(key.toLowerCase())) return `a ${key} attribute`;
    if (/[\\]|javascript:|data:|@import|expression/i.test(value)) return `${key} with a link or code in it`;
    let rest = value.replace(LOCAL_URL, "").replace(COLOUR, "");
    if (TRANSFORM_ATTRIBUTES.has(key)) rest = rest.replace(TRANSFORM, "");
    if (rest.includes("(")) return `${key} with a function other than url(#id), a colour or a transform`;
  }
  if (scope.isRoot && !seen.has("xmlns")) return "an <svg> without the SVG namespace";
  return null;
}

export type CleanedIcon = { svg: string; problem?: undefined } | { svg?: undefined; problem: string };

/** `file` as it is served (its comments and XML declaration taken out), or
 * why it can't be a brand icon. */
export function cleanBrandIcon(file: string): CleanedIcon {
  const refuse = (problem: string): CleanedIcon => ({ problem });
  if (file.length > MAX_BRAND_ICON_BYTES) return refuse("larger than 64 KB");
  let s = file.startsWith("\uFEFF") ? file.slice(1) : file;
  if (CONTROL.test(s)) return refuse("a control character or a byte-order mark inside");
  if (s.includes("&")) return refuse("a character or entity reference");
  const declaration = DECLARATION.exec(s);
  if (declaration) {
    const encoding = ENCODING.exec(declaration[0]);
    if (encoding && !/^utf-8$/i.test(encoding[1])) return refuse(`the encoding ${encoding[1]} (only UTF-8)`);
    s = s.slice(declaration[0].length);
  }
  const out: string[] = [];
  const stack: Array<{ name: string; hasId: boolean }> = [];
  const scope: Scope = { isRoot: false, xlink: false, inCopy: false, copies: 0 };
  let root = false;
  let i = 0;
  while (i < s.length) {
    const lt = s.indexOf("<", i);
    const text = s.slice(i, lt === -1 ? s.length : lt);
    const top = stack[stack.length - 1];
    const inText = top !== undefined && TEXT_ELEMENTS.has(top.name);
    if (NOT_SPACE.test(text) && !inText) return refuse("text outside <title> or <desc>");
    if (text.includes("]]>")) return refuse("]]> in text");
    out.push(text);
    if (lt === -1) break;
    if (s.startsWith("<!--", lt)) {
      // A comment is a token of its own, dropped from what is served.
      const end = s.indexOf("-->", lt + 4);
      if (end === -1 || s.slice(lt + 4, end).includes("--")) return refuse("a malformed comment");
      i = end + 3;
      continue;
    }
    if (s.startsWith("<!", lt)) return refuse("a DOCTYPE, entity or CDATA section");
    if (s.startsWith("<?", lt)) return refuse("a processing instruction");
    TAG.lastIndex = lt;
    const m = TAG.exec(s);
    if (!m) return refuse("markup that isn't a plain element");
    const [whole, close, name, attrs, selfClose] = m;
    i = lt + whole.length;
    if (!ELEMENTS.has(name)) return refuse(`the element <${name}>`);
    if (close) {
      if (attrs || selfClose) return refuse("a malformed closing tag");
      if (stack.pop()?.name !== name) return refuse(`an unbalanced </${name}>`);
      out.push(whole);
      continue;
    }
    if (stack.length === 0) {
      if (root) return refuse("more than one root element");
      if (name !== "svg") return refuse("a root element other than <svg>");
      root = true;
    } else if (inText) {
      return refuse("an element inside <title> or <desc>");
    }
    if (name === "use") {
      scope.copies += 1;
      if (scope.copies > MAX_COPIES) return refuse(`more than ${MAX_COPIES} <use>, mask and clip-path in all`);
      if (stack.some((e) => e.hasId)) return refuse("a <use> inside an element another can copy");
    }
    scope.isRoot = stack.length === 0;
    scope.inCopy = stack.some((e) => COPY_ELEMENTS.has(e.name));
    const problem = checkAttributes(attrs, scope);
    if (problem) return refuse(problem);
    const hasId = new RegExp(`${WS}id${WS}*=`).test(attrs);
    if (name === "use" && hasId) return refuse("a <use> with an id");
    if (!selfClose) stack.push({ name, hasId });
    out.push(whole);
  }
  if (!root) return refuse("no <svg> element");
  if (stack.length > 0) return refuse(`an unclosed <${stack[stack.length - 1].name}>`);
  const served = out.join("").trim();
  // Again on what is served: a comment taken out can join "]]" and ">".
  if (served.includes("]]>")) return refuse("]]> in text");
  return { svg: served };
}

/** Why `file` can't be a brand icon, or null when it is plain drawing. */
export function checkBrandIcon(file: string): string | null {
  return cleanBrandIcon(file).problem ?? null;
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
