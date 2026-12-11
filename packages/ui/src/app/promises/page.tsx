"use client";

import { useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useRef, useState } from "react";

import { ChatPromiseCard } from "@/components/PromiseCards";
import Button from "@/components/ui/Button";
import {
  checkPromises,
  closePromise,
  followUpPromise,
  forgetPromises,
  getPromisesPage,
  recordPromise,
  reopenPromise,
  type PromiseCloseOutcome,
  type PromiseRow,
  type PromisesPage,
} from "@/lib/api";
import { checkedLabel, focusedId, money, promiseStateLabel, promiseTerms, promiseWho, shortDay } from "@/lib/promiseWords";
import { PageSpinner } from "@/components/ui/Spinner";

// Your promises: what a customer promised to pay on an invoice, or a supplier
// to deliver on an order, each kept to that ERP document and checked against
// it as you. Your open ones, and those closed in the last 12 months
// (GET /promises). Only yours: the server answers nobody else, the owner of
// the install included.
//
// Opening the page checks your promises once (POST /promises/check, a few
// ERP reads at most); `?id=` focuses one promise and checks it first. Every
// word on a row is the code's own, and names are shown as text.

const fieldCls =
  "w-full px-3 py-2 text-[15px] rounded-xl bg-surface border border-line text-fg placeholder:text-fg-subtle focus:outline-none focus:ring-2 focus:ring-accent/40";
const labelCls = "block text-sm font-medium text-fg-muted mb-1";

const CLOSE_CHOICES: { outcome: Exclude<PromiseCloseOutcome, "new_date">; label: string }[] = [
  { outcome: "kept", label: "Kept" },
  { outcome: "not_needed", label: "Not needed" },
  { outcome: "error", label: "Recorded in error" },
];

function errorText(err: unknown, fallback: string): string {
  return err instanceof Error ? err.message : fallback;
}

// ── Record ─────────────────────────────────────────────────────────────────

