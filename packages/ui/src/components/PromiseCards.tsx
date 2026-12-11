"use client";

import { useEffect, useState, useSyncExternalStore } from "react";

import { DecidedHead, Proposal } from "@/components/cards/Decided";
import Button from "@/components/ui/Button";
import {
  followUpPromise,
  getDecision,
  getPromises,
  getRecordablePromises,
  recordPromise,
  recordPromiseCard,
  rejectDecision,
  type DecisionInstance,
  type ErpnextCardPromise,
  type PromiseRow,
  type RecordablePromise,
} from "@/lib/api";
import type { Decided } from "@/lib/cardDecided";
import { promiseCardRows, recordLabel, yourPromiseLine } from "@/lib/promiseWords";

// Promises a customer made to pay, or a supplier made to deliver, each kept
// to one ERP document and checked against it as you. Nothing is recorded
// without your tap: a chat reply leaves a card (ChatPromiseCard), and your
// own Dunning, late-deliveries and overdue-alert cards offer "Record a
// promise" (RecordPromise). A promise is yours alone: the server answers
// nobody else, the owner of the install included.

// One store for the cards that offer Record a promise and for your promises
// (whose state says when Prepare follow-up is offered): one request each,
// however many cards are on screen.
interface PromiseState {
  recordable: RecordablePromise[];
  mine: PromiseRow[];
}

const EMPTY: PromiseState = { recordable: [], mine: [] };
let state: PromiseState = EMPTY;
const listeners = new Set<() => void>();
let loading: Promise<void> | null = null;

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
    loading = Promise.all([getRecordablePromises(), getPromises()])
      .then(([recordable, mine]) => {
        state = { recordable, mine };
        for (const listener of listeners) listener();
      })
      .catch(() => { /* nothing to offer is better than a broken button */ })
      .finally(() => {
        loading = null;
      });
  }
  return loading;
}

function usePromiseState(): PromiseState {
  const s = useSyncExternalStore(subscribe, read, readOnServer);
  useEffect(() => {
    void load();
  }, []);
  return s;
}

// ── A card a chat reply left ────────────────────────────────────────────────

interface CardView {
  doctype?: string;
  name?: string;
  maker?: string;
  party?: string;
  amount?: number | null;
  lines?: string[];
  by?: string;
  source?: string;
  quote?: string;
}

function readView(instance: DecisionInstance): CardView | null {
  try {
    const raw = JSON.parse(instance.proposed_payload_json || "{}");
    return raw && typeof raw.view === "object" && raw.view ? (raw.view as CardView) : null;
  } catch {
    return null;
  }
}

const RECORDED = new Set(["approved_unchanged", "approved_with_edit", "executed"]);

export function ChatPromiseCard({
  id,
  onDecided,
}: {
  id: number;
  // On the card's own page: told once it is decided (cards/Decided.tsx).
  onDecided?: (decided: Decided) => void;
}) {
  const [instance, setInstance] = useState<DecisionInstance | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    getDecision(id, controller.signal)
      .then(setInstance)
      .catch(() => { /* not yours to see, or gone: the chip stays */ });
    return () => controller.abort();
  }, [id]);

  if (!instance || instance.decision_class !== "erpnext_promise") return null;
  const view = readView(instance);
  if (!view) return null;
  const recorded = RECORDED.has(instance.status);
  const waiting = instance.status === "proposed";
  if (!recorded && !waiting) return null;

  const act = async (doing: string, run: () => Promise<DecisionInstance>, failed: string, outcome: Decided) => {
    setBusy(doing);
    setError(null);
    try {
      const updated = await run();
      setInstance(updated);
      void load();
      if (outcome === "declined" || RECORDED.has(updated.status)) onDecided?.(outcome);
    } catch (err) {
      setError(err instanceof Error ? err.message : failed);
    } finally {
      setBusy(null);
    }
  };

  return (
    <article className="mt-3 rounded-2xl border border-line bg-surface-elevated p-4 sm:p-5">
      {recorded ? (
        <DecidedHead decided="approved" heading="Recorded" />
      ) : (
        <div className="text-xs font-semibold uppercase tracking-wide text-accent">A promise to record</div>
      )}
      <Proposal decided={recorded ? "approved" : null}>
      <div className="mt-3 rounded-xl border border-line bg-surface px-3 py-2">
        <span className="block text-xs font-semibold uppercase tracking-wide text-fg-muted">What will be kept</span>
        <dl className="mt-1 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
          {promiseCardRows(view).map((row) => (
            <div key={row.label} className="contents">
              <dt className="text-fg-muted">{row.label}</dt>
              {/* Plain text: never markup. */}
              <dd className="min-w-0 whitespace-pre-wrap break-words text-fg">{row.value}</dd>
            </div>
          ))}
        </dl>
        {view.quote && (
          <p className="mt-2 text-sm text-fg-muted break-words">
            {/* The sender's own words from their email: shown as text, never markup. */}
            {view.source === "mail" && <span className="font-medium">As the email says: </span>}
            &ldquo;{view.quote}&rdquo;
          </p>
        )}
        <p className="mt-2 text-xs text-fg-muted">It is checked against the ERP as you when you record it.</p>
      </div>
      </Proposal>
      {recorded ? null : (
        <div className="mt-4 flex flex-wrap items-center gap-2">
          <Button
            variant="primary"
            disabled={busy !== null}
            onClick={() => void act("Recording…", () => recordPromiseCard(instance.id), "The promise couldn't be recorded.", "approved")}
          >
            {busy ?? "Record"}
          </Button>
          <Button
            variant="ghost"
            className="ml-auto"
            disabled={busy !== null}
            onClick={() => void act("Dismissing…", () => rejectDecision(instance.id), "Couldn't dismiss it.", "declined")}
          >
            Dismiss
          </Button>
        </div>
      )}
      {error && <p className="mt-2 text-sm text-red-500 break-words">{error}</p>}
    </article>
  );
}

