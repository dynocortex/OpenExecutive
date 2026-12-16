"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { type FormEvent, useEffect, useState } from "react";

import { usePageCrumb } from "@/components/shell/PageCrumb";
import Button, { buttonClass } from "@/components/ui/Button";
import {
  getMeetingToPrepare,
  type MeetingDetail,
  type PartyFound,
  type PartyType,
  type PreparedBrief,
  prepareMeetingBrief,
  searchMeetingParties,
} from "@/lib/api";
import { briefPath, isMeetingRef, meetingWhen, outsideLabel, partyKind, searchText } from "@/lib/meetingsToPrepare";
import { PageSpinner } from "@/components/ui/Spinner";

// One of Home's meetings to prepare on a page of its own
// (/briefing/prepare/<ref>), as Home's panels are at /briefing/<panel>: what
// a host showing Home natively opens in its frame. It shows the meeting and
// who is outside the company, from the person's own calendar
// (GET /today/meetings/{ref}), and the parties they're linked to when there
// are any. The server answers only the meeting's own person; anyone else,
// or a meeting no longer on the calendar, sees that it isn't there.
//
// Prepare: the person picks the party (a linked one, or one they find by
// name, POST /today/meetings/parties, searched in the ERP as them), then
// Prepare makes its brief from the ERP into a new conversation of theirs
// (POST /today/meetings/{ref}/prepare) and opens it. When the party also has
// documents with other companies, the page offers "Prepare for <company>"
// for each instead of leaving at once. Every name here is the ERP's or the
// calendar's text: shown as text, never as markup.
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
        <PageSpinner />
      ) : detail === null || ref === null ? (
        <p className="rounded-2xl border border-dashed border-line px-4 py-5 text-[15px] text-fg-muted">
          That meeting isn&apos;t on your calendar any more.
        </p>
      ) : typeof detail === "string" ? (
        <p className="rounded-2xl border border-line px-4 py-5 text-[15px] text-fg-muted">{detail}</p>
      ) : (
        <MeetingBody detail={detail} meetingRef={ref} />
      )}
    </main>
  );
}

interface Choice {
  party_type: PartyType;
  party: string;
  title: string;
}

function MeetingBody({ detail, meetingRef }: { detail: MeetingDetail; meetingRef: string }) {
  const { meeting, attendees, parties } = detail;
  const [choice, setChoice] = useState<Choice | null>(null);
  const earlier = briefPath(meeting);
  return (
    <article>
      <h1 className="mb-1 text-xl font-semibold text-fg break-words">{meeting.title}</h1>
      <p className="mb-6 text-sm text-fg-muted">
        <span className="tabular-nums">{meetingWhen(meeting, new Date())}</span> · {outsideLabel(meeting.outside)}
      </p>

      {earlier && (
        <p className="mb-6 rounded-2xl border border-line bg-surface-elevated px-4 py-3 text-[15px] text-fg sm:px-5">
          You prepared a brief for this meeting.{" "}
          <Link href={earlier} className="font-medium text-accent hover:underline">
            Open it
          </Link>
        </p>
      )}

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

      <section aria-labelledby="sec-parties" className="mb-6">
        <h2 id="sec-parties" className="mb-1 text-base font-semibold text-fg">
          Who is it with in the ERP?
        </h2>
        <p className="mb-3 text-sm text-fg-muted">
          Pick the customer or supplier. The brief reads only what you can see in the ERP.
        </p>
        {parties.length > 0 && (
          <ul className="mb-3 rounded-2xl border border-line bg-surface-elevated px-4 sm:px-5">
            {parties.map((p) => (
              <PartyRow
                key={`${p.party_type}:${p.party}`}
                party={{ party_type: p.party_type as PartyType, party: p.party, title: p.title || p.party }}
                chosen={choice}
                onChoose={setChoice}
              />
            ))}
          </ul>
        )}
        <PartyPicker meetingRef={meetingRef} chosen={choice} onChoose={setChoice} />
      </section>

      {choice && <PrepareBox key={`${choice.party_type}:${choice.party}`} meetingRef={meetingRef} choice={choice} />}
    </article>
  );
}

function PartyRow({
  party,
  chosen,
  onChoose,
}: {
  party: Choice;
  chosen: Choice | null;
  onChoose: (c: Choice) => void;
}) {
  const selected = chosen?.party === party.party && chosen.party_type === party.party_type;
  return (
    <li className="flex flex-wrap items-center gap-x-3 gap-y-2 border-t border-line py-3 first:border-t-0">
      <div className="min-w-0 flex-1">
        <p className="text-[15px] text-fg break-words">{party.title}</p>
        <p className="text-sm text-fg-muted">A {partyKind(party.party_type)} in the ERP</p>
      </div>
      <Button
        size="sm"
        variant={selected ? "primary" : "secondary"}
        aria-pressed={selected}
        onClick={() => onChoose(party)}
      >
        {selected ? "Chosen" : "Choose"}
      </Button>
    </li>
  );
}