function RecordForm({ onRecorded }: { onRecorded: (row: PromiseRow) => void }) {
  const [open, setOpen] = useState(false);
  const [maker, setMaker] = useState<"customer" | "supplier">("customer");
  const [name, setName] = useState("");
  const [amount, setAmount] = useState("");
  const [by, setBy] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const pay = maker === "customer";

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    const value = pay && amount.trim() ? Number(amount) : undefined;
    if (value !== undefined && !(value > 0)) {
      setError("The amount is a number above zero, or blank for everything outstanding.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const row = await recordPromise({
        doctype: pay ? "Sales Invoice" : "Purchase Order",
        name: name.trim(),
        maker,
        by,
        amount: value,
        source: "speaker",
      });
      setName("");
      setAmount("");
      setBy("");
      setOpen(false);
      onRecorded(row);
    } catch (err) {
      setError(errorText(err, "The promise couldn't be recorded."));
    } finally {
      setBusy(false);
    }
  };

  if (!open) {
    return (
      <Button variant="primary" onClick={() => setOpen(true)}>
        Record a promise
      </Button>
    );
  }
  return (
    <form
      onSubmit={(e) => void submit(e)}
      className="rounded-2xl border border-line bg-surface-elevated p-4 sm:p-5 space-y-3"
    >
      <fieldset>
        <legend className={labelCls}>Who promised</legend>
        <div className="flex flex-wrap gap-4 text-[15px] text-fg">
          <label className="flex items-center gap-2">
            <input type="radio" name="maker" checked={pay} onChange={() => setMaker("customer")} />
            A customer, to pay an invoice
          </label>
          <label className="flex items-center gap-2">
            <input type="radio" name="maker" checked={!pay} onChange={() => setMaker("supplier")} />
            A supplier, to deliver an order
          </label>
        </div>
      </fieldset>
      <label className="block">
        <span className={labelCls}>{pay ? "Sales invoice" : "Purchase order"}</span>
        <input
          required
          maxLength={140}
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder={pay ? "ACC-SINV-2026-00107" : "PUR-ORD-2026-00031"}
          className={fieldCls}
        />
      </label>
      {pay ? (
        <label className="block">
          <span className={labelCls}>Amount promised</span>
          <input
            type="number"
            inputMode="decimal"
            min="0"
            step="0.01"
            value={amount}
            onChange={(e) => setAmount(e.target.value)}
            placeholder="Everything outstanding"
            className={fieldCls}
          />
        </label>
      ) : (
        <p className="text-sm text-fg-muted">Every line still to receive on the order.</p>
      )}
      <label className="block">
        <span className={labelCls}>By</span>
        <input type="date" required value={by} onChange={(e) => setBy(e.target.value)} className={fieldCls} />
      </label>
      <p className="text-sm text-fg-muted">The document is read in the ERP as you before it is kept.</p>
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="primary" type="submit" disabled={busy || !name.trim() || !by}>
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

// ── One promise ─────────────────────────────────────────────────────────────

function PromiseCard({
  row,
  enabled,
  focused,
  onChanged,
  onCheck,
}: {
  row: PromiseRow;
  enabled: boolean;
  focused: boolean;
  onChanged: () => void;
  onCheck: (id: number) => Promise<void>;
}) {
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [closing, setClosing] = useState(false);
  const [newBy, setNewBy] = useState("");
  const ref = useRef<HTMLLIElement>(null);

  useEffect(() => {
    if (focused) ref.current?.scrollIntoView({ block: "center" });
  }, [focused]);

  const run = async (doing: string, action: () => Promise<unknown>, failed: string, done?: string) => {
    setBusy(doing);
    setNotice(null);
    try {
      await action();
      setClosing(false);
      if (done) setNotice(done);
      onChanged();
    } catch (err) {
      setNotice(errorText(err, failed));
    } finally {
      setBusy(null);
    }
  };

  const pay = row.doctype === "Sales Invoice";
  const live = row.open;
  const closedDay = row.outcome_day ? shortDay(row.outcome_day) : "";
  return (
    <li
      ref={ref}
      id={`promise-${row.id}`}
      className={`border-t border-line py-4 first:border-t-0 ${focused ? "rounded-xl bg-accent/5 px-3 -mx-3" : ""}`}
    >
      <div className="flex flex-wrap items-start gap-x-3 gap-y-1">
        <div className="min-w-0 flex-1">
          <p className="text-[15px] font-medium text-fg break-words">{promiseWho(row)}</p>
          <p className="text-[15px] text-fg break-words">{promiseTerms(row)}</p>
          {pay && row.outstanding != null && row.checked_at && (
            <p className="text-sm text-fg-muted">
              {money(row.outstanding, row.currency || null)} outstanding (checked {checkedLabel(row.checked_at)})
            </p>
          )}
          {!pay && row.checked_at && <p className="text-sm text-fg-muted">Checked {checkedLabel(row.checked_at)}</p>}
          {row.note && <p className="text-sm text-fg-muted break-words">{row.note}</p>}
          {!live && closedDay && <p className="text-sm text-fg-muted">On {closedDay}</p>}
          {row.quote && <p className="mt-1 text-sm text-fg-muted break-words">&ldquo;{row.quote}&rdquo;</p>}
        </div>
        <span
          className={`rounded-full px-2.5 py-0.5 text-xs font-semibold ${
            row.state === "missed"
              ? "bg-rose-500/10 text-rose-700 dark:text-rose-300"
              : live
                ? "bg-amber-500/10 text-amber-700 dark:text-amber-300"
                : "bg-surface-overlay text-fg-muted"
          }`}
        >
          {promiseStateLabel(row)}
        </span>
      </div>
      {enabled && (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          {live && (
            <Button
              size="sm"
              disabled={busy !== null}
              onClick={() => void run("Checking…", () => onCheck(row.id), "It couldn't be checked.")}
            >
              {busy === "Checking…" ? busy : "Check now"}
            </Button>
          )}
          {live && row.state === "missed" && (
            <Button
              size="sm"
              disabled={busy !== null}
              onClick={() =>
                void run(
                  "Preparing…",
                  () => followUpPromise(row.id),
                  "The follow-up couldn't be prepared.",
                  "A follow-up is waiting for your approval on Home.",
                )
              }
            >
              {busy === "Preparing…" ? busy : "Prepare follow-up"}
            </Button>
          )}
          {live && (
            <Button size="sm" variant="ghost" disabled={busy !== null} onClick={() => setClosing((v) => !v)}>
              Close
            </Button>
          )}
          {!live && row.state !== "replaced" && (
            <Button
              size="sm"
              variant="ghost"
              disabled={busy !== null}
              onClick={() => void run("Reopening…", () => reopenPromise(row.id), "It couldn't be reopened.")}
            >
              {busy === "Reopening…" ? busy : "Reopen"}
            </Button>
          )}
        </div>
      )}
      {enabled && live && closing && (
        <div className="mt-3 rounded-xl border border-line bg-surface p-3 space-y-3">
          <p className="text-sm text-fg-muted">Close it as:</p>
          <div className="flex flex-wrap gap-2">
            {CLOSE_CHOICES.map((choice) => (
              <Button
                key={choice.outcome}
                size="sm"
                disabled={busy !== null}
                onClick={() =>
                  void run("Closing…", () => closePromise(row.id, choice.outcome), "It couldn't be closed.")
                }
              >
                {choice.label}
              </Button>
            ))}
          </div>
          <form
            className="flex flex-wrap items-end gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              void run("Closing…", () => closePromise(row.id, "new_date", newBy), "It couldn't be moved.");
            }}
          >
            <label className="block">
              <span className={labelCls}>Or a new date</span>
              <input
                type="date"
                required
                value={newBy}
                onChange={(e) => setNewBy(e.target.value)}
                className={fieldCls}
              />
            </label>
            <Button size="sm" type="submit" disabled={busy !== null || !newBy}>
              New date
            </Button>
          </form>
        </div>
      )}
      {notice && <p className="mt-2 text-sm text-fg-muted break-words">{notice}</p>}
    </li>
  );
}

