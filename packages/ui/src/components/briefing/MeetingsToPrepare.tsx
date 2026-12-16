"use client";

import Link from "next/link";

import type { MeetingItem } from "@/lib/api";
import { briefPath, isMeetingRef, meetingWhen, outsideLabel, preparePath } from "@/lib/meetingsToPrepare";

import { buttonClass } from "../ui/Button";

// Meetings to prepare on Home: your own meetings with someone outside the
// company, today's still ahead and tomorrow's (GET /today
// `meetings_to_prepare`). Each opens its own page, which shows who is
// outside and prepares its brief from the ERP; once prepared, Open goes to
// the brief's conversation. Titles are calendar text: rendered as text,
// never as markup.

export const MEETINGS_TO_PREPARE_ID = "meetings-to-prepare";

export default function MeetingsToPrepare({ items, now }: { items: MeetingItem[]; now?: Date }) {
  const rows = items.filter((m) => isMeetingRef(m.ref));
  if (rows.length === 0) return null;
  const at = now ?? new Date();
  return (
    <section id={MEETINGS_TO_PREPARE_ID} aria-labelledby="sec-meetings-to-prepare" className="mb-8 scroll-mt-4">
      <h2 id="sec-meetings-to-prepare" className="mb-3 text-lg font-semibold text-fg">
        Meetings to prepare
      </h2>
      <ul className="rounded-2xl border border-line bg-surface-elevated px-4 sm:px-5">
        {rows.map((m) => (
          <li key={m.ref} className="flex flex-wrap items-center gap-x-3 gap-y-2 border-t border-line py-3 first:border-t-0">
            <div className="min-w-0 flex-1">
              <p className="text-[15px] text-fg break-words">{m.title}</p>
              <p className="text-sm text-fg-muted">
                <span className="tabular-nums">{meetingWhen(m, at)}</span> · {outsideLabel(m.outside)}
              </p>
            </div>
            <MeetingActions item={m} />
          </li>
        ))}
      </ul>
    </section>
  );
}

// Prepare opens the meeting's page; once its brief is made, Open goes to the
// brief's conversation first, and Prepare stays for another party or company.
function MeetingActions({ item }: { item: MeetingItem }) {
  const brief = briefPath(item);
  if (!brief) {
    return (
      <Link href={preparePath(item.ref)} className={buttonClass("secondary", "sm")}>
        Prepare
      </Link>
    );
  }
  return (
    <span className="flex items-center gap-2">
      <Link href={brief} className={buttonClass("secondary", "sm")}>
        Open
      </Link>
      <Link href={preparePath(item.ref)} className={buttonClass("ghost", "sm")}>
        Prepare again
      </Link>
    </span>
  );
}
