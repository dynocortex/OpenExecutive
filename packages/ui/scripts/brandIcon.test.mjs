// A deployment's icon (OE_BRAND_ICON_PATH) is served to everyone and shown
// in the header, so lib/brandIcon.ts lets through plain drawing only.
import assert from "node:assert/strict";
import test from "node:test";
import { checkBrandIcon, cleanBrandIcon, headerMark, MAX_BRAND_ICON_BYTES } from "../src/lib/brandIcon.ts";
import { DEFAULT_ICON_SVG } from "../src/lib/defaultIcon.ts";

const NS = 'xmlns="http://www.w3.org/2000/svg"';
const svg = (inner, attrs = "") => `<svg ${NS} viewBox="0 0 48 48"${attrs}>${inner}</svg>`;

test("plain drawing passes", () => {
  assert.equal(checkBrandIcon(DEFAULT_ICON_SVG), null);
  for (const ok of [
    svg('<g fill="none" stroke="#14213d" stroke-linecap="round"><path d="M1 2C3 4 5 6 7 8Z" stroke-width="6"/></g>'),
    `<?xml version="1.0" encoding="UTF-8"?>\n<!-- exported -->\n${svg("<title>Mark</title><circle cx='24' cy='24' r='6'/>")}`,
    svg('<defs><linearGradient id="a"><stop offset="0" stop-color="#fff"/></linearGradient></defs><rect width="48" height="48" fill="url(#a)"/>'),
    svg('<defs><symbol id="s"><path d="M0 0h1"/></symbol></defs><use href="#s"/><use xlink:href="#s"/>', ' xmlns:xlink="http://www.w3.org/1999/xlink"'),
  ]) {
    assert.equal(checkBrandIcon(ok), null, ok);
  }
});