function PartyPicker({
  meetingRef,
  chosen,
  onChoose,
}: {
  meetingRef: string;
  chosen: Choice | null;
  onChoose: (c: Choice) => void;
}) {
  const [text, setText] = useState("");
  const [kind, setKind] = useState<"" | PartyType>("");
  const [found, setFound] = useState<PartyFound[] | null>(null);
  const [more, setMore] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function search(e: FormEvent) {
    e.preventDefault();
    const q = searchText(text);
    if (q === null) {
      setError("Type 3 to 60 letters of the name.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const out = await searchMeetingParties(meetingRef, q, kind || undefined);
      setFound(out.parties);
      setMore(out.truncated);
    } catch (err: unknown) {
      setFound(null);
      setError(err instanceof Error ? err.message : "The search didn't work. Try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div>
      <form onSubmit={search} className="flex flex-wrap items-center gap-2">
        <label htmlFor="party-search" className="sr-only">
          Name of the customer or supplier
        </label>
        <input
          id="party-search"
          value={text}
          onChange={(e) => setText(e.target.value)}
          maxLength={60}
          placeholder="Find by name"
          className="h-9 min-w-0 flex-1 rounded-xl border border-line bg-surface px-3 text-sm text-fg"
        />
        <label htmlFor="party-kind" className="sr-only">
          Customer or supplier
        </label>
        <select
          id="party-kind"
          value={kind}
          onChange={(e) => setKind(e.target.value as "" | PartyType)}
          className="h-9 rounded-xl border border-line bg-surface px-2 text-sm text-fg"
        >
          <option value="">Customers and suppliers</option>
          <option value="Customer">Customers</option>
          <option value="Supplier">Suppliers</option>
        </select>
        <Button type="submit" size="sm" disabled={busy}>
          {busy ? "Searching…" : "Search"}
        </Button>
      </form>
      {error && (
        <p role="alert" className="mt-2 text-sm text-rose-500">
          {error}
        </p>
      )}
      {found !== null &&
        (found.length === 0 ? (
          <p className="mt-3 text-sm text-fg-muted">Nothing you can read in the ERP has that name.</p>
        ) : (
          <ul className="mt-3 rounded-2xl border border-line bg-surface-elevated px-4 sm:px-5">
            {found.map((p) => (
              <PartyRow
                key={`${p.party_type}:${p.party}`}
                party={{ party_type: p.party_type, party: p.party, title: p.title || p.party }}
                chosen={chosen}
                onChoose={onChoose}
              />
            ))}
          </ul>
        ))}
      {more && <p className="mt-2 text-sm text-fg-muted">More names match. Type more of the name to narrow it.</p>}
    </div>
  );
}

// Keyed by the choice, so another party starts afresh.
function PrepareBox({ meetingRef, choice }: { meetingRef: string; choice: Choice }) {
  const router = useRouter();
  // The company being prepared for ("" for the ERP's own pick), or null.
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [made, setMade] = useState<PreparedBrief[]>([]);

  async function press(company?: string) {
    setBusy(company ?? "");
    setError(null);
    try {
      const brief = await prepareMeetingBrief(meetingRef, {
        party_type: choice.party_type,
        party: choice.party,
        ...(company ? { company } : {}),
      });
      if (made.length === 0 && brief.other_companies.length === 0) {
        router.push(brief.href);
        return;
      }
      setMade((prior) => [...prior, brief]);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "The brief couldn't be prepared. Try again in a moment.");
    } finally {
      setBusy(null);
    }
  }

  const done = new Set(made.map((b) => b.company));
  const others = Array.from(new Set(made.flatMap((b) => b.other_companies))).filter((c) => !done.has(c));
  return (
    <section aria-labelledby="sec-prepare" className="rounded-2xl border border-line bg-surface-elevated px-4 py-4 sm:px-5">
      <h2 id="sec-prepare" className="mb-1 text-base font-semibold text-fg break-words">
        {choice.title}
      </h2>
      <p className="mb-3 text-sm text-fg-muted">
        A one-page brief from the ERP: what is open with this {partyKind(choice.party_type)}, as you can see it. It
        opens as a new conversation of your own.
      </p>
      {made.length === 0 ? (
        <Button variant="primary" disabled={busy !== null} onClick={() => void press()}>
          {busy !== null ? "Preparing…" : "Prepare"}
        </Button>
      ) : (
        <ul className="mb-3 space-y-2">
          {made.map((b) => (
            <li key={b.conversation_id} className="flex flex-wrap items-center gap-2 text-[15px] text-fg">
              <span className="break-words">The brief for {b.company} is ready.</span>
              <Link href={b.href} className={buttonClass("primary", "sm")}>
                Open
              </Link>
            </li>
          ))}
        </ul>
      )}
      {others.length > 0 && (
        <div className="flex flex-wrap gap-2">
          {others.map((company) => (
            <Button key={company} size="sm" disabled={busy !== null} onClick={() => void press(company)}>
              {busy === company ? "Preparing…" : `Prepare for ${company}`}
            </Button>
          ))}
        </div>
      )}
      {error && (
        <p role="alert" className="mt-3 text-sm text-rose-500">
          {error}
        </p>
      )}
    </section>
  );
}
