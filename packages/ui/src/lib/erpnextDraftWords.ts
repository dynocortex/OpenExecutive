// What an ERPNext draft card and its chip say (components/ErpnextDraftCards.tsx,
// components/Message.tsx).
//
// Most DocTypes a card prepares (Material Request, Quotation, Purchase Order)
// are made unsubmitted, for the person to review and submit in ERPNext. A
// ToDo can't be submitted: it is simply an open task, so asking them to
// submit it would send them looking for a button that isn't there.
//
// What the person reads calls ERPNext "the ERP", never by the name of the
// part it is built from, with or without a product name (OE_PRODUCT_NAME)
// or a host's frame. The `_named` arguments are kept for the callers that
// pass them.
//
// No imports, so `npm test` can exercise this.

// DocTypes ERPNext doesn't submit, of those a card may prepare
// (ERPNEXT_DRAFT_DOCTYPES, integrations/erpnext_drafts.py).
const NOT_SUBMITTED = new Set(["ToDo"]);

// A customer's dispute: an OE Dispute is a record, made at once and never
// submitted (integrations/erpnext_drafts.py).
const DISPUTE = "OE Dispute";

// What a card's kind is called comes from the server, on each card
// (`kind_words`: "purchase order", "payment reminder", "task", "credit note"),
// from its one list (integrations/erpnext_words.py), which ERPNext's desk
// takes too. Nothing here keeps a list of its own. A card from a server that
// doesn't send it is "document", never a DocType's name.
function kindOf(words: string | undefined): string {
  return words && words.trim() ? words.trim() : "document";
}

/** "a purchase invoice", "an item". */
function withArticle(words: string): string {
  return `${/^[aeiou]/i.test(words) ? "an" : "a"} ${words}`;
}

