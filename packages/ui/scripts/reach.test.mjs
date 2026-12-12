import assert from "node:assert/strict";
import test from "node:test";
import {
  APPROVALS_HREF,
  APPROVALS_LEADS,
  APPROVALS_SENDS,
  AS_ME_HREF,
  AS_YOU_HREF,
  REACH_LABEL,
  REACH_ORDER,
  asYouBadge,
  reachLine,
  reachOf,
  sentTodayLine,
  tabForClick,
  tabFromHash,
} from "../src/lib/reach.ts";

const settings = (over = {}) => ({
  enabled: true,
  inbox: { enabled: true },
  handle_it: { enabled: true, available: true, sent_today: 0 },
  training: { training: false, drafts: false, learned: [] },
  ...over,
});

test("reachOf reads the step from the settings: three steps, no sending switch", () => {
  assert.deepEqual(REACH_ORDER, ["off", "when_asked", "inbox"]);
  assert.equal(reachOf(settings({ enabled: false })), "off");
  assert.equal(reachOf(settings({ inbox: { enabled: false } })), "when_asked");
  assert.equal(reachOf(settings()), "inbox");
  // An older server's Handle it for me switch changes nothing here.
  assert.equal(reachOf(settings({ handle_it: { enabled: false } })), "inbox");
});

test("the Now line says what happens at each step, with In training above Approvals", () => {
  assert.match(reachLine("off", false, "trust"), /never writes as you/);
  assert.match(reachLine("when_asked", false, "trust"), /You send it/);
  // Without Handle it for me, every reply waits, whatever the level.
  assert.match(reachLine("inbox", false, "trust"), /until you turn on Handle it for me/);
  assert.match(reachLine("inbox", true, "trust", true), /In training, every one waits/);
  assert.match(reachLine("inbox", false, "ask", true), /On Careful, every one waits/);
  assert.match(reachLine("inbox", false, null, true), /every one waits/);
  assert.match(reachLine("inbox", false, "outsiders", true), /^On Balanced it sends a reply itself when it is sure and the reply leaves nothing for you to answer, and some follow-ups, invite accepts and suggested actions go on their own too\. The rest wait on Home\./);
  assert.match(reachLine("inbox", false, "trust", true), /^On Hands-off it sends a reply itself .* The rest wait on Home\./);
});

test("each Approvals level says what goes as you and as me", () => {
  assert.deepEqual(Object.keys(APPROVALS_SENDS), ["ask", "outsiders", "trust"]);
  assert.deepEqual(Object.keys(APPROVALS_LEADS), ["ask", "outsiders", "trust"]);
  assert.match(APPROVALS_SENDS.ask.line, /Nothing goes on its own/);
  assert.match(APPROVALS_LEADS.ask, /waits for your yes/);
  // Nobody is there to see what it does on its own: it waits at every level.
  for (const line of Object.values(APPROVALS_LEADS)) assert.match(line, /waits for your yes/);
});

test("each block of the Delegate page has its own link", () => {
  assert.equal(AS_YOU_HREF, "/delegate#act-as-me");
  assert.equal(AS_ME_HREF, "/delegate#take-the-lead");
  assert.equal(APPROVALS_HREF, "/delegate#approvals");
  assert.equal(sentTodayLine(1), "Sent 1 reply on its own today.");
  assert.equal(sentTodayLine(3), "Sent 3 replies on its own today.");
});

test("a link's #hash opens its tab, and anything else opens Act as me", () => {
  assert.equal(tabFromHash(new URL(APPROVALS_HREF, "http://x").hash), "approvals");
  assert.equal(tabFromHash("#before-anything-goes-out"), "approvals"); // the tab's earlier address
  assert.equal(tabFromHash(new URL(AS_ME_HREF, "http://x").hash), "take-the-lead");
  assert.equal(tabFromHash(new URL(AS_YOU_HREF, "http://x").hash), "act-as-me");
  assert.equal(tabFromHash(""), "act-as-me");
  assert.equal(tabFromHash("#nothing-here"), "act-as-me");
  assert.equal(tabFromHash("#handle-it"), "act-as-me"); // the Handle it switch sits on Act as me
  assert.deepEqual(REACH_ORDER.map((step) => REACH_LABEL[step]), ["Off", "When you ask", "Your inbox"]);
});

test("only a plain click on a Delegate link switches the tab", () => {
  const origin = "https://app.example.com";
  const click = (over = {}) => ({ button: 0, modified: false, target: "", href: `${origin}${AS_ME_HREF}`, origin, ...over });
  assert.equal(tabForClick(click()), "take-the-lead");
  assert.equal(tabForClick(click({ href: `${origin}/delegate` })), "act-as-me");
  assert.equal(tabForClick(click({ target: "_self" })), "take-the-lead");
  assert.equal(tabForClick(click({ modified: true })), null);
  assert.equal(tabForClick(click({ button: 1 })), null);
  assert.equal(tabForClick(click({ target: "_blank" })), null);
  assert.equal(tabForClick(click({ href: `${origin}/settings#take-the-lead` })), null);
  assert.equal(tabForClick(click({ href: `https://elsewhere.example.com${AS_ME_HREF}` })), null);
});

test("asYouBadge adds In training beside the step while it is on", () => {
  assert.equal(asYouBadge(settings()), "Your inbox");
  assert.equal(asYouBadge(settings({ training: { training: true, drafts: false, learned: [] } })), "Your inbox · In training");
  assert.equal(
    asYouBadge(settings({ inbox: { enabled: false }, training: { training: true, drafts: false, learned: [] } })),
    "When you ask · In training",
  );
  assert.equal(asYouBadge(settings({ enabled: false, training: { training: true, drafts: false, learned: [] } })), "Off");
});