test("anything that could run, load or hide something is refused", () => {
  const bad = {
    script: svg("<script>alert(1)</script>"),
    "prefixed script": `<svg ${NS} xmlns:s="http://www.w3.org/2000/svg"><s:script>alert(1)</s:script></svg>`,
    "XHTML script": `<svg ${NS} xmlns:h="http://www.w3.org/1999/xhtml"><h:script>alert(1)</h:script></svg>`,
    "upper-case script": svg("<SCRIPT>alert(1)</SCRIPT>"),
    "event handler": svg("<rect width='1' height='1'/>", ' onload="alert(1)"'),
    "event handler, any case": svg('<rect OnClick="x" width="1"/>'),
    foreignObject: svg("<foreignObject><div>x</div></foreignObject>"),
    "DOCTYPE entity": `<!DOCTYPE svg [<!ENTITY x "&#60;script&#62;">]>${svg("<g>&x;</g>")}`,
    "character reference": svg('<a href="&#106;avascript:alert(1)"><rect/></a>'),
    "external image": svg('<image href="//host.example/x.png"/>'),
    "style element": svg("<style>@import url(//host.example/x.css);</style>"),
    "style attribute": svg('<rect style="fill:url(//host.example/x)"/>'),
    "data href": svg('<use href="data:image/svg+xml,AAA"/>'),
    "external use": svg('<use href="https://host.example/s.svg#a"/>'),
    "external xlink": svg('<use xlink:href="//host.example/s.svg#a"/>', ' xmlns:xlink="http://www.w3.org/1999/xlink"'),
    "external url()": svg('<rect fill="url(https://host.example/#a)"/>'),
    "javascript in a value": svg('<rect fill="javascript:alert(1)"/>'),
    link: svg('<a href="#x"><rect/></a>'),
    text: svg("<text>hi</text>"),
    "stray text": svg("hello"),
    "CDATA": svg("<![CDATA[x]]>"),
    "processing instruction": svg('<?xml-stylesheet href="//host.example/x.css"?>'),
    "not an svg root": `<html ${NS}><svg ${NS}/></html>`,
    "no namespace": '<svg viewBox="0 0 1 1"><path d="M0 0"/></svg>',
    "another namespace": `<svg xmlns="http://www.w3.org/1999/xhtml"/>`,
    "two roots": svg("") + svg(""),
    unbalanced: `<svg ${NS}><g></svg>`,
    unclosed: `<svg ${NS}><g>`,
    "malformed tag": svg("<g <path/>"),
    "unquoted attribute": svg("<rect width=1/>"),
    "repeated attribute": svg('<rect fill="#000" fill="#fff"/>'),
    "element in a title": svg("<title><g/></title>"),
    "too large": svg(`<path d="${"M0 0".repeat(MAX_BRAND_ICON_BYTES / 4)}"/>`),
    // What the browser would parse differently from the check (security review, M1).
    "another encoding": `<?xml version="1.0" encoding="ISO-2022-JP"?>
${svg('<title>a$B<!--(B<script>alert(1)</script>$Ba-->(B</title>')}`,
    "a stylesheet first": `<?xml-stylesheet type="text/css" href="https://host.example/x.css"?>
${svg("")}`,
    "an XSL stylesheet first": `<?xml-stylesheet type="text/xsl" href="https://host.example/x.xsl"?>${svg("")}`,
    "a data stylesheet first": `<?xml-stylesheet type="text/css" href="data:text/css,rect{fill:red}"?>${svg("")}`,
    "a schema first": `<?xml-model href="https://host.example/s.rng"?>${svg("")}`,
    "space before the declaration": ` 
<?xml version="1.0"?>${svg("")}`,
    "a stylesheet after the declaration": `<?xml version="1.0"?><?xml-stylesheet href="//host.example/x.css"?>${svg("")}`,
    "a comment inside a value": svg('<rect fill="red<!-- " onload="alert(1)" x="-->"/>'),
    "a malformed comment": svg("<!-- a -- b -->"),
    "an unclosed comment": svg("<!-- a"),
    "a control character": svg("<title>a</title>"),
    "a second byte-order mark": "﻿﻿" + svg(""),
    "a no-break space between attributes": svg('<rect width="1"/>'),
    "xlink:href without its namespace": svg('<use xlink:href="#a"/>'),
    // Loads with no url( (L3).
    "an image-set cursor": svg(`<rect cursor="image-set('https://host.example/c.png' 1x) 0 0, auto"/>`),
    "an image-set mask": svg(`<rect mask="image-set('//host.example/m.png' 1x)"/>`),
    "a filter": svg('<rect filter="blur(900px) drop-shadow(0 0 99px red)"/>'),
    "a local filter": svg('<rect filter="url(#f)"/>'),
    "a function in a value": svg('<rect fill="var(--x)"/>'),
    "a transform function elsewhere": svg('<rect fill="translate(1)"/>'),
    // <use> that expands (L4).
    "nested uses": svg('<defs><g id="a"><rect width="1"/></g><g id="b"><use href="#a"/><use href="#a"/></g></defs><use href="#b"/>'),
    "a use with an id": svg('<defs><rect id="a"/></defs><use id="u" href="#a"/>'),
    "too many uses": svg('<defs><rect id="a"/></defs>' + '<use href="#a"/>'.repeat(33)),
    // Masks and clips drawn through masks and clips multiply as nested uses do.
    "a mask inside a mask": svg('<defs><mask id="a"><rect width="1"/></mask><mask id="b"><rect mask="url(#a)"/></mask></defs><rect mask="url(#b)"/>'),
    "a clip inside a clip": svg('<defs><clipPath id="a"><rect width="1"/></clipPath><clipPath id="b"><rect clip-path="url(#a)"/></clipPath></defs><rect clip-path="url(#b)"/>'),
    "a clip inside a mask": svg('<defs><clipPath id="a"><rect/></clipPath><mask id="b"><g><rect clip-path="url(#a)"/></g></mask></defs><rect mask="url(#b)"/>'),
    "too many masks": svg('<defs><mask id="a"><rect/></mask></defs>' + '<rect mask="url(#a)"/>'.repeat(33)),
    "uses and masks together past the budget": svg('<defs><mask id="a"><rect/></mask><rect id="r"/></defs>' + '<use href="#r"/>'.repeat(16) + '<rect mask="url(#a)"/>'.repeat(17)),
    "]]> in a title": svg("<title>]]></title>"),
    // Attribute names in another case (security review, L1).
    "an upper-case HREF": svg('<use HREF="https://host.example/s.svg#a"/>'),
    "a mixed-case href": svg('<use hREF="#a"/>'),
    "an upper-case XLINK:HREF": svg('<use XLINK:HREF="#a"/>', ' xmlns:xlink="http://www.w3.org/1999/xlink"'),
    "an upper-case XMLNS": svg('<g XMLNS="http://www.w3.org/1999/xhtml"/>'),
    "an xml:base": svg('<g xml:base="https://host.example/"/>'),
    "an address in any attribute": svg('<rect title="https://host.example/x"/>'),
    "a protocol-relative address": svg('<rect title="//host.example/x"/>'),
    "]]> joined by a comment taken out": svg("<title>]]<!-- x -->></title>"),
    "a root with an id around a use": svg('<defs><rect id="a"/></defs><use href="#a"/>', ' id="root"'),
    empty: "",
  };
  for (const [what, file] of Object.entries(bad)) {
    assert.notEqual(checkBrandIcon(file), null, what);
  }
});

