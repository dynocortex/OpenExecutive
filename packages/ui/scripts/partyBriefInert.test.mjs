// A meeting's brief (packages/core/openexecutive/briefing/party_brief.py)
// puts every name the ERP sent in an inline code span, so the web chat never
// shows one as a link, an image or HTML. This renders what the Python code
// makes (packages/core/tests/fixtures/party_brief_inert.json, which
// test_meeting_press.py holds to the code) the way Message.tsx renders an
// answer: react-markdown with remark-gfm. The model's summary above the
// one-pager (party_brief.summary_text) may repeat any of those names, so a
// summary that repeats every sample renders inert too.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";

const fixture = JSON.parse(
  readFileSync(new URL("../../core/tests/fixtures/party_brief_inert.json", import.meta.url), "utf-8"),
);

const render = (markdown) =>
  renderToStaticMarkup(createElement(Markdown, { remarkPlugins: [remarkGfm] }, markdown));

// React's own escaping of text, to find a value in the rendered HTML.
const escaped = (text) =>
  text
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#x27;");

// Nothing that links, loads or is markup the ERP wrote.
const inert = (html) => !/<a[\s>]|<img[\s>]|<script|<table/i.test(html);

test("the samples are the ones the Python test makes", () => {
  assert.ok(fixture.samples.length >= 15);
  for (const sample of fixture.samples) {
    assert.equal(typeof sample.text, "string");
    assert.ok(sample.text.startsWith("`"), sample.text);
  }
});

test("the samples would be links if they weren't in a code span", () => {
  // The check below can see a link: unwrapped, most of these become one.
  const linked = fixture.samples.filter((s) => !inert(render(`- Overdue: ${s.plain}, due Nov 5, 2026.`)));
  assert.ok(linked.length >= 8, `only ${linked.length} raw samples rendered a link`);
});

test("no name the ERP sends renders as a link, an image or HTML", () => {
  for (const sample of fixture.samples) {
    for (const line of [`## ${sample.text}`, `- Overdue: ${sample.text}, due Nov 5, 2026.`, `See ${sample.text}.`]) {
      const html = render(line);
      assert.ok(inert(html), `${JSON.stringify(sample.value)} rendered as ${html}`);
      // The whole name, as text, in one code element.
      assert.ok(html.includes(`<code>${escaped(sample.plain)}</code>`), `${JSON.stringify(sample.value)}: ${html}`);
    }
  }
});

test("the whole one-pager renders without a link, an image or HTML", () => {
  const html = render(fixture.one_pager);
  assert.ok(inert(html), html);
  assert.ok(html.includes("<h2><code>"), html);
  for (const sample of fixture.samples.slice(0, 3)) {
    assert.ok(!html.includes(`href="${sample.plain}"`));
  }
});

test("the model's summary would link and mark up if it weren't made inert", () => {
  const html = render(fixture.summary_said);
  assert.ok(!inert(html) && /<strong>/.test(html), html);
});

test("the model's summary renders as one paragraph of text", () => {
  const html = render(fixture.summary);
  assert.ok(inert(html), html);
  // No emphasis, heading or list the model wrote: one paragraph of text and code.
  assert.ok(!/<strong>|<em>|<h\d|<li|<blockquote/i.test(html), html);
  assert.equal(html.match(/<p>/g)?.length, 1, html);
  for (const sample of fixture.samples) {
    // A name that could link is one code element, whole (with the comma
    // the summary wrote after it).
    if (/www\.|[a-z][a-z0-9+.-]*:\S|@/i.test(sample.plain) && !sample.plain.includes(" ")) {
      assert.ok(html.includes(`<code>${escaped(sample.plain)},</code>`), `${sample.plain}: ${html}`);
    }
  }
});

test("the brief opens with the summary, then the one-pager as it is", () => {
  const html = render(fixture.brief);
  assert.ok(inert(html), html);
  assert.ok(html.startsWith("<p><strong>In short:</strong> They are "), html);
  assert.ok(html.endsWith(render(fixture.one_pager)), html);
});
