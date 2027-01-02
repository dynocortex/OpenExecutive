"use client";

import { useErpnextRecord, type OpensRecord } from "@/components/useErpnextRecord";
import type { EvidenceTable } from "@/lib/api";
import { evidenceCellText, evidenceRecord } from "@/lib/evidenceCells";

// What moved: the records behind an ERP alert, as ERPNext sent them
// (GET /today's `evidence`), or behind a dispute card (GET /erpnext/drafts),
// under its own title. Every cell is rendered as plain text; a `doc` cell's
// text is a link to the record when one can be made (lib/erpnextLinks.ts).
export default function WhatMoved({ tables, title = "What moved" }: { tables: EvidenceTable[]; title?: string }) {
  const opens = useErpnextRecord();
  if (tables.length === 0) return null;
  return (
    <div className="mt-3 space-y-3">
      <div className="text-xs font-semibold uppercase tracking-wide text-fg-subtle">{title}</div>
      {tables.map((table, t) => (
        <div key={t} className="overflow-x-auto">
          <div className="mb-1 text-sm font-medium text-fg">{table.heading}</div>
          <table className="w-full text-sm text-fg-muted">
            <thead>
              <tr className="border-b border-line text-left text-xs text-fg-subtle">
                {table.columns.map((c) => (
                  <th
                    key={c.key}
                    scope="col"
                    className={`px-2 py-1 font-medium ${c.type === "text" || c.type === "doc" ? "" : "text-right"}`}
                  >
                    {c.label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {table.rows.map((row, r) => (
                <tr key={r} className="border-b border-line/50 last:border-0">
                  {table.columns.map((c) => (
                    <td
                      key={c.key}
                      className={`px-2 py-1 break-words ${
                        c.type === "text" || c.type === "doc" ? "" : "text-right tabular-nums whitespace-nowrap"
                      }`}
                    >
                      <Cell
                        text={evidenceCellText(c.type, row[c.key], table.currency)}
                        opens={opens(evidenceRecord(c.type, row[c.key]))}
                      />
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ))}
    </div>
  );
}

function Cell({ text, opens }: { text: string; opens: OpensRecord | null }) {
  if (!opens) return <>{text}</>;
  const { href, openInHost } = opens;
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      onClick={(event) => {
        // A click asking for a new tab or window gets one.
        if (!openInHost || event.button !== 0) return;
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        openInHost();
      }}
      className="text-accent hover:underline"
    >
      {text}
    </a>
  );
}