test("what is served is the text the check read, comments and declaration taken out", () => {
  const body = svg('<rect width="48" height="48" fill="rgb(20, 33, 61)" transform="translate(1 2) rotate(45)"/>');
  assert.deepEqual(cleanBrandIcon(`<?xml version="1.0" encoding="UTF-8"?>
<!-- exported by a tool -->
${body}
`), { svg: body });
  assert.deepEqual(cleanBrandIcon(`﻿${body}<!-- <script>x</script> -->`), { svg: body });
  assert.equal(cleanBrandIcon(svg("<script/>")).svg, undefined);
  const uses = svg('<defs><rect id="a" width="1"/></defs>' + '<use href="#a"/>'.repeat(32));
  assert.equal(checkBrandIcon(uses), null);
  const masks = svg('<defs><mask id="m"><rect width="1"/></mask></defs>' + '<rect mask="url(#m)"/>'.repeat(16) + '<rect clip-path="url(#m)"/>'.repeat(16));
  assert.equal(checkBrandIcon(masks), null);
  assert.deepEqual(cleanBrandIcon(DEFAULT_ICON_SVG), { svg: DEFAULT_ICON_SVG.trim() });
});

test("a file with nothing to take out is served byte for byte", () => {
  // The shape of a logo exported as one line: <svg>, <g> and <path> with
  // stroke attributes, no comment, declaration, BOM or edge whitespace. A
  // deployment's run sheet checks the served bytes against its file's hash.
  const logo = `<svg ${NS} viewBox="8.3 17.6 172.6 114.2"><path d="M75.6 127.8C74.8 127.7 73 128.1 70.6 127.2Z" fill="none" stroke="#14213d" stroke-width="7" stroke-linejoin="round"/><g fill="none" stroke="#14213d" stroke-linecap="round" stroke-linejoin="round"><path d="M89.9 50.2C51.2 104.2 51.1 104.3 51 104.5" stroke-width="6"/></g></svg>`;
  assert.deepEqual(cleanBrandIcon(logo), { svg: logo });
  // The same logo on its own light rounded square, so it reads on light and
  // dark tabs alike: a 48x48 root, the tile, the logo nested and centred.
  const inner = logo.slice(logo.indexOf(">") + 1, -"</svg>".length);
  const tiled = `<svg ${NS} viewBox="0 0 48 48"><rect width="48" height="48" rx="11" fill="#ffffff"/>` +
    `<svg x="5" y="5" width="38" height="38" viewBox="8.3 17.6 172.6 114.2">${inner}</svg></svg>`;
  assert.deepEqual(cleanBrandIcon(tiled), { svg: tiled });
});

test("the header shows the deployment's icon, else the own mark under the own name", () => {
  assert.equal(headerMark("/icon.svg?v=1", "Acme", "Open Executive"), "brand");
  assert.equal(headerMark("/icon.svg?v=1", "Open Executive", "Open Executive"), "brand");
  assert.equal(headerMark(null, "Open Executive", "Open Executive"), "own");
  assert.equal(headerMark(null, "Acme", "Open Executive"), "none");
});
