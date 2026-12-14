"use client";

import { useEffect, useSyncExternalStore } from "react";

import { DecidedHead, Proposal, useDecided } from "@/components/cards/Decided";
import { useEmbed, useErpNamed } from "@/components/embed/EmbedProvider";
import { RecordPromise, YourPromise } from "@/components/PromiseCards";
import WhatMoved from "@/components/briefing/WhatMoved";
import Button from "@/components/ui/Button";
import {
  approveErpnextDraft,
  dismissErpnextDraft,
  getErpnextDraftCards,
  recheckErpnextDraft,
  type ErpnextDraftCard,
  type ErpnextDraftCreated,
} from "@/lib/api";
import { openMessage } from "@/lib/embed";
import {
  askedInNote,
  type CardOutcome,
  cardKind,
  changeMadeLine,
  CREDIT_CHANGED_NOTE,
  creditMadeLine,
  draftMadeLine,
  draftsTip,
  jobCardKind,
  openDraftLabel,
  shownNotes,
  whyNowLine,
} from "@/lib/erpnextDraftWords";
import type { Decided } from "@/lib/cardDecided";
import { lineTable } from "@/lib/draftLines";
import { erpnextLink } from "@/lib/erpnextLinks";
import { formatRelativeTime } from "@/lib/relativeTime";

// Home and chat: ERPNext drafts the Executive prepared at your request (a
// ToDo, a Material Request, a Quotation, a Purchase Order), shown as cards
// in "Needs you". Each card shows exactly what approval will write; ERPNext's text on it is shown as plain
// text and never as markup. Approve makes it once, unsubmitted, as your own
// ERPNext user; you review and submit it in ERPNext. GET /erpnext/drafts
// answers only the card's own person, so nothing shows for anyone else or on
// a backend without it.
//
// One store for every view of the cards (Today and each chat reply that left
// one): one request however many are on screen, and a card approved,
// dismissed or closed in one view is the same everywhere.

interface DraftCardsState {
  cards: ErpnextDraftCard[];
  // What's in progress on a card, by its id.
  busy: Record<number, string>;
  // Approved here: what it made (null when the reply didn't say).
  made: Record<number, ErpnextDraftCreated | null>;
  // Why the last tap here failed.
  errors: Record<number, string>;
  // Failed here and no longer waiting (closed after its last try, or handled
  // elsewhere): shown with its error until closed, without Approve.
  closed: Record<number, true>;
  // The list has been asked for at least once (answered or not).
  loaded: boolean;
}

const EMPTY: DraftCardsState = { cards: [], busy: {}, made: {}, errors: {}, closed: {}, loaded: false };
let state: DraftCardsState = EMPTY;
const listeners = new Set<() => void>();
let loading: Promise<void> | null = null;

function update(change: (s: DraftCardsState) => DraftCardsState) {
  state = change(state);
  for (const listener of listeners) listener();
}