// ── Record a promise, on your own cards ─────────────────────────────────────

export function RecordPromise({ decisionId, alertId }: { decisionId?: number; alertId?: number }) {
  const { recordable } = usePromiseState();
  const entry = recordable.find(
    (r) => (decisionId !== undefined && r.decision_id === decisionId) || (alertId !== undefined && r.alert_id === alertId),
  );
  const [open, setOpen] = useState(false);
  const [amount, setAmount] = useState("");
  const [by, setBy] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);

  if (done) return <p className="mt-3 text-sm text-emerald-700 dark:text-emerald-300">{done}</p>;
  if (!entry) return null;
  const pay = entry.maker === "customer";

  const start = () => {
    setAmount(entry.amount !== null ? String(entry.amount) : "");
    setBy(entry.by);
    setError(null);
    setOpen(true);
  };

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    const value = amount.trim() ? Number(amount) : undefined;
    if (value !== undefined && !(value > 0)) {
      setError("The amount is a number above zero, or blank for everything outstanding.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await recordPromise({ doctype: entry.doctype, name: entry.name, maker: entry.maker, by, amount: value });
      setDone(`Promise recorded on ${entry.name}.`);
      void load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "The promise couldn't be recorded.");
    } finally {
      setBusy(false);
    }
  };

  if (!open) {
    return (
      <div className="mt-3">
        <Button variant="secondary" onClick={start}>
          {recordLabel(entry.maker)}
        </Button>
      </div>
    );
  }
  return (
    <form onSubmit={(e) => void submit(e)} className="mt-3 rounded-xl border border-line bg-surface px-3 py-3 space-y-2">
      <div className="text-sm text-fg">
        {pay ? "Invoice" : "Order"} <span className="font-medium">{entry.name}</span>
      </div>
      {pay ? (
        <label className="block text-sm text-fg-muted">
          Amount promised{entry.currency ? ` (${entry.currency})` : ""}
          <input
            type="number"
            inputMode="decimal"
            min="0"
            step="0.01"
            value={amount}
            onChange={(e) => setAmount(e.target.value)}
            placeholder="Everything outstanding"
            className="mt-1 block w-full rounded-lg border border-line bg-surface-elevated px-2 py-1 text-fg"
          />
        </label>
      ) : (
        <p className="text-sm text-fg-muted">Every line still to receive on the order.</p>
      )}
      <label className="block text-sm text-fg-muted">
        By
        <input
          type="date"
          required
          value={by}
          onChange={(e) => setBy(e.target.value)}
          className="mt-1 block w-full rounded-lg border border-line bg-surface-elevated px-2 py-1 text-fg"
        />
      </label>
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="primary" type="submit" disabled={busy || !by}>
          {busy ? "Recording…" : "Record"}
        </Button>
        <Button variant="ghost" className="ml-auto" disabled={busy} onClick={() => setOpen(false)}>
          Cancel
        </Button>
      </div>
      {error && <p className="text-sm text-red-500 break-words">{error}</p>}
    </form>
  );
}

// ── The promise line, on your own card ──────────────────────────────────────────

export function YourPromise({ promise, onPrepared }: { promise: ErpnextCardPromise; onPrepared?: () => void }) {
  const { mine } = usePromiseState();
  const missed = mine.find((p) => p.id === promise.id)?.state === "missed";
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);

  const prepare = async () => {
    setBusy(true);
    setNote(null);
    try {
      const made = await followUpPromise(promise.id);
      setNote(made.already_waiting ? "Its follow-up is already waiting for you." : "A follow-up is waiting for your approval.");
      onPrepared?.();
    } catch (err) {
      setNote(err instanceof Error ? err.message : "The follow-up couldn't be prepared.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mt-2 rounded-lg border border-line bg-surface px-2.5 py-1.5 text-sm text-fg">
      <span>{yourPromiseLine(promise)}</span>
      {missed && <span className="ml-1 font-medium text-amber-700 dark:text-amber-300">(not kept)</span>}
      {missed && (
        <Button variant="secondary" className="ml-2" disabled={busy} onClick={() => void prepare()}>
          {busy ? "Preparing…" : "Prepare follow-up"}
        </Button>
      )}
      {note && <p className="mt-1 text-sm text-fg-muted break-words">{note}</p>}
    </div>
  );
}
