// The rows of a watch job's notice for its own reader (stalled approvals'
// "Approvals you may act on" and "Your requests waiting"), each with a
// Dismiss ("don't remind me about this one") or, once dismissed, Reopen
// (components/briefing/NoticeRows.tsx; POST /alerts/{id}/rows/{row}/dismiss
// and /reopen). A row dismissed here stays on the card, greyed, until the
// job's next run leaves it out.
//
// No imports, so `npm test` can exercise this.

export type NoticeRowView = {
  row: string;
  label: string;
  shown: boolean;
  dismissed: boolean;
  take?: boolean;
  card_id?: number | null;
};

export type RowOutcome = "done" | "gone" | "refresh" | "error";

export const DISMISS_LABEL = "Dismiss";
export const DISMISS_TITLE = "Don't remind me about this one";
export const DISMISSED_LABEL = "Dismissed";
export const REOPEN_LABEL = "Reopen";
export const REOPEN_TITLE = "Remind me about this one again";
// A 404: the row, or the notice, is no longer the caller's to change. The
// same words whatever the reason, so they say nothing about anyone else's.
export const ROW_GONE = "This isn't on your list any more.";
export const ROW_FAILED = "That didn't go through. Try again.";
// "I'll take it" on a row you may act on: a task for you alone, on your
// own card to approve.
export const TAKE_LABEL = "I'll take it";
export const TAKE_TITLE = "Prepare a task for you to approve this one";
export const OPEN_CARD_LABEL = "Open your card";

/** The card a take opens: your own card's page. */
export function cardPage(decisionId: number): string {
  return `/cards/${decisionId}`;
}

/** What a dismiss or reopen's HTTP status means for the card: done, gone
 * (404), out of date (409: refresh the card), or failed. */
export function rowOutcome(status: number): RowOutcome {
  if (status >= 200 && status < 300) return "done";
  if (status === 404) return "gone";
  if (status === 409) return "refresh";
  return "error";
}

/** ``rows`` as the card shows them, with the reader's own dismisses and
 * reopens since the card was loaded (``local``: row id to dismissed). */
export function withLocal(rows: readonly NoticeRowView[], local: Readonly<Record<string, boolean>>): NoticeRowView[] {
  return rows.map((r) => (local[r.row] !== undefined ? { ...r, dismissed: local[r.row] } : r));
}
