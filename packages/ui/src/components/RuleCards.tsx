"use client";

import { useEffect, useSyncExternalStore } from "react";

import { DecidedHead, Proposal, useDecided } from "@/components/cards/Decided";
import { useProductName } from "@/components/embed/EmbedProvider";
import Button from "@/components/ui/Button";
import { approveRuleCard, dismissRuleCard, getRuleCards, type RuleCard, type RuleProposed } from "@/lib/api";
import type { Decided } from "@/lib/cardDecided";
import { formatRelativeTime } from "@/lib/relativeTime";

// Home and chat: approval limits checked in the ERP at your request, each a
// card in "Needs you". Every line on a card is this app's own fixed words,
// built from the ERP's check, shown as plain text and never as markup.
// Approve proposes the rule in the ERP once, as you; a System Manager other
// than you turns it on there. GET /erpnext/rule-cards answers only the card's
// own person, so nothing shows for anyone else or on a backend without it.
// In a frame, Approve asks first (lib/cardActions.ts): it goes to
// POST /decisions/{id}/approve, which the server refuses from a host page.
//
// One store for every view of the cards (Today and each chat reply that left
// one): a card approved or dismissed in one view is the same everywhere.

interface RuleCardsState {
  cards: RuleCard[];
  busy: Record<number, string>;
  made: Record<number, RuleProposed | null>;
  errors: Record<number, string>;
  closed: Record<number, true>;
  loaded: boolean;
}

const EMPTY: RuleCardsState = { cards: [], busy: {}, made: {}, errors: {}, closed: {}, loaded: false };
let state: RuleCardsState = EMPTY;
const listeners = new Set<() => void>();
let loading: Promise<void> | null = null;

function update(change: (s: RuleCardsState) => RuleCardsState) {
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
    loading = getRuleCards()
      .then((fresh) =>
        update((s) => {
          const waiting = new Set(fresh.map((c) => c.decision_id));
          // A card approved or refused here stays on screen with its outcome.
          const kept = s.cards.filter(
            (c) => !waiting.has(c.decision_id) && (c.decision_id in s.made || c.decision_id in s.errors),
          );
          const closed = { ...s.closed };
          for (const c of kept) if (!(c.decision_id in s.made)) closed[c.decision_id] = true;
          return { ...s, cards: [...fresh, ...kept], closed };
        }),
      )
      .catch(() => { /* no card is better than a broken one */ })
      .finally(() => {
        loading = null;
        if (!state.loaded) update((s) => ({ ...s, loaded: true }));
      });
  }
  return loading;
}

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
    void load();
  } finally {
    update((s) => ({ ...s, busy: without(s.busy, id) }));
  }
}

const approveCard = (id: number) =>
  act(id, "Proposing…", async () => {
    const proposed = await approveRuleCard(id);
    update((s) => ({ ...s, made: { ...s.made, [id]: proposed } }));
  }, "Couldn't propose the rule.");

// Cards dismissed here, so the card's own page can say "Declined".
const dismissed = new Set<number>();

const dismissCard = (id: number) =>
  act(id, "Dismissing…", async () => {
    await dismissRuleCard(id);
    dismissed.add(id);
    gone(id);
  }, "Couldn't dismiss that card.");

export function useRuleCards() {
  const s = useSyncExternalStore(subscribe, read, readOnServer);
  useEffect(() => {
    void load();
  }, []);
  return { cards: s.cards, loaded: s.loaded, gone };
}

function Lines({ title, lines }: { title: string; lines: string[] }) {
  if (lines.length === 0) return null;
  return (
    <div className="mt-2">
      <span className="block text-xs font-semibold uppercase tracking-wide text-fg-muted">{title}</span>
      <ul className="mt-1 list-disc space-y-0.5 pl-5 text-sm text-fg">
        {lines.map((line, i) => (
          <li key={i} className="break-words">{line}</li>
        ))}
      </ul>
    </div>
  );
}

