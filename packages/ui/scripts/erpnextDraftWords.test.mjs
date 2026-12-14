// What an approved ERPNext draft card says it made (lib/erpnextDraftWords.ts):
// a ToDo is an open task, never "submit it"; the rest are drafts to submit.
import assert from "node:assert/strict";
import test from "node:test";
import { draftMadeLine } from "../src/lib/erpnextDraftWords.ts";

test("a task is open, with nothing to submit", () => {
  const line = draftMadeLine("ToDo", "task", "7c23hmgiiq", false);
  assert.equal(line, "Task 7c23hmgiiq is now in the ERP, open. It's closed there once it's done.");
  assert.doesNotMatch(line, /submit/i);
  assert.match(draftMadeLine("ToDo", "task", "x", true), /^Task x was already in the ERP, open\./);
  assert.doesNotMatch(draftMadeLine("ToDo", "task", null, false), /submit/i);
});

test("the documents ERPNext submits are drafts to review and submit, named in the server's words", () => {
  for (const [doctype, kind] of [["Material Request", "material request"], ["Quotation", "quotation"], ["Purchase Order", "purchase order"]]) {
    assert.equal(
      draftMadeLine(doctype, kind, "MAT-MR-1", false),
      `Draft ${kind} MAT-MR-1 is now in the ERP, unsubmitted. Review and submit it there.`,
    );
  }
  assert.match(draftMadeLine("Quotation", "quotation", "Q-1", true), /^Draft quotation Q-1 was already in the ERP, unsubmitted\./);
  assert.equal(
    draftMadeLine("Purchase Order", "purchase order", null, false),
    "The purchase order is in the ERP, unsubmitted. Review and submit it there.",
  );
});

test("every line of the card calls ERPNext the ERP, named or not", async () => {
  const words = await import("../src/lib/erpnextDraftWords.ts");
  assert.equal(
    words.draftMadeLine("Quotation", "quotation", "Q-1", false, true),
    "Draft quotation Q-1 is now in the ERP, unsubmitted. Review and submit it there.",
  );
  assert.equal(words.draftKind("Quotation", "quotation", true), "Quotation draft");
  assert.equal(words.draftKind("Dunning", "payment reminder", false), "Payment reminder draft");
  assert.equal(words.openDraftLabel("purchase order", false), "Open the purchase order");
  assert.equal(words.openDraftLabel("task", true), "Open the task");
  for (const where of ["erpnext_panel", "erpnext_desk"]) {
    assert.doesNotMatch(words.askedInNote(where, true), /ERPNext/);
    assert.doesNotMatch(words.askedInNote(where, false), /ERPNext/);
  }
  assert.doesNotMatch(words.draftsTip(true), /ERPNext/);
  assert.doesNotMatch(words.draftsTip(false), /ERPNext/);
});

test("a card from a server that sends no words names a document, never a DocType", async () => {
  const words = await import("../src/lib/erpnextDraftWords.ts");
  assert.equal(words.draftKind("Purchase Order", undefined, true), "Document draft");
  assert.equal(words.openDraftLabel(undefined, true), "Open the document");
  assert.equal(words.cardKind("Purchase Invoice", "", "update", true), "Change to a document");
  for (const line of [
    words.draftMadeLine("Purchase Order", undefined, "PO-1", false),
    words.changeMadeLine("update", undefined, "PINV-1", false),
    words.jobCardKind("Dunning", undefined, "create", "Collections"),
  ]) {
    assert.doesNotMatch(line, /Purchase Order|Purchase Invoice|Dunning|ToDo/);
  }
});

