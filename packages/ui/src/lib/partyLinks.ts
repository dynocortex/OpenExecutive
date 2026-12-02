// How party links read on the People page (people/party_links.py,
// people/party_cards.py): the confirm card's question, and how a contact's
// link is described. Plain functions, so scripts/partyLinks.test.mjs can
// check the wording.

import type { PartyCard, PartyRef } from "./api";

const KIND: Record<string, string> = { Customer: "a customer", Supplier: "a supplier" };

/** "a customer in ERPNext", "a supplier in ERPNext". */
export function partyKind(party: PartyRef): string {
  return `${KIND[party.party_type] ?? "a party"} in ERPNext`;
}

/** The card's question: one party asks yes or no, several ask which. */
export function cardQuestion(card: PartyCard): string {
  if (card.parties.length === 1) {
    return `Is ${card.domain} ${card.parties[0].title}?`;
  }
  return `Which of these is ${card.domain}?`;
}

/** Where the domain was met: a contact's name, else only the domain. */
export function cardSource(card: PartyCard): string {
  const one = card.parties.length === 1 ? ` (${partyKind(card.parties[0])})` : "";
  return card.met_through
    ? `You correspond with ${card.met_through} at this domain${one}.`
    : `Someone you correspond with writes from this domain${one}.`;
}

/** A contact's link as their page shows it. */
export function linkLine(link: PartyRef | null, source: string): string {
  if (!link) return "Not linked to a customer or supplier in ERPNext.";
  const how = source === "confirmed" ? "confirmed" : "by web domain";
  return `${link.title}, ${partyKind(link)} (${how}).`;
}

/** The value a link's picker uses for a party. */
export function partyValue(party: PartyRef): string {
  return `${party.party_type}\u001f${party.party_name}`;
}
