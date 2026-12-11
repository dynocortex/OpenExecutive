"""Routes for party links (``people.party_links``, ``people.party_cards``):
the caller's own links to ERPNext customers and suppliers, by web domain.

- ``GET /party-links`` — whether links are on for the caller, when their
  list was last read, and their confirm cards waiting.
- ``POST /party-links/forget`` — Forget my links: their list, links and
  answers.
- ``GET /people/{person_id}/party-link`` — a contact's link, and the parties
  on the caller's own list to set it by hand from (the principal's
  contacts only).
- ``PUT /people/{person_id}/party-link`` — set it by hand from that list, or
  clear it with ``null``.

The cards themselves are answered through ``POST /decisions/{id}/approve``
(``edits.ticked``: the parties that are the domain's, ``[]`` for none, which
is No); ``/reject`` only closes a card, answering nothing.

Everything here is the caller's own: every route answers only for them, and
404 when links aren't on for them, or for a contact that isn't the
principal's, so nobody learns there is anything here. Writes need the
request proven theirs (``party_links.request_is_theirs``).
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from openexecutive.people import party_cards, party_links

router = APIRouter()

def _gone() -> HTTPException:
    # A fresh one each time: a shared exception would keep every raise's
    # traceback (and its request) alive.
    return HTTPException(status_code=404, detail="Not found")


class PartyOut(BaseModel):
    party_type: str
    party_name: str
    title: str


class PartyCardOut(BaseModel):
    decision_id: int
    domain: str
    parties: list[PartyOut]
    met_through: str
    created_at: str


class PartyLinksOut(BaseModel):
    read_at: str | None
    cards: list[PartyCardOut]


class ContactLinkOut(BaseModel):
    link: PartyOut | None
    # "confirmed" for a link set by hand; else a match by web domain.
    source: str
    choices: list[PartyOut]


class ContactLinkIn(BaseModel):
    party_type: str
    party_name: str


def _caller(request: Request) -> tuple[Any, Any]:
    """The caller's People row and their verified caller, or 404."""
    from openexecutive.api import caller as api_caller
    from openexecutive.api.routes.chat import _resolve_caller_person_id
    from openexecutive.people.store import get_person

    person_id = _resolve_caller_person_id(request)
    person = get_person(person_id) if person_id is not None else None
    if person is None or person.id is None or not party_links.in_use(int(person.id)):
        raise _gone()
    return person, api_caller.caller(request)


def _theirs(person: Any, caller: Any) -> None:
    if not party_links.request_is_theirs(person, caller):
        raise HTTPException(status_code=403, detail="Only you can change your own links.")


def _read_at(person_id: int) -> str | None:
    with party_links._conn() as conn:
        row = conn.execute("SELECT read_at FROM party_list_reads WHERE person_id = ?", (person_id,)).fetchone()
    return row["read_at"] if row else None


@router.get("/party-links", response_model=PartyLinksOut)
async def get_party_links(request: Request) -> PartyLinksOut:
    person, _caller_row = await asyncio.to_thread(_caller, request)

    def read() -> PartyLinksOut:
        cards = []
        for card in party_cards.open_cards(int(person.id)):
            payload = party_cards._payload(card)
            cards.append(PartyCardOut(
                decision_id=card.id, domain=str(payload.get("domain") or ""),
                parties=[PartyOut(party_type=p.party_type, party_name=p.party_name, title=p.title)
                         for p in party_cards._parties(payload)],
                met_through=str(payload.get("met_through") or ""), created_at=card.created_at,
            ))
        return PartyLinksOut(read_at=_read_at(int(person.id)), cards=cards)

    return await asyncio.to_thread(read)


@router.post("/party-links/forget", status_code=204)
async def forget_party_links(request: Request) -> None:
    person, caller = await asyncio.to_thread(_caller, request)
    _theirs(person, caller)

    def forget() -> None:
        # Their list, links and answers, and every card they had (open or
        # answered): nothing of it stays, and a domain may be asked again.
        # The list first, so a pass that starts later finds nothing to ask
        # about; then the cards, after any pass in flight (its lock).
        party_links.forget(int(person.id))
        party_cards.forget(int(person.id))
        party_cards._audit(int(person.id), "party_links_forgotten", "Forgot your links to ERPNext parties", {})

    await asyncio.to_thread(forget)


def _contact(person: Any, contact_id: int) -> Any:
    from openexecutive.people.store import get_person

    contact = get_person(contact_id)
    if not person.is_principal or contact is None or contact.kind != "contact" or not contact.active:
        raise _gone()
    return contact


@router.get("/people/{person_id}/party-link", response_model=ContactLinkOut)
async def get_contact_link(person_id: int, request: Request) -> ContactLinkOut:
    person, _c = await asyncio.to_thread(_caller, request)

    def read() -> ContactLinkOut:
        from openexecutive.people.identity import addresses_of

        contact = _contact(person, person_id)
        by_hand = party_links.contact_link(int(person.id), int(contact.id))
        link, source = by_hand, "confirmed" if by_hand else "domain"
        if link is None:
            # Else the first of their addresses a domain names one party for.
            for address in addresses_of(contact):
                link = party_links.party_for(int(person.id), address)
                if link is not None:
                    source = link.source
                    break
        choices = [PartyOut(party_type=p.party_type, party_name=p.party_name, title=p.title)
                   for p in party_links.listed(int(person.id))]
        shown = PartyOut(party_type=link.party_type, party_name=link.party_name, title=link.title) if link else None
        return ContactLinkOut(link=shown, source=source, choices=choices)

    return await asyncio.to_thread(read)


@router.put("/people/{person_id}/party-link", status_code=204)
async def set_contact_link(person_id: int, body: ContactLinkIn | None, request: Request) -> None:
    person, caller = await asyncio.to_thread(_caller, request)
    _theirs(person, caller)

    def write() -> bool:
        contact = _contact(person, person_id)
        party = party_links.Party(body.party_type, body.party_name, "") if body is not None else None
        return party_links.set_contact_link(int(person.id), int(contact.id), party)

    if not await asyncio.to_thread(write):
        raise HTTPException(status_code=409, detail="That customer or supplier isn't on your list from the ERP.")