// No list of kinds' words in the web app: they come from the server's one
// list (integrations/erpnext_words.py), which ERPNext's desk takes too.
test("the web app keeps no list of its own of what a kind is called", async () => {
  const { readFileSync } = await import("node:fs");
  // Its code only: a comment may give an example.
  const source = readFileSync(new URL("../src/lib/erpnextDraftWords.ts", import.meta.url), "utf8")
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/^\s*\/\/.*$/gm, "");
  for (const words of ["purchase order", "payment reminder", "credit note", "return delivery", "material request"]) {
    assert.ok(!source.toLowerCase().includes(`"${words}"`), words);
  }
  const cards = readFileSync(new URL("../src/components/ErpnextDraftCards.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(cards, /(cardKind|jobCardKind|draftKind)\(card\.doctype, card\.operation/);
  assert.doesNotMatch(cards, /openDraftLabel\(card\.doctype/);
});

test("a chip follows its card's outcome", async () => {
  const { chipSummary } = await import("../src/lib/erpnextDraftWords.ts");
  const waiting = "Waiting for your approval: Quotation draft";
  assert.equal(chipSummary(waiting, undefined), waiting);
  assert.equal(chipSummary(waiting, "approved"), "Approved: Quotation draft");
  assert.equal(chipSummary(waiting, "dismissed"), "Dismissed: Quotation draft");
  assert.equal(chipSummary(waiting, "closed"), "Closed, nothing made: Quotation draft");
  assert.equal(chipSummary("Waiting for your approval", "approved"), "Approved");
  assert.equal(chipSummary("Booked: Lunch", "approved"), "Booked: Lunch");
});

test("a change or a comment says what it did, never 'submit the new draft'", async () => {
  const words = await import("../src/lib/erpnextDraftWords.ts");
  assert.equal(words.cardKind("Purchase Invoice", "purchase invoice", "update", true), "Change to a purchase invoice");
  assert.equal(words.cardKind("Purchase Invoice", "purchase invoice", "comment", true), "Comment on a purchase invoice");
  assert.equal(words.cardKind("Quotation", "quotation", undefined, true), "Quotation draft");
  assert.equal(words.cardKind("Item", "item", "update", true), "Change to an item");
  assert.equal(words.cardKind("Item", "item", "comment", true), "Comment on an item");
  assert.equal(words.changeMadeLine("update", "purchase invoice", "PINV-1", false),
    "Purchase invoice PINV-1 is changed in the ERP, still unsubmitted.");
  assert.equal(words.changeMadeLine("comment", "purchase invoice", "PINV-1", false),
    "Your comment is now on purchase invoice PINV-1.");
  assert.doesNotMatch(words.changeMadeLine("update", "purchase invoice", "PINV-1", true), /submit it/);
});

test("a credit-limit raise card says what it raises and that the order is still a draft", async () => {
  const words = await import("../src/lib/erpnextDraftWords.ts");
  assert.equal(words.cardKind("Customer", "customer", "credit", true), "Raise a credit limit");
  assert.equal(words.cardKind("Purchase Invoice", "purchase invoice", "block", true), "Hold a submitted purchase invoice");
  assert.equal(words.jobCardKind("Purchase Invoice", "purchase invoice", "block", "Payment checks"),
    "Hold a submitted purchase invoice from the Payment checks job");
  assert.match(words.changeMadeLine("block", "purchase invoice", "PINV-2", false), /^Purchase invoice PINV-2 is on hold in the ERP, until someone unblocks it/);
  assert.doesNotMatch(words.changeMadeLine("block", "purchase invoice", "PINV-2", false), /unsubmitted|submit it/);
  assert.equal(words.jobCardKind("Bank Transaction", "bank line", "match", "Bank matching"),
    "Match a bank line from the Bank matching job");
  assert.match(words.changeMadeLine("match", "bank line", "BT-1", false), /^Bank line BT-1 is matched in the ERP/);
  assert.doesNotMatch(words.changeMadeLine("match", "bank line", "BT-1", false), /unsubmitted|submit it/);
  assert.equal(words.changeMadeLine("match", "bank line", "BT-1", true), "Bank line BT-1 was already matched in the ERP.");
  assert.equal(words.cardKind("Purchase Invoice", "purchase invoice", "fill", false), "Fill a mailed supplier invoice");
  assert.match(words.changeMadeLine("fill", "purchase invoice", "PINV-9", false), /^Invoice PINV-9 is filled in the ERP, still a draft\. Check its tax/);
  assert.equal(words.changeMadeLine("fill", "purchase invoice", "PINV-9", true), "Invoice PINV-9 was already filled in the ERP.");
  assert.equal(words.cardKind("Customer", "customer", "credit", false), "Raise a credit limit");
  assert.equal(
    words.creditMadeLine("Harbor Electric Co-op", "Aurora Components", "31,000.00 USD", false),
    "Harbor Electric Co-op's credit limit at Aurora Components is now 31,000.00 USD. " +
      "The order is still a draft for its owner to submit.",
  );
  assert.match(words.creditMadeLine("H", "A", "1.00 USD", true), /^H's credit limit at A was already 1\.00 USD\./);
  assert.doesNotMatch(words.CREDIT_CHANGED_NOTE, /ERPNext/);
});

test("a watch job's card names its job and labels its reason line", async () => {
  const words = await import("../src/lib/erpnextDraftWords.ts");
  assert.equal(words.jobCardKind("Dunning", "payment reminder", "create", "Collections"),
    "Payment reminder draft from the Collections job");
  assert.equal(words.whyNowLine("Usually pays in 5 days; 30 days late now."),
    "Why now: Usually pays in 5 days; 30 days late now.");
});

test("a dispute is recorded, and a credit note or return is a draft to submit", async () => {
  const words = await import("../src/lib/erpnextDraftWords.ts");
  assert.equal(
    words.draftMadeLine("OE Dispute", "dispute", "DSP-2026-0003", false),
    "Dispute DSP-2026-0003 is now recorded in the ERP. Reminders for its invoice stop while it's open.",
  );
  assert.doesNotMatch(words.draftMadeLine("OE Dispute", "dispute", null, true), /submit/i);
  assert.equal(
    words.draftMadeLine("Sales Invoice", "credit note", "ACC-SINV-2026-00131", false),
    "Draft credit note ACC-SINV-2026-00131 is now in the ERP, unsubmitted. Review and submit it there.",
  );
  assert.equal(words.draftKind("OE Dispute", "dispute", false), "Record a dispute");
  assert.equal(words.draftKind("Sales Invoice", "credit note", false), "Credit note draft");
  assert.equal(words.draftKind("Delivery Note", "return delivery", false), "Return delivery draft");
  assert.equal(words.openDraftLabel("return delivery", false), "Open the return delivery");
  assert.equal(words.openDraftLabel("dispute", false), "Open the dispute");
});

test("a card asked for in the ERP says so once: above its headline, not again in its notes", async () => {
  const { readFileSync } = await import("node:fs");
  const { ASKED_IN_NOTE_STARTS, askedInNote, shownNotes } = await import("../src/lib/erpnextDraftWords.ts");
  // The server's own notes start as the UI expects (integrations/erpnext_drafts.py).
  const py = readFileSync(new URL("../../core/openexecutive/integrations/erpnext_drafts.py", import.meta.url), "utf8");
  for (const [name, start] of [["PANEL_NOTE", ASKED_IN_NOTE_STARTS[0]], ["DESK_NOTE", ASKED_IN_NOTE_STARTS[1]]]) {
    const m = new RegExp(`^${name} = \\(\\s*"([^"]+)"`, "m").exec(py);
    assert.ok(m && m[1].startsWith(start), name);
  }
  const panel = "Asked for in the ERP's panel. Approve it only if you asked for it there; otherwise dismiss it.";
  const desk = "Asked for from the ERP's desk. Approve it only if you asked for it there; otherwise dismiss it.";
  assert.deepEqual(shownNotes(["Price from the price list.", panel], "erpnext_panel"), ["Price from the price list."]);
  assert.deepEqual(shownNotes([desk], "erpnext_desk"), []);
  // Asked in this app's own chat: nothing is dropped, and no banner shows.
  assert.deepEqual(shownNotes(["Price from the price list.", panel], ""), ["Price from the price list.", panel]);
  assert.ok(askedInNote("erpnext_panel", false).startsWith("Asked for in the ERP's Ask panel."));
});
