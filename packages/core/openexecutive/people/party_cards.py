"""The party link confirm card: "Is metrotransit.example Metro Transit
Works?", asked of a person about a web domain their own correspondents write
from, once per domain (``people.party_links``).

- **Theirs alone.** Decision class ``party_link``: ``approver_only`` (only
  its person sees or answers it), its payload ``private`` (the team's feed
  skips it), never an alert, never in a chat app. It shows on their People
  page, with a count on the ``people`` badge.
- **Asked once per domain**, keyed by a hash of the person, the domain and
  the parties offered, so a different party on that domain asks again.
- **Yes** confirms the parties ticked; **No** ("None of them") means that
  domain is never labelled with them for this person. **Dismiss** only
  closes the card, answering nothing; dismissed or ignored past
  ``CARD_TTL``, it isn't offered again.
- **Limits:** at most ``NEW_PER_DAY`` new cards a day and ``OPEN_MAX`` open,
  the busiest correspondents first.
- **Where they come from:** the contact keeper's pass over the principal's
  mail and meetings (unattended: it calls nothing, only matches), and the
  pass after their Home read over their contacts. No ERPNext write: an
  answer changes only their own links.
- **No address on the card.** It names the contact it was met through when
  that is someone in People, else only the domain; its key is a hash.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from openexecutive.people import party_links
from openexecutive.people.party_links import Party

logger = logging.getLogger(__name__)

DECISION_CLASS = "party_link"
CARD_TTL = timedelta(days=14)
NEW_PER_DAY = 5
OPEN_MAX = 10
MET_THROUGH_MAX = 120
# offer() runs from the keeper's pass and Home's, in worker threads: one at a
# time, so the limits hold.
_OFFER_LOCK = threading.Lock()


class AnswerRefused(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _key(person_id: int, domain: str, parties: Iterable[Party]) -> str:
    named = sorted(f"{p.party_type}\x1f{p.party_name}" for p in parties)
    raw = "\x1e".join([DECISION_CLASS, str(person_id), domain, *named])
    return f"{DECISION_CLASS}:{hashlib.sha256(raw.encode('utf8')).hexdigest()}"


def _payload(card: Any) -> dict[str, Any]:
    try:
        value = json.loads(card.proposed_payload_json or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _live(card: Any, now: datetime) -> bool:
    try:
        made = datetime.fromisoformat(card.created_at)
    except (TypeError, ValueError):
        return False
    made = made if made.tzinfo else made.replace(tzinfo=UTC)
    return now - made < CARD_TTL


def open_cards(person_id: int) -> list[Any]:
    from openexecutive.memory.decision_ledger import STATUS_PROPOSED, list_instances

    now = datetime.now(UTC)
    return [c for c in list_instances(DECISION_CLASS, status=STATUS_PROPOSED, approver_person_id=person_id,
                                      limit=OPEN_MAX * 5) if _live(c, now)]


def _made_today(person_id: int, now: datetime) -> int:
    from openexecutive.memory.decision_ledger import list_instances

    day = now.date().isoformat()
    return sum(1 for c in list_instances(DECISION_CLASS, approver_person_id=person_id, limit=200)
               if (c.created_at or "").startswith(day))


def waiting(person_id: int) -> int:
    """The count on the ``people`` badge: their open cards, nothing else."""
    if not party_links.in_use(person_id):
        return 0
    return len(open_cards(person_id))


def expire(person_id: int) -> int:
    """Close the person's cards past ``CARD_TTL`` (``auto_no_response``)."""
    from openexecutive.memory.decision_ledger import (
        STATUS_AUTO_NO_RESPONSE,
        STATUS_PROPOSED,
        list_instances,
        mark_resolved,
    )

    now = datetime.now(UTC)
    closed = 0
    for card in list_instances(DECISION_CLASS, status=STATUS_PROPOSED, approver_person_id=person_id, limit=200):
        if not _live(card, now) and mark_resolved(card.id, STATUS_AUTO_NO_RESPONSE):
            closed += 1
    return closed


def offer(person_id: int, candidates: Iterable[tuple[str, str]], now: datetime | None = None) -> int:
    """Leave the person cards for the domains ``candidates`` (address, the
    People name it was met through or "") match on their own list, busiest
    first as given, within the day's and the open limits. Calls nothing.
    Returns how many new cards were left."""
    with _OFFER_LOCK:
        return _offer(person_id, candidates, now)


def _offer(person_id: int, candidates: Iterable[tuple[str, str]], now: datetime | None) -> int:
    from openexecutive.memory.decision_ledger import create_decision_instance

    if not party_links.in_use(person_id):
        return 0
    moment = now or datetime.now(UTC)
    expire(person_id)
    room = min(NEW_PER_DAY - _made_today(person_id, moment), OPEN_MAX - len(open_cards(person_id)))
    left = 0
    asked: set[str] = set()
    for address, met_through in candidates:
        if left >= room:
            break
        found = party_links.match(person_id, address)
        if found is None or found.domain in asked:
            continue
        asked.add(found.domain)
        done = party_links.answered(person_id, found.domain)
        offered = [p for p in found.parties if (p.party_type, p.party_name) not in done]
        if not offered or found.confirmed:
            continue
        payload = {
            "private": True,
            "person_id": person_id,
            "domain": found.domain,
            "parties": [{"party_type": p.party_type, "party_name": p.party_name, "title": p.title} for p in offered],
            "met_through": " ".join(str(met_through or "").split())[:MET_THROUGH_MAX],
        }
        try:
            create_decision_instance(
                decision_class=DECISION_CLASS, department="", originating_session_id=None,
                proposed_payload=payload, idempotency_key=_key(person_id, found.domain, offered),
                gate_mode="propose", approver_person_id=person_id, confidence=None,
            )
        except sqlite3.IntegrityError:
            # Asked once already (answered, ignored or waiting): never again.
            continue
        left += 1
    return left


