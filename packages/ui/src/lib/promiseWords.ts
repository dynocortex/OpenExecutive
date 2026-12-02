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
  rows.push({ label: "From", value: view.source === "speaker" ? "What you said" : "The Record a promise form" });
  return rows;
}

/** The Record a promise form's button: what it records. */
export function recordLabel(maker: string): string {
  return maker === "supplier" ? "Record a promise to deliver" : "Record a promise to pay";
}