function capitalised(words: string): string {
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** What the person is told ERPNext is called. */
export function erpName(_named: boolean): string {
  return "the ERP";
}

/** The line an approved card shows: what is in the ERP now, and what is left to do there. */
export function draftMadeLine(
  doctype: string,
  words: string | undefined,
  name: string | null,
  alreadyCreated: boolean,
  _named = false,
): string {
  const kind = kindOf(words);
  const now = alreadyCreated ? "was already" : "is now";
  const erp = erpName(true);
  if (doctype === DISPUTE) {
    const recorded = alreadyCreated ? "was already recorded" : "is now recorded";
    return name
      ? `Dispute ${name} ${recorded} in ${erp}. Reminders for its invoice stop while it's open.`
      : `The dispute is recorded in ${erp}. Reminders for its invoice stop while it's open.`;
  }
  if (NOT_SUBMITTED.has(doctype)) {
    return name
      ? `${capitalised(kind)} ${name} ${now} in ${erp}, open. It's closed there once it's done.`
      : `The ${kind} is in ${erp}, open. It's closed there once it's done.`;
  }
  return name
    ? `Draft ${kind} ${name} ${now} in ${erp}, unsubmitted. Review and submit it there.`
    : `The ${kind} is in ${erp}, unsubmitted. Review and submit it there.`;
}

/** The line an approved change, comment, hold, bank match or invoice fill shows. */
export function changeMadeLine(operation: string, words: string | undefined, name: string, already: boolean): string {
  const kind = kindOf(words);
  if (operation === "fill") {
    // Filled from its order or receipt, or as the supplier's last bills with
    // the tax left for a person: still a draft, nothing submitted.
    return already
      ? `Invoice ${name} was already filled in the ERP.`
      : `Invoice ${name} is filled in the ERP, still a draft. Check its tax, then review and submit it there.`;
  }
  if (operation === "match") {
    // ERPNext's own bank reconciliation: the line matched, its vouchers cleared.
    return already
      ? `Bank line ${name} was already matched in the ERP.`
      : `Bank line ${name} is matched in the ERP, its vouchers cleared. Nothing was created or cancelled.`;
  }
  if (operation === "block") {
    // ERPNext's own Block Invoice on a submitted invoice: held until a person unblocks it.
    return already
      ? `${capitalised(kind)} ${name} was already on hold in the ERP, until someone unblocks it.`
      : `${capitalised(kind)} ${name} is on hold in the ERP, until someone unblocks it. Nothing was paid or cancelled.`;
  }
  if (operation === "comment") {
    return already ? `Your comment was already on ${kind} ${name}.` : `Your comment is now on ${kind} ${name}.`;
  }
  return already
    ? `${capitalised(kind)} ${name} already had this change. It is still unsubmitted.`
    : `${capitalised(kind)} ${name} is changed in the ERP, still unsubmitted.`;
}

/** The line an approved credit-limit raise shows: the limit is raised at
 * once, and the held order is still its owner's to submit. */
export function creditMadeLine(customer: string, company: string, limit: string, already: boolean): string {
  const now = already ? "was already" : "is now";
  const at = company ? ` at ${company}` : "";
  const to = limit ? ` ${limit}` : " raised";
  return `${customer}'s credit limit${at} ${now}${to}. The order is still a draft for its owner to submit.`;
}

/** What a credit-limit raise the ERP now reads differently says on its card. */
export const CREDIT_CHANGED_NOTE =
  "This changed in the ERP since it was left (what the customer owes, the order, its limit or the customer). " +
  "Approving it is refused: dismiss it, and if a raise is still needed, prepare it again from the alert.";

/** The card's kind, over its headline: a new draft, a change, a comment, a raise, a hold, a bank match or a fill. */
export function cardKind(doctype: string, words: string | undefined, operation: string | undefined, named: boolean): string {
  const kind = kindOf(words);
  if (operation === "credit") return "Raise a credit limit";
  if (operation === "match") return "Match a bank line";
  if (operation === "fill") return "Fill a mailed supplier invoice";
  if (operation === "block") return `Hold a submitted ${kind}`;
  if (operation === "update") return `Change to ${withArticle(kind)}`;
  if (operation === "comment") return `Comment on ${withArticle(kind)}`;
  return draftKind(doctype, words, named);
}

/** A watch job's card's kind: what it drafts and the job that found it
 * ("Payment reminder draft from the Collections job"). */
export function jobCardKind(doctype: string, words: string | undefined, operation: string | undefined, jobTitle: string): string {
  return `${cardKind(doctype, words, operation, true)} from the ${jobTitle} job`;
}

/** A watch job's card's reason line: a model's words, labelled as such. */
export function whyNowLine(whyNow: string): string {
  return `Why now: ${whyNow}`;
}

/** The card's kind, over its headline. */
export function draftKind(doctype: string, words: string | undefined, _named: boolean): string {
  if (doctype === DISPUTE) return "Record a dispute";
  return `${capitalised(kindOf(words))} draft`;
}

// The card's own note saying the same (PANEL_NOTE and DESK_NOTE in
// integrations/erpnext_drafts.py, which other surfaces show), by how it
// starts: on a card that shows askedInNote it would say it twice.
export const ASKED_IN_NOTE_STARTS = ["Asked for in the ERP's panel.", "Asked for from the ERP's desk."] as const;

/** The card's notes to show under it: all of them, less the one the
 * asked-in warning above its headline already says. */
export function shownNotes(notes: readonly string[], askedIn: string | null | undefined): string[] {
  if (askedIn !== "erpnext_panel" && askedIn !== "erpnext_desk") return [...notes];
  return notes.filter((note) => !ASKED_IN_NOTE_STARTS.some((start) => note.startsWith(start)));
}

/** The warning on a card asked for outside this app's own chat. */
export function askedInNote(askedIn: "erpnext_panel" | "erpnext_desk", _named: boolean): string {
  if (askedIn === "erpnext_desk") {
    return "Asked for from a page in the ERP. Approve it only if you asked for it there.";
  }
  return "Asked for in the ERP's Ask panel. Approve it only if you asked for it there.";
}

/** The link to the draft once made. */
export function openDraftLabel(words: string | undefined, _named: boolean): string {
  return `Open the ${kindOf(words)}`;
}

/** What the draft cards are, for the Needs you header's tip. */
export function draftsTip(_named: boolean): string {
  return (
    "Drafts you asked for. Each shows exactly what will be " +
    "written, and the ERP has already checked it. Nothing is created until you tap Approve, and then only an " +
    "unsubmitted draft, as your own ERP user, for you to review and submit in the ERP. " +
    "Only you see these."
  );
}

// What a card became, as its chip says it.
export type CardOutcome = "approved" | "dismissed" | "closed";

const OUTCOME_LEAD: Record<CardOutcome, string> = {
  approved: "Approved",
  dismissed: "Dismissed",
  closed: "Closed, nothing made",
};

const WAITING = "Waiting for your approval";

/** A chip's summary once its card is no longer waiting: "Waiting for your
 * approval: Quotation draft" becomes "Approved: Quotation draft". Any other
 * summary is left as it is. */
export function chipSummary(summary: string, outcome: CardOutcome | undefined): string {
  if (!outcome || !summary.startsWith(WAITING)) return summary;
  const rest = summary.slice(WAITING.length).replace(/^:\s*/, "");
  return rest ? `${OUTCOME_LEAD[outcome]}: ${rest}` : OUTCOME_LEAD[outcome];
}