def contacts_candidates(person_id: int) -> list[tuple[str, str]]:
    """The principal's contacts' addresses, each with their name: the pass
    after their Home read. Empty for anyone else (contacts are theirs)."""
    from openexecutive.people.identity import addresses_of
    from openexecutive.people.store import get_person, list_people

    person = get_person(int(person_id))
    if person is None or not person.is_principal:
        return []
    out: list[tuple[str, str]] = []
    for contact in list_people(include_contacts=True):
        if contact.kind == "contact" and contact.active and contact.id is not None:
            out.extend((a, contact.full_name) for a in addresses_of(contact))
    return out


def after_home_read(person_id: int) -> int:
    """The pass after a complete Home read: their contacts, so a first card
    doesn't wait for the keeper. In a worker thread."""
    try:
        return offer(person_id, contacts_candidates(person_id))
    except Exception:
        logger.warning("party_cards: the pass after Home's read failed", exc_info=True)
        return 0


# --------------------------------------------------------------------------- #
# Answers
# --------------------------------------------------------------------------- #


def _parties(payload: dict[str, Any]) -> list[Party]:
    out = []
    for raw in payload.get("parties") or []:
        if isinstance(raw, dict):
            out.append(Party(str(raw.get("party_type")), str(raw.get("party_name")), str(raw.get("title") or "")))
    return out


def answer(card: Any, person: Any, caller: Any, ticked: list[int] | None) -> None:
    """Their answer: ``ticked`` the indexes of the parties that are the
    domain's (``None`` for the one party offered, ``[]`` for none of them).
    Theirs alone, proven theirs, on a card still waiting; changes only their
    own links."""
    from openexecutive.memory.decision_ledger import STATUS_APPROVED_UNCHANGED, mark_resolved

    payload = _payload(card)
    if person is None or person.id is None or payload.get("person_id") != person.id or card.approver_person_id != person.id:
        raise AnswerRefused(404, "gone", "This card is no longer there.")
    if not party_links.request_is_theirs(person, caller):
        raise AnswerRefused(403, "not_yours", "Only the person this card is for can answer it.")
    if not party_links.in_use(int(person.id)):
        raise AnswerRefused(409, "off", "Linking your customers and suppliers is off for you now, so nothing was changed.")
    parties = _parties(payload)
    domain = str(payload.get("domain") or "")
    if ticked is None:
        if len(parties) != 1:
            raise AnswerRefused(400, "pick", "Tick which of these it is, or None of them.")
        ticked = [0]
    if any(type(i) is not int or not 0 <= i < len(parties) for i in ticked):
        raise AnswerRefused(400, "pick", "Tick which of these it is, or None of them.")
    yes = [parties[i] for i in sorted(set(ticked))]
    no = [p for i, p in enumerate(parties) if i not in set(ticked)]
    if not mark_resolved(card.id, STATUS_APPROVED_UNCHANGED, resolver_person_id=person.id,
                         final_payload={**payload, "ticked": sorted(set(ticked))}):
        raise AnswerRefused(409, "answered", "This card was already answered.")
    if not party_links.answer(int(person.id), domain, yes=yes, no=no):
        # The list moved on since the card was left: nothing is kept.
        logger.info("party_cards: an answer about a domain no longer listed was dropped")
    _audit(int(person.id), "party_link_answered", "Answered which ERPNext party a web domain is",
           {"yes": len(yes), "no": len(no)})


def dismissed(card: Any) -> None:
    """Dismiss only closes the card, answering nothing: like one ignored,
    it isn't asked again. A No is an answer (``answer`` with none ticked),
    which needs the request proven theirs."""
    return None


def forget(person_id: int) -> None:
    """Forget my links, and archiving: every party_link card of theirs,
    open or answered, is deleted, so nothing of their answers stays."""
    from contextlib import closing

    from openexecutive.memory import decision_ledger

    # Under the offer lock: a pass in flight finishes first, so no card it
    # leaves outlives the forget.
    with _OFFER_LOCK, closing(sqlite3.connect(str(decision_ledger._db_path()), timeout=30)) as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'decision_instances'"
        ).fetchone()
        if exists:
            conn.execute(
                "DELETE FROM decision_instances WHERE decision_class = ? AND approver_person_id = ?",
                (DECISION_CLASS, person_id),
            )
            conn.commit()


def _audit(person_id: int, event: str, summary: str, counts: dict[str, int]) -> None:
    """A row private to the person, counts only."""
    from openexecutive.audit import log_event

    try:
        log_event(event, summary, actor="person", details={"person_id": person_id, **counts}, private=True,
                  private_to_person=person_id)
    except Exception:
        logger.warning("party_cards: couldn't write the audit row", exc_info=True)
