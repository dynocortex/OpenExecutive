"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useState } from "react";

import { usePageCrumb } from "@/components/shell/PageCrumb";
import { getMeetingToPrepare, type MeetingDetail } from "@/lib/api";
import { isMeetingRef, meetingWhen, outsideLabel } from "@/lib/meetingsToPrepare";

// One of Home's meetings to prepare on a page of its own
// (/briefing/prepare/<ref>), as Home's panels are at /briefing/<panel>: what
// a host showing Home natively opens in its frame. It shows the meeting and
// who is outside the company, from the person's own calendar
// (GET /today/meetings/{ref}), and the parties they're linked to when there
// are any. The server answers only the meeting's own person; anyone else,
// or a meeting no longer on the calendar, sees that it isn't there.
export default function PrepareMeetingPage() {
  const params = useParams<{ ref: string }>();
  const raw = params?.ref ?? "";
  const ref = isMeetingRef(raw) ? raw : null;
  usePageCrumb("Prepare");
  // undefined while loading, null when it isn't there, a string on a failed read.
  const [detail, setDetail] = useState<MeetingDetail | null | string | undefined>(ref ? undefined : null);

  useEffect(() => {
    if (ref === null) return;
    const controller = new AbortController();
    getMeetingToPrepare(ref, controller.signal)
      .then(setDetail)
      .catch((e: unknown) => {
        if (!controller.signal.aborted) setDetail(e instanceof Error ? e.message : "That didn't load. Try again.");
      });
    return () => controller.abort();
  }, [ref]);

  return (
    <main className="mx-auto w-full max-w-3xl px-4 py-8 sm:px-6">
      <p className="mb-4 text-sm">
        <Link href="/" className="font-medium text-accent hover:underline">
          Home
        </Link>
      </p>
      {detail === undefined ? (
        <p className="text-[15px] text-fg-muted">Loading…</p>
      ) : detail === null ? (
        <p className="rounded-2xl border border-dashed border-line px-4 py-5 text-[15px] text-fg-muted">
          That meeting isn&apos;t on your calendar any more.
        </p>
      ) : typeof detail === "string" ? (
        <p className="rounded-2xl border border-line px-4 py-5 text-[15px] text-fg-muted">{detail}</p>
      ) : (
        <MeetingBody detail={detail} />
      )}
    </main>
  );
}

function MeetingBody({ detail }: { detail: MeetingDetail }) {
  const { meeting, attendees, parties } = detail;
  return (
    <article>
      <h1 className="mb-1 text-xl font-semibold text-fg break-words">{meeting.title}</h1>
      <p className="mb-6 text-sm text-fg-muted">
        <span className="tabular-nums">{meetingWhen(meeting, new Date())}</span> · {outsideLabel(meeting.outside)}
      </p>

      <section aria-labelledby="sec-outside" className="mb-6">
        <h2 id="sec-outside" className="mb-2 text-base font-semibold text-fg">
          Outside the company
        </h2>
        <ul className="rounded-2xl border border-line bg-surface-elevated px-4 sm:px-5">
          {attendees.map((a) => (
            <li key={a.email} className="border-t border-line py-3 first:border-t-0">
              {a.name && <p className="text-[15px] text-fg break-words">{a.name}</p>}
              <p className="text-sm text-fg-muted break-all">{a.email}</p>
            </li>
          ))}
        </ul>
      </section>

      {parties.length > 0 && (
        <section aria-labelledby="sec-parties" className="mb-6">
          <h2 id="sec-parties" className="mb-2 text-base font-semibold text-fg">
            In the ERP
          </h2>
          <ul className="rounded-2xl border border-line bg-surface-elevated px-4 sm:px-5">
            {parties.map((p) => (
              <li key={`${p.party_type}:${p.party}`} className="border-t border-line py-3 first:border-t-0">
                <p className="text-[15px] text-fg break-words">{p.title || p.party}</p>
                <p className="text-sm text-fg-muted">{p.party_type}</p>
              </li>
            ))}
          </ul>
        </section>
      )}
    </article>
  );
}
