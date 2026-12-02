"use client";

// Party links on the People page (people/party_links.py, people/party_cards.py):
// your own cards asking which ERPNext customer or supplier a web domain is,
// and Forget my links; on a contact's page, their link and setting it by
// hand. Yours alone: nothing shows when links aren't on for you.

import { useEffect, useState } from "react";

import Button from "@/components/ui/Button";
import {
  answerPartyCard,
  dismissPartyCard,
  forgetPartyLinks,
  getContactPartyLink,
  getPartyLinks,
  setContactPartyLink,
  type ContactPartyLink,
  type PartyCard,
  type PartyLinks,
} from "@/lib/api";
import { cardQuestion, cardSource, linkLine, partyKind, partyValue } from "@/lib/partyLinks";

function CardRow({ card, onDone }: { card: PartyCard; onDone: () => void }) {
  const [ticked, setTicked] = useState<Set<number>>(new Set());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const several = card.parties.length > 1;
  const run = (action: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    action().then(onDone, (e: Error) => {
      setError(e.message);
      setBusy(false);
    });
  };
  const toggle = (i: number) =>
    setTicked((prev) => {
      const next = new Set(prev);
      if (next.has(i)) next.delete(i);
      else next.add(i);
      return next;
    });
  return (
    <li className="py-3 border-t border-line first:border-t-0">
      <p className="text-[15px] font-semibold text-fg">{cardQuestion(card)}</p>
      <p className="text-sm text-fg-muted mt-0.5">{cardSource(card)}</p>
      {several && (
        <fieldset className="mt-2 space-y-1">
          <legend className="sr-only">{cardQuestion(card)}</legend>
          {card.parties.map((p, i) => (
            <label key={partyValue(p)} className="flex items-center gap-2 text-[15px] text-fg">
              <input type="checkbox" checked={ticked.has(i)} onChange={() => toggle(i)} disabled={busy} />
              <span>
                {p.title} <span className="text-fg-muted">({partyKind(p)})</span>
              </span>
            </label>
          ))}
        </fieldset>
      )}
      <div className="mt-2 flex flex-wrap gap-2">
        {several ? (
          <>
            <Button
              variant="primary"
              disabled={busy || ticked.size === 0}
              onClick={() => run(() => answerPartyCard(card.decision_id, [...ticked].sort((a, b) => a - b)))}
            >
              Save
            </Button>
            <Button variant="secondary" disabled={busy} onClick={() => run(() => answerPartyCard(card.decision_id, []))}>
              None of them
            </Button>
          </>
        ) : (
          <>
            <Button variant="primary" disabled={busy} onClick={() => run(() => answerPartyCard(card.decision_id))}>
              Yes
            </Button>
            <Button variant="secondary" disabled={busy} onClick={() => run(() => dismissPartyCard(card.decision_id))}>
              No
            </Button>
          </>
        )}
      </div>
      {error && <p className="text-sm text-rose-500 mt-1">{error}</p>}
    </li>
  );
}

/** The People page's card: hidden unless links are on for you. */
export function PartyLinksCard() {
  const [data, setData] = useState<PartyLinks | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const load = () => {
    getPartyLinks().then(setData, () => setData(null));
  };
  useEffect(load, []);
  if (!data) return null;
  const forget = () => {
    forgetPartyLinks().then(
      () => {
        setConfirming(false);
        load();
      },
      (e: Error) => setError(e.message),
    );
  };
  return (
    <section className="rounded-2xl border border-line bg-surface-elevated p-5 mb-4" aria-label="Your ERPNext links">
      <h2 className="text-[17px] font-bold text-fg">Your customers and suppliers</h2>
      <p className="text-sm text-fg-muted mt-1">
        Mail from a customer&apos;s or supplier&apos;s web domain is labelled with them, as a hint, never proof of who
        wrote. Only you see these.
      </p>
      {data.cards.length > 0 && (
        <ul className="mt-3">
          {data.cards.map((card) => (
            <CardRow key={card.decision_id} card={card} onDone={load} />
          ))}
        </ul>
      )}
      <div className="mt-3">
        {confirming ? (
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm text-fg">Delete your list, links and answers?</span>
            <Button variant="danger" onClick={forget}>
              Forget them
            </Button>
            <Button variant="secondary" onClick={() => setConfirming(false)}>
              Keep them
            </Button>
          </div>
        ) : (
          <Button variant="secondary" onClick={() => setConfirming(true)}>
            Forget my links
          </Button>
        )}
        {error && <p className="text-sm text-rose-500 mt-1">{error}</p>}
      </div>
    </section>
  );
}

/** A contact's link on their page (the principal's contacts only). */
export function ContactPartyLinkLine({ personId }: { personId: number }) {
  const [data, setData] = useState<ContactPartyLink | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = () => {
    getContactPartyLink(personId).then(setData, () => setData(null));
  };
  useEffect(load, [personId]);
  if (!data) return null;
  const choose = (value: string) => {
    const party = data.choices.find((p) => partyValue(p) === value) ?? null;
    setContactPartyLink(personId, party).then(load, (e: Error) => setError(e.message));
  };
  return (
    <div className="mt-3 text-[15px]">
      <p className="text-fg">{linkLine(data.link, data.source)}</p>
      {data.choices.length > 0 && (
        <label className="mt-1 flex items-center gap-2 text-sm text-fg-muted">
          Set by hand
          <select
            className="rounded-lg border border-line bg-surface px-2 py-1 text-fg"
            value={data.source === "confirmed" && data.link ? partyValue(data.link) : ""}
            onChange={(e) => choose(e.target.value)}
          >
            <option value="">By web domain</option>
            {data.choices.map((p) => (
              <option key={partyValue(p)} value={partyValue(p)}>
                {p.title}
              </option>
            ))}
          </select>
        </label>
      )}
      {error && <p className="text-sm text-rose-500 mt-1">{error}</p>}
    </div>
  );
}
