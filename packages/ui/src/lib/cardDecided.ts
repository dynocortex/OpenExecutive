// What a card shows once it has been decided, on its own page, in Needs you
// and in the chat: the outcome as its heading ("Approved", "Declined",
// "Couldn't approve"), the result line first, no Approve or Decline, and
// what was proposed folded away under "What was proposed".
//
// On success (approved or declined) the card goes back to the list on its
// own after a short pause, announced to screen readers. On a failure it
// stays, so the reason can be read.
//
// A card is named by what it is about, never by its number: a card's id may
// sit in a URL, a log or a hidden attribute, never in text a person reads
// (visibleCardNumber below finds one).
//
// No imports, so `npm test` can exercise this.

export type Decided = "approved" | "declined" | "failed";

export const DECIDED_HEADING: Record<Decided, string> = {
  approved: "Approved",
  declined: "Declined",
  failed: "Couldn't approve",
};

// How long the outcome stays on screen before the card goes back to the list.
export const AUTO_RETURN_MS = 2000;

// On a card's own page in a host's frame, how long the outcome stays on
// screen before the page tells the host (`card-decided`, lib/embed.ts) so it
// goes back to its own list.
export const HOST_RETURN_MS = 1500;

export const PROPOSAL_SUMMARY = "What was proposed";

export const BACK_TO_LIST = "Back to everything waiting for you";

/** Whether a decided card goes back to the list on its own. */
export function returnsOnItsOwn(decided: Decided | null | undefined): decided is "approved" | "declined" {
  return decided === "approved" || decided === "declined";
}

/** An action card's outcome from its per-action results: approved when every
 * action was done, left out, or handed on to wait for its own approval;
 * failed when any didn't happen. */
export function actionsOutcome(statuses: readonly string[]): Decided {
  return statuses.every((s) => s === "done" || s === "skipped" || s === "waiting") ? "approved" : "failed";
}

// A card's number in text a person reads: "#74", "card 74", "Card #74",
// "card no. 74", "decision 74". ERP document names (ACC-PAY-2026-30221) and
// ordinary counts ("3 cards") don't match.
const CARD_NUMBER_RE = /(?:^|[^\w-])#\d+\b|\b(?:card|decision)s?\s*(?:#|no\.?\s*|number\s*)?\d+\b/i;

/** The first card number in ``text``, or null. */
export function visibleCardNumber(text: string): string | null {
  const m = CARD_NUMBER_RE.exec(text);
  return m ? m[0].trim() : null;
}