// ── Forget ─────────────────────────────────────────────────────────────────

function Forget({ onForgotten }: { onForgotten: (count: number) => void }) {
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const forget = async () => {
    setBusy(true);
    setError(null);
    try {
      const counts = await forgetPromises();
      setAsking(false);
      onForgotten(counts.promises);
    } catch (err) {
      setError(errorText(err, "Promises couldn't be forgotten."));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mt-10 border-t border-line pt-6">
      {asking ? (
        <div className="space-y-3" role="alertdialog" aria-label="Forget my promises">
          <p className="text-[15px] text-fg">
            This deletes every promise of yours, open and closed, and the promise cards still waiting for you. It
            can&apos;t be undone.
          </p>
          <div className="flex flex-wrap gap-2">
            <Button variant="danger" disabled={busy} onClick={() => void forget()}>
              {busy ? "Forgetting…" : "Forget them"}
            </Button>
            <Button variant="ghost" disabled={busy} onClick={() => setAsking(false)}>
              Cancel
            </Button>
          </div>
        </div>
      ) : (
        <Button variant="danger" onClick={() => setAsking(true)}>
          Forget my promises
        </Button>
      )}
      {error && <p className="mt-2 text-sm text-red-500 break-words">{error}</p>}
    </div>
  );
}

// ── The page ───────────────────────────────────────────────────────────────

function PromisesInner() {
  const searchParams = useSearchParams();
  // The promise a link names (Home's rows, Done for you): screen state only,
  // forwarded to the desk with the rest (lib/deskRedirect.ts).
  const focus = focusedId(searchParams.get("id"));
  const [page, setPage] = useState<PromisesPage | null | undefined>(undefined);
  const [error, setError] = useState<string | null>(null);
  const [checking, setChecking] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  // Promise cards waiting for your tap (one from an email has no chat reply).
  const [waiting, setWaiting] = useState<number[]>([]);
  const checkedOnOpen = useRef<number | null | undefined>(undefined);

  const reload = useCallback(async () => {
    try {
      const next = await getPromisesPage();
      setPage(next);
      setWaiting(next?.waiting_cards ?? []);
      setError(null);
    } catch (err) {
      setError(errorText(err, "Promises couldn't be loaded."));
    }
  }, []);

  // Check one promise now, then show the list as it stands after.
  const checkOne = useCallback(async (id: number) => {
    const after = await checkPromises(id);
    setPage({ enabled: after.enabled, promises: after.promises });
  }, []);

  // Read the list, then check once as the page opens (once per focused id,
  // however often React runs this): the focused promise first, then the rest
  // as the check's budget allows.
  useEffect(() => {
    if (checkedOnOpen.current === focus) return;
    checkedOnOpen.current = focus;
    void (async () => {
      await reload();
      setChecking(true);
      try {
        if (focus !== null) await checkPromises(focus).catch(() => undefined);
        const after = await checkPromises();
        setPage({ enabled: after.enabled, promises: after.promises });
      } catch {
        // Off for you, or the ERP didn't answer: the list as read stands.
      } finally {
        setChecking(false);
      }
    })();
  }, [focus, reload]);

  const rows = page?.promises ?? [];
  const live = rows.filter((r) => r.open);
  const closed = rows.filter((r) => !r.open);
  const enabled = page?.enabled ?? false;

  return (
    <>
      <div className="mb-6 max-w-2xl">
        <h1 className="text-2xl sm:text-3xl font-bold tracking-tight text-fg">Promises</h1>
        <p className="mt-2 text-[15px] text-fg-muted">
          What a customer promised to pay on an invoice, or a supplier to deliver on an order. Each is kept to its
          document and checked against the ERP as you. Only you see yours.
        </p>
      </div>

      {page === undefined && !error && <PageSpinner />}
      {error && (
        <div className="mb-4 rounded-xl border border-rose-500/30 bg-rose-500/10 px-4 py-3 text-[15px] text-rose-500">
          {error}
        </div>
      )}
      {page === null && (
        <p className="rounded-2xl border border-dashed border-line px-4 py-5 text-[15px] text-fg-muted">
          Promises aren&apos;t available to you on this server yet; ask whoever runs it.
        </p>
      )}

      {page && (
        <>
          {enabled ? (
            <div className="mb-6">
              <RecordForm
                onRecorded={(row) => {
                  setNotice(`Promise recorded on ${row.name}.`);
                  void reload();
                }}
              />
            </div>
          ) : (
            <p className="mb-6 text-sm text-fg-muted">
              Recording and checking promises isn&apos;t available to you on this server yet; ask whoever runs
              it. The promises you recorded are listed below.
            </p>
          )}
          {checking && <p className="mb-3 text-sm text-fg-muted">Checking against the ERP…</p>}
          {notice && (
            <p className="mb-3 text-sm text-fg-muted" role="status">
              {notice}
            </p>
          )}

          {waiting.length > 0 && (
            <section aria-labelledby="sec-waiting" className="mb-8">
              <h2 id="sec-waiting" className="mb-1 text-lg font-semibold text-fg">
                Waiting for you <span className="font-normal text-fg-muted">({waiting.length})</span>
              </h2>
              <p className="text-sm text-fg-muted">Nothing is recorded until you tap Record.</p>
              {waiting.map((id) => (
                <ChatPromiseCard key={id} id={id} />
              ))}
            </section>
          )}

          <section aria-labelledby="sec-open" className="mb-8">
            <h2 id="sec-open" className="mb-3 text-lg font-semibold text-fg">
              Open <span className="font-normal text-fg-muted">({live.length})</span>
            </h2>
            {live.length === 0 ? (
              <p className="rounded-2xl border border-dashed border-line px-4 py-5 text-[15px] text-fg-muted">
                No open promises.
              </p>
            ) : (
              <ul className="rounded-2xl border border-line bg-surface-elevated px-4 sm:px-5">
                {live.map((row) => (
                  <PromiseCard
                    key={row.id}
                    row={row}
                    enabled={enabled}
                    focused={row.id === focus}
                    onChanged={() => void reload()}
                    onCheck={checkOne}
                  />
                ))}
              </ul>
            )}
          </section>

          {closed.length > 0 && (
            <section aria-labelledby="sec-closed" className="mb-8">
              <h2 id="sec-closed" className="mb-3 text-lg font-semibold text-fg">
                Closed <span className="font-normal text-fg-muted">(last 12 months)</span>
              </h2>
              <ul className="rounded-2xl border border-line bg-surface-elevated px-4 sm:px-5">
                {closed.map((row) => (
                  <PromiseCard
                    key={row.id}
                    row={row}
                    enabled={enabled}
                    focused={row.id === focus}
                    onChanged={() => void reload()}
                    onCheck={checkOne}
                  />
                ))}
              </ul>
            </section>
          )}

          <Forget
            onForgotten={(count) => {
              setNotice(count === 1 ? "1 promise forgotten." : `${count} promises forgotten.`);
              void reload();
            }}
          />
        </>
      )}
    </>
  );
}

export default function PromisesRoute() {
  return (
    <div className="flex flex-col h-full bg-surface text-fg">
      <main className="flex-1 overflow-y-auto">
        <div className="max-w-3xl mx-auto px-4 sm:px-6 py-6 sm:py-8">
          <Suspense fallback={null}>
            <PromisesInner />
          </Suspense>
        </div>
      </main>
    </div>
  );
}
