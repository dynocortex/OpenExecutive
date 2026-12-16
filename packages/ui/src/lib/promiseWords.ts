// What promise cards and lines say (components/PromiseCards.tsx). Plain
// functions, so their words are tested on their own (scripts/promiseWords.test.mjs).

export interface PromiseLineInput {
  kind: "pay" | "deliver";
  amount: number | null;
  currency: string | null;
  lines: number | null;
  by: string;
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** A YYYY-MM-DD day as "Dec 5"; anything else as it is. */
export function shortDay(day: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(day);
  if (!m) return day;
  const month = MONTHS[Number(m[2]) - 1];
  return month ? `${month} ${Number(m[3])}` : day;
}

/** An amount with two decimals and thousands separators, and its currency. */
export function money(amount: number, currency: string | null): string {
  const shown = amount.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return currency ? `${shown} ${currency}` : shown;
}

/** The promise line (Customer promised / Supplier promised) on your own card. */
export function yourPromiseLine(p: PromiseLineInput): string {
  const by = shortDay(p.by);
  if (p.kind === "pay") {
    return p.amount !== null ? `Customer promised: ${money(p.amount, p.currency)} by ${by}` : `Customer promised: everything outstanding by ${by}`;
  }
  const n = p.lines ?? 0;
  return `Supplier promised: ${n} ${n === 1 ? "line" : "lines"} delivered by ${by}`;
}

/** What a promise card would keep, as label and value pairs. */
export function promiseCardRows(view: {
  doctype?: string | null;
  name?: string | null;
  maker?: string | null;
  party?: string | null;
  amount?: number | null;
  lines?: string[] | null;
  by?: string | null;
  source?: string | null;
}): { label: string; value: string }[] {
  const rows: { label: string; value: string }[] = [];
  const pay = view.doctype === "Sales Invoice";
  if (view.party) rows.push({ label: pay ? "Customer" : "Supplier", value: view.party });
  if (view.name) rows.push({ label: pay ? "Invoice" : "Order", value: view.name });
  if (pay) {
    rows.push({
      label: "Amount",
      value: typeof view.amount === "number" ? money(view.amount, null) : "Everything outstanding",
    });
  } else {
    const lines = view.lines ?? [];
    rows.push({ label: "Lines", value: lines.length ? lines.join(", ") : "Every line still to receive" });
  }
  if (view.by) rows.push({ label: "By", value: shortDay(view.by) });
  const from =
    view.source === "speaker" ? "What you said" : view.source === "mail" ? "Their email to you" : "The Record a promise form";
  rows.push({ label: "From", value: from });
  return rows;
}

/** The Record a promise form's button: what it records. */
export function recordLabel(maker: string): string {
  return maker === "supplier" ? "Record a promise to deliver" : "Record a promise to pay";
}

// ── Home and the Promises page ─────────────────────────────────────────────

export interface PromiseHomeInput {
  state: "open" | "due" | "missed";
  kind: "pay" | "deliver";
  party: string;
  name: string;
  amount: number | null;
  currency: string | null;
  lines: number | null;
  by: string;
  outstanding: number | null;
  checked_at: string | null;
}

/** "8,320.00 USD" to pay, "2 lines" to deliver. */
export function promisedWhat(p: { kind: "pay" | "deliver"; amount: number | null; currency: string | null; lines: number | null }): string {
  if (p.kind === "pay") return p.amount !== null ? money(p.amount, p.currency) : "everything outstanding";
  const n = p.lines ?? 0;
  return `${n} ${n === 1 ? "line" : "lines"}`;
}

/** An ISO time as "Dec 8, 09:14" in `timeZone` (the browser's when left out). */
export function checkedLabel(iso: string, timeZone?: string): string {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return "";
  const parts = new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
    timeZone,
  }).formatToParts(at);
  const part = (type: string) => parts.find((x) => x.type === type)?.value ?? "";
  return `${part("month")} ${part("day")}, ${part("hour")}:${part("minute")}`;
}

/** Who promised, and on which document: "Metro Transit Works, ACC-SINV-1". */
export function promiseWho(p: { party: string; name: string }): string {
  return p.party ? `${p.party}, ${p.name}` : p.name;
}

/** A promise's line on Home, the same words as on its cards
 *  ("Customer promised: 8,320.00 USD by Dec 5"); the chip beside it says
 *  whether it is due or not kept. */
export function promiseHomeLine(p: PromiseHomeInput): string {
  return yourPromiseLine(p);
}

/** What the last check found still to come, or that none has run. */
export function promiseCheckLine(p: PromiseHomeInput, timeZone?: string): string {
  if (!p.checked_at) return p.state === "open" ? "" : "Not checked yet.";
  const when = checkedLabel(p.checked_at, timeZone);
  if (p.kind === "pay" && p.outstanding !== null) {
    return `${money(p.outstanding, p.currency)} still outstanding (checked ${when}).`;
  }
  return `Checked ${when}.`;
}

/** Home's split: the missed and due ones to list, and how many open ones
 *  wait on nobody yet (the total counts those beyond the ten listed). */
export function homePromises<T extends { state: string }>(items: T[], total: number): { listed: T[]; rest: number } {
  const listed = items.filter((p) => p.state === "missed" || p.state === "due");
  return { listed, rest: Math.max(0, total - listed.length) };
}

/** "1 more open promise", "3 more open promises", or "" for none. When
 *  nothing is listed above it, without "more". */
export function restLine(rest: number, listedAny: boolean): string {
  if (rest <= 0) return "";
  const noun = rest === 1 ? "promise" : "promises";
  return listedAny ? `${rest} more open ${noun}` : `${rest} open ${noun}, none due yet`;
}

/** The Promises page's word for where a promise stands. */
export function promiseStateLabel(p: { state: string; reason?: string; doctype?: string }): string {
  switch (p.state) {
    case "open":
      return "Open";
    case "missed":
      return "Not kept";
    case "kept":
      return "Kept";
    case "kept_late":
      return "Kept late";
    case "credited":
      return "Credited";
    case "canceled":
      if (p.reason === "order_closed") return "Order closed";
      return p.doctype === "Purchase Order" ? "Order canceled" : "Invoice canceled";
    case "gone":
      return p.reason === "demo_reset" ? "Demo reset" : "Gone from the ERP";
    case "closed_by_owner":
      return p.reason === "owner_kept"
        ? "You closed it: kept"
        : p.reason === "recorded_in_error"
          ? "You closed it: recorded in error"
          : "You closed it: not needed";
    case "replaced":
      return "Replaced by a new date";
    case "expired":
      return "Ended without a check";
    default:
      return p.state;
  }
}

/** The Promises page's terms line, the same words as on its cards
 *  ("Customer promised: 8,320.00 USD by Dec 5"). */
export function promiseTerms(p: {
  doctype: string;
  amount: number | null;
  currency: string;
  lines?: { item: string; qty: number }[];
  by: string;
}): string {
  const pay = p.doctype === "Sales Invoice";
  return yourPromiseLine({
    kind: pay ? "pay" : "deliver",
    amount: pay ? p.amount : null,
    currency: pay ? p.currency || null : null,
    lines: pay ? null : (p.lines?.length ?? 0),
    by: p.by,
  });
}

/** The ?id= a link to the Promises page names, or null. */
export function focusedId(raw: string | null): number | null {
  if (!raw || !/^[1-9][0-9]{0,15}$/.test(raw)) return null;
  return Number(raw);
}
