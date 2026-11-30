// A deployment's icon (OE_BRAND_ICON_PATH) is served to everyone and shown
// in the header, so lib/brandIcon.ts lets through plain drawing only.
import assert from "node:assert/strict";
import test from "node:test";
import { checkBrandIcon, headerMark, MAX_BRAND_ICON_BYTES } from "../src/lib/brandIcon.ts";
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
    empty: "",
  };
  for (const [what, file] of Object.entries(bad)) {
    assert.notEqual(checkBrandIcon(file), null, what);
  }
});

test("the header shows the deployment's icon, else the own mark under the own name", () => {
  assert.equal(headerMark("/icon.svg?v=1", "Acme", "Open Executive"), "brand");
  assert.equal(headerMark("/icon.svg?v=1", "Open Executive", "Open Executive"), "brand");
  assert.equal(headerMark(null, "Open Executive", "Open Executive"), "own");
  assert.equal(headerMark(null, "Acme", "Open Executive"), "none");
});