function without<T>(record: Record<number, T>, id: number): Record<number, T> {
  const rest = { ...record };
  delete rest[id];
  return rest;
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

const read = () => state;
const readOnServer = () => EMPTY;

function load(): Promise<void> {
  if (!loading) {
    let flaggedFresh: ErpnextDraftCard[] = [];
    loading = getErpnextDraftCards()
      .then((fresh) => {
        flaggedFresh = fresh;
        update((s) => {
          const waiting = new Set(fresh.map((c) => c.decision_id));
          // A card approved or refused here stays on screen with its outcome,
          // though it no longer waits.
          const kept = s.cards.filter(
            (c) => !waiting.has(c.decision_id) && (c.decision_id in s.made || c.decision_id in s.errors),
          );
          const closed = { ...s.closed };
          for (const c of kept) if (!(c.decision_id in s.made)) closed[c.decision_id] = true;
          return { ...s, cards: [...fresh, ...kept], closed };
        });
      })
      .catch(() => { /* no card is better than a broken one */ })
      .finally(() => {
        loading = null;
        if (!state.loaded) update((s) => ({ ...s, loaded: true }));
        void recheckFlagged(flaggedFresh);
      });
  }
  return loading;
}

// The most flagged cards one load asks to check (the server allows three a
// minute).
const RECHECKS_PER_LOAD = 3;

// After a load: ask for each flagged card's check, once, and load again if
// one closed. The GET only flags; the close is the server's, on this POST.
async function recheckFlagged(fresh: ErpnextDraftCard[]): Promise<void> {
  const flagged = fresh.filter((c) => c.flagged).slice(0, RECHECKS_PER_LOAD);
  if (flagged.length === 0) return;
  const outcomes = await Promise.all(flagged.map((c) => recheckErpnextDraft(c.decision_id)));
  if (outcomes.includes("closed")) await load();
}

// Load the cards again, as after a card was left from outside this store
// (an alert's "Prepare" button).
export const reloadErpnextDraftCards = load;

function gone(id: number) {
  update((s) => ({
    ...s,
    cards: s.cards.filter((c) => c.decision_id !== id),
    busy: without(s.busy, id),
    made: without(s.made, id),
    errors: without(s.errors, id),
    closed: without(s.closed, id),
  }));
}

async function act(id: number, doing: string, run: () => Promise<void>, failed: string) {
  if (state.busy[id]) return;
  update((s) => ({ ...s, busy: { ...s.busy, [id]: doing }, errors: without(s.errors, id) }));
  try {
    await run();
  } catch (err) {
    const message = err instanceof Error ? err.message : failed;
    update((s) => ({ ...s, errors: { ...s.errors, [id]: message } }));
    // Closed after its last try, or handled in another view: every view
    // learns it from the list.
    void load();
  } finally {
    update((s) => ({ ...s, busy: without(s.busy, id) }));
  }
}

const approveCard = (id: number) =>
  act(id, "Creating the draft…", async () => {
    const created = await approveErpnextDraft(id);
    update((s) => ({ ...s, made: { ...s.made, [id]: created } }));
  }, "Couldn't make the draft.");

// Cards dismissed here: a dismissed card leaves the store, but its chip
// still says what became of it.
const dismissed = new Set<number>();

const dismissCard = (id: number) =>
  act(id, "Dismissing…", async () => {
    await dismissErpnextDraft(id);
    dismissed.add(id);
    gone(id);
  }, "Couldn't dismiss that draft.");

/** What became of a card in this view, for its chip: approved here, dismissed
 * here, or closed (refused after its last try, or handled elsewhere); none
 * while it waits or before the list has loaded. */
export function useDraftOutcomes(): (id: number) => CardOutcome | undefined {
  const s = useSyncExternalStore(subscribe, read, readOnServer);
  useEffect(() => {
    void load();
  }, []);
  return (id: number) => {
    if (id in s.made) return "approved";
    if (dismissed.has(id)) return "dismissed";
    if (id in s.closed) return "closed";
    return undefined;
  };
}

export function useErpnextDraftCards() {
  const s = useSyncExternalStore(subscribe, read, readOnServer);
  useEffect(() => {
    void load();
  }, []);
  return { cards: s.cards, loaded: s.loaded, gone };
}

// What the draft cards are, for the Needs you header's tip.
export function useErpnextDraftsTip(): string {
  return draftsTip(useErpNamed());
}

export function ErpnextDraftCardItem({
  card,
  onGone,
  onDecided,
  emphasized = false,
}: {
  card: ErpnextDraftCard;
  emphasized?: boolean;
  onGone: (id: number) => void;
  // On the card's own page: told once the card is decided, and goes back to
  // the list itself (components/cards/Decided.tsx).
  onDecided?: (decided: Decided) => void;
}) {
  const s = useSyncExternalStore(subscribe, read, readOnServer);
  const { hostOrigin } = useEmbed();
  const named = useErpNamed();
  const id = card.decision_id;
  const busy = s.busy[id] ?? null;
  const done = id in s.made;
  const created = s.made[id] ?? null;
  const closed = !done && id in s.closed;
  const error = s.errors[id] ?? (card.last_error && !done ? `Last try: ${card.last_error}` : null);
  const when = formatRelativeTime(card.created_at);
  const decided: Decided | null = done ? "approved" : closed ? "failed" : null;
  useDecided(decided, onDecided, () => onGone(id));
  const decline = async () => {
    await dismissCard(id);
    if (dismissed.has(id)) onDecided?.("declined");
  };
  const madeLine = !done
    ? null
    : card.operation === "credit"
      ? creditMadeLine(
          created?.name ?? "",
          created?.credit?.company ?? "",
          created?.credit?.limit ?? "",
          created?.already_created ?? false,
        )
      : card.operation === "update" || card.operation === "comment" || card.operation === "block"
          || card.operation === "match" || card.operation === "fill"
        ? changeMadeLine(card.operation, card.kind_words, created?.name ?? "", created?.already_created ?? false)
        : draftMadeLine(card.doctype, card.kind_words, created?.name ?? null, created?.already_created ?? false, named);

  const link = created?.url && /^https?:\/\//.test(created.url) ? created.url : null;
  // In a host's frame, a document on the host's own origin opens in its desk.
  const opens = link ? erpnextLink(link, hostOrigin) : null;
  const openInHost = (event: React.MouseEvent<HTMLAnchorElement>) => {
    // A click asking for a new tab or window gets one.
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (opens?.kind !== "host" || !hostOrigin) return;
    const message = openMessage({ kind: "host", route: opens.route });
    if (!message) return;
    event.preventDefault();
    window.parent.postMessage(message, hostOrigin);
  };
  // Items, an invoice fill's rows or a bank match's vouchers (lib/draftLines).
  const table = lineTable(card.lines);
  return (
    <article
      className={`rounded-2xl border bg-surface-elevated p-4 sm:p-5 ${
        emphasized ? "border-accent/60 ring-1 ring-accent/25 shadow-sm" : "border-line"
      }`}
    >
      {decided && <DecidedHead decided={decided} line={decided === "approved" ? madeLine : error} />}
      <div className="mb-2 flex items-center gap-2">
        {!decided && (
          <span className="inline-flex items-center rounded-lg bg-surface-overlay px-2 py-0.5 text-[13px] font-medium text-fg-muted">
            To approve
          </span>
        )}
        <span className="text-[12px] font-medium text-fg-muted">
          {card.job_title
            ? jobCardKind(card.doctype, card.kind_words, card.operation, card.job_title)
            : cardKind(card.doctype, card.kind_words, card.operation, named)}
        </span>
        {when && <span className="text-sm text-fg-subtle tabular-nums">{when}</span>}
      </div>
      {card.why && decided && (
        <div className="text-base sm:text-[17px] font-semibold leading-snug text-fg break-words">{card.why}</div>
      )}
      <Proposal decided={decided}>
      {(card.asked_in === "erpnext_panel" || card.asked_in === "erpnext_desk") && (
        // Asked outside this app's own chat: ERPNext's word named you (the
        // panel), or another app's page sent the words (the desk). Said
        // before its headline, which whoever asked wrote.
        <div className="mb-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-sm text-amber-800 dark:text-amber-200">
          {askedInNote(card.asked_in, named)}
        </div>
      )}
      {card.why && !decided && (
        <div className="text-base sm:text-[17px] font-semibold leading-snug text-fg break-words">{card.why}</div>
      )}
      {card.job_title && card.why_now && (
        // A watch job's reason line: a model's words, never a figure, shown
        // as plain text under the code-built headline.
        <div className="mt-1 text-sm text-fg-muted break-words">{whyNowLine(card.why_now)}</div>
      )}
      {card.promise && (
        // Your own promise on this card's invoice or order: display only.
        <YourPromise promise={card.promise} onPrepared={() => void load()} />
      )}
      {card.changed && !done && (
        <div className="mt-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-sm text-amber-800 dark:text-amber-200">
          {CREDIT_CHANGED_NOTE}
        </div>
      )}

      <div className="mt-3 rounded-xl border border-line bg-surface px-3 py-2">
        <span className="block text-xs font-semibold uppercase tracking-wide text-fg-muted">
          What will be written
        </span>
        <dl className="mt-1 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
          {card.fields.map((f, i) => (
            <div key={`${f.label}-${i}`} className="contents">
              <dt className="text-fg-muted">{f.label}</dt>
              {/* Plain text: ERPNext's own values, never markup. */}
              <dd className="min-w-0 whitespace-pre-wrap break-words text-fg">{f.value}</dd>
            </div>
          ))}
        </dl>
        {table && (
          <div className="mt-2 overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-xs text-fg-muted">
                  {table.columns.map((c, j) => (
                    <th key={c.key} className={`font-medium ${c.numeric ? "text-right" : ""} ${j > 0 ? "pl-3" : ""}`}>
                      {c.label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {table.rows.map((cells, i) => (
                  <tr key={i} className="align-top">
                    {cells.map((cell, j) => (
                      <td
                        key={table.columns[j].key}
                        className={`text-fg ${table.columns[j].numeric ? "text-right tabular-nums" : "break-words"} ${j > 0 ? "pl-3" : ""}`}
                      >
                        {cell}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {shownNotes(card.notes, card.asked_in).map((note, i) => (
          <p key={i} className="mt-2 text-sm text-fg-muted break-words">{note}</p>
        ))}
      </div>
      {card.evidence && card.evidence.length > 0 && (
        // A dispute card's records, as the ERP's check read them: plain text.
        <WhatMoved tables={card.evidence} title="The records" />
      )}
      {card.erp_notes && card.erp_notes.length > 0 && (
        // The ERP's own lines about those records: its text, never the
        // app's, so labelled and kept apart from the card's notes.
        <div className="mt-3">
          <div className="text-xs font-semibold uppercase tracking-wide text-fg-subtle">The ERP says</div>
          {card.erp_notes.map((line, i) => (
            <p key={i} className="mt-1 text-sm text-fg-muted break-words">{line}</p>
          ))}
        </div>
      )}
      </Proposal>

      {done ? (
        <div className="mt-4 space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            {link && (
              <a
                href={link}
                target="_blank"
                rel="noopener noreferrer"
                onClick={openInHost}
                className="text-sm font-medium text-accent underline"
              >
                {openDraftLabel(card.kind_words, named)}
              </a>
            )}
            {/* On its own page the page offers the way back; elsewhere it leaves on its own. */}
            {!onDecided && (
              <Button variant="secondary" onClick={() => onGone(card.decision_id)}>
                Close
              </Button>
            )}
          </div>
        </div>
      ) : closed ? (
        !onDecided && (
          <div className="mt-4 flex flex-wrap items-center gap-2">
            <Button variant="secondary" onClick={() => onGone(id)}>
              Close
            </Button>
          </div>
        )
      ) : (
        <div className="mt-4 flex flex-wrap items-center gap-2">
          <Button variant="primary" onClick={() => void approveCard(id)} disabled={busy !== null}>
            {busy ?? (card.last_error || s.errors[id] ? "Try again" : "Approve")}
          </Button>
          <Button variant="ghost" className="ml-auto" onClick={() => void decline()} disabled={busy !== null}>
            Dismiss
          </Button>
        </div>
      )}
      {error && !decided && <p className="mt-2 text-sm text-red-500 break-words">{error}</p>}
      {/* Record what the customer or supplier promised on this card's
          document: shown only on your own cards that GET /promises/recordable lists. */}
      {!done && !closed && <RecordPromise decisionId={id} />}
    </article>
  );
}

// The chat: the draft cards a reply left (its propose_erpnext_draft chips
// carry their ids), shown under it while they wait.
export function ChatErpnextDraftCards({ ids }: { ids: number[] }) {
  const { cards, gone } = useErpnextDraftCards();
  const shown = cards.filter((c) => ids.includes(c.decision_id));
  if (shown.length === 0) return null;
  return (
    <div className="mt-3 space-y-3">
      {shown.map((card) => (
        <ErpnextDraftCardItem key={card.decision_id} card={card} onGone={gone} />
      ))}
    </div>
  );
}