export function RuleCardItem({
  card,
  onGone,
  onDecided,
  emphasized = false,
}: {
  card: RuleCard;
  emphasized?: boolean;
  onGone: (id: number) => void;
  // On the card's own page: told once the card is decided (cards/Decided.tsx).
  onDecided?: (decided: Decided) => void;
}) {
  const s = useSyncExternalStore(subscribe, read, readOnServer);
  const product = useProductName();
  const id = card.decision_id;
  const view = card.view;
  const busy = s.busy[id] ?? null;
  const done = id in s.made;
  const proposed = s.made[id] ?? null;
  const closed = !done && id in s.closed;
  const error = s.errors[id] ?? null;
  const when = formatRelativeTime(card.created_at);
  const decided: Decided | null = done ? "approved" : closed ? "failed" : null;
  useDecided(decided, onDecided, () => onGone(id));
  const decline = async () => {
    await dismissCard(id);
    if (dismissed.has(id)) onDecided?.("declined");
  };
  const proposedLine = proposed?.name
    ? `Proposed in the ERP as ${proposed.name}. A System Manager other than you turns it on there.`
    : "Proposed in the ERP. A System Manager other than you turns it on there.";
  return (
    <article
      className={`rounded-2xl border bg-surface-elevated p-4 sm:p-5 ${
        emphasized ? "border-accent/60 ring-1 ring-accent/25 shadow-sm" : "border-line"
      }`}
    >
      {decided && <DecidedHead decided={decided} line={decided === "approved" ? proposedLine : error} />}
      <div className="mb-2 flex items-center gap-2">
        {!decided && (
          <span className="inline-flex items-center rounded-lg bg-surface-overlay px-2 py-0.5 text-[13px] font-medium text-fg-muted">
            To approve
          </span>
        )}
        <span className="text-[12px] font-medium text-fg-muted">Approval limit</span>
        {when && <span className="text-sm text-fg-subtle tabular-nums">{when}</span>}
      </div>
      {view.why && (
        // The app's own summary of the ask (a model's words), never the rule itself.
        <div className="text-sm text-fg-muted break-words">In {product}&rsquo;s words: {view.why}</div>
      )}
      <div className="mt-2 text-base sm:text-[17px] font-semibold leading-snug text-fg break-words">{view.rule}</div>

      <Proposal decided={decided}>
      <div className="mt-3 rounded-xl border border-line bg-surface px-3 py-2">
        {view.bands.shown ? (
          <>
            <Lines title="Who approves now" lines={view.bands.before} />
            <Lines title="Who approves with this rule" lines={view.bands.after} />
            <Lines title="Worth knowing" lines={view.bands.flags} />
          </>
        ) : (
          view.bands.hidden && <p className="text-sm text-fg-muted break-words">{view.bands.hidden}</p>
        )}
        <p className="mt-2 text-sm text-fg break-words">{view.preview}</p>
        <Lines title="What it doesn't stop" lines={view.exceptions} />
        {view.notes.map((note, i) => (
          <p key={i} className="mt-2 text-sm text-fg-muted break-words">{note}</p>
        ))}
      </div>
      </Proposal>

      {decided ? (
        // On its own page the page offers the way back; elsewhere a success
        // leaves on its own and a failure keeps Close.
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
            {busy ?? (card.attempts > 0 || s.errors[id] ? "Try again" : "Approve")}
          </Button>
          <Button variant="ghost" className="ml-auto" onClick={() => void decline()} disabled={busy !== null}>
            Dismiss
          </Button>
        </div>
      )}
      {error && !decided && <p className="mt-2 text-sm text-red-500 break-words">{error}</p>}
    </article>
  );
}

// The chat: the approval-limit cards a reply left (its propose_erpnext_rule
// chips carry their ids), shown under it while they wait.
export function ChatRuleCards({ ids }: { ids: number[] }) {
  const { cards } = useRuleCards();
  const shown = cards.filter((c) => ids.includes(c.decision_id));
  if (shown.length === 0) return null;
  return (
    <div className="mt-3 space-y-3">
      {shown.map((card) => (
        <RuleCardItem key={card.decision_id} card={card} onGone={gone} />
      ))}
    </div>
  );
}
