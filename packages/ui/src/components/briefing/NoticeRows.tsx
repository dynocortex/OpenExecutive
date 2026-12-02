"use client";

import Link from "next/link";
import { useState } from "react";

import Button from "@/components/ui/Button";
import { dismissNoticeRow, reopenNoticeRow, takeNoticeRow, type NoticeRow } from "@/lib/api";
import {
  cardPage,
  DISMISS_LABEL,
  DISMISS_TITLE,
  DISMISSED_LABEL,
  OPEN_CARD_LABEL,
  REOPEN_LABEL,
  REOPEN_TITLE,
  ROW_FAILED,
  ROW_GONE,
  rowOutcome,
  TAKE_LABEL,
  TAKE_TITLE,
  withLocal,
} from "@/lib/noticeRows";

// A watch job's notice for its own reader (GET /today's `rows`): each row
// with Dismiss, "don't remind me about this one", or, once dismissed,
// greyed with Reopen. A dismissed row stays here until the job's next run
// leaves it out of the notice (lib/noticeRows.ts).
export default function NoticeRows({
  alertId,
  rows,
  onChanged,
}: {
  alertId: number;
  rows: NoticeRow[];
  // Reload the card (a 409: what it shows is out of date).
  onChanged?: () => void;
}) {
  const [local, setLocal] = useState<Record<string, boolean>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  // The card a take left (or found waiting), by row.
  const [cards, setCards] = useState<Record<string, number>>({});

  async function take(row: string) {
    setBusy(row);
    setNote(null);
    try {
      const { status, decision_id, message } = await takeNoticeRow(alertId, row);
      if (decision_id !== undefined) setCards((prev) => ({ ...prev, [row]: decision_id }));
      else if (status === 404) setNote(ROW_GONE);
      else if (status === 409 && !message) onChanged?.();
      else setNote(message ?? ROW_FAILED);
    } catch {
      setNote(ROW_FAILED);
    } finally {
      setBusy(null);
    }
  }

  async function change(row: string, dismiss: boolean) {
    setBusy(row);
    setNote(null);
    try {
      const status = dismiss ? await dismissNoticeRow(alertId, row) : await reopenNoticeRow(alertId, row);
      const outcome = rowOutcome(status);
      if (outcome === "done") setLocal((prev) => ({ ...prev, [row]: dismiss }));
      else if (outcome === "gone") setNote(ROW_GONE);
      else if (outcome === "refresh") onChanged?.();
      else setNote(ROW_FAILED);
    } catch {
      setNote(ROW_FAILED);
    } finally {
      setBusy(null);
    }
  }

  const shown = withLocal(rows, local);
  if (shown.length === 0) return null;
  return (
    <div className="mt-3 space-y-1.5">
      <ul className="space-y-1.5">
        {shown.map((r) => (
          <li key={r.row} className="flex items-center justify-between gap-3 text-sm">
            <span className={r.dismissed ? "text-fg-subtle line-through" : "text-fg"}>{r.label || "A document"}</span>
            {r.dismissed ? (
              <span className="inline-flex items-center gap-1.5 text-fg-subtle">
                {DISMISSED_LABEL} ·
                <Button
                  variant="ghost"
                  size="sm"
                  title={REOPEN_TITLE}
                  disabled={busy !== null}
                  onClick={() => change(r.row, false)}
                >
                  {REOPEN_LABEL}
                </Button>
              </span>
            ) : (
              <span className="inline-flex items-center gap-1.5">
                {(cards[r.row] ?? r.card_id) != null ? (
                  <Link className="text-sm font-semibold text-accent hover:underline" href={cardPage((cards[r.row] ?? r.card_id) as number)}>
                    {OPEN_CARD_LABEL}
                  </Link>
                ) : (
                  r.take && (
                    <Button
                      variant="secondary"
                      size="sm"
                      title={TAKE_TITLE}
                      disabled={busy !== null}
                      onClick={() => take(r.row)}
                    >
                      {TAKE_LABEL}
                    </Button>
                  )
                )}
                <Button
                  variant="ghost"
                  size="sm"
                  title={DISMISS_TITLE}
                  disabled={busy !== null}
                  onClick={() => change(r.row, true)}
                >
                  {DISMISS_LABEL}
                </Button>
              </span>
            )}
          </li>
        ))}
      </ul>
      {note && <p className="text-sm text-fg-muted" role="status">{note}</p>}
    </div>
  );
}
