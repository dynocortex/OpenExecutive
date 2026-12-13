"""Separation of duties for people's own cards (``ERPNEXT_DRAFT_SOD=all``):
a person's own draft card is approved by someone else who may decide it in
ERPNext, by its own rules (``integrations.erpnext_authority``).

Set together with oe_connector's ``oe_connector_draft_sod: all``, which then
refuses a draft whose approver's emails include the ``asked_by`` this side
signs, and only while who decides is read from ERPNext's rules
(``ERPNEXT_ROLE_READS``; the server refuses to start with ``all`` and the
read off). Watch jobs keep ``agent``'s rule: their reviewer approves.

When a person proposes a draft:

1. ERPNext checks it as them, as always.
2. The router asks ERPNext, about the team, for someone else who may decide
   it, preferring one who may with ``own`` (they will make the draft); else
   one who may without, and the card says ERPNext's workflow will need a
   third person.
3. ERPNext checks the draft again as that approver
   (``erpnext_caller.draft_check_for_approver``), inside the asker's turn.
   Its result goes to the card only, never into the asker's turn; one it
   refuses is skipped.
4. The card is the approver's alone, with both people on it; approval
   refuses unless both are still those people, and always refuses the
   asker (``approval_refusal``).
5. Its title is code's: "Purchase Order for Orion Switchgear, 6,000.00 USD,
   asked for by Nina Petrov"; the asker's own words show only labelled as
   theirs.
6. The asker hears, in fixed words, whom it waits for; at most
   ``PER_ASKER_MAX`` of their cards wait on others.
7. With nobody, or the rules unread, no card: never a fall back.

Left out: ToDo, which decides nothing, and a card asked for in ERPNext's
panel or from the desk, which only the asker could confirm: under ``all``
none is left there. A person's own ToDo, change or comment card isn't left
either (``own_card_refusal``): the ERP would refuse its asker's approval.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

PER_ASKER_MAX = 3
# Routed cards waiting for one approver at most: others' asks never fill
# a person's (or a watch job reviewer's) room.
PER_APPROVER_MAX = PER_ASKER_MAX + 1  # one asker alone never fills an approver
# Routes that left no card, a turn: each costs reads as colleagues.
FAILED_PER_TURN = 2
LEFT_OUT = frozenset({"ToDo"})
ASK_WANT = 3
_failed_turns: dict[str, int] = {}

ASKED_THERE = (
    "With separation of duties on, a draft asked for here goes to someone else to approve, so ask for it in the "
    "app's own chat. No card was left."
)
TOO_MANY = (
    f"You already have {PER_ASKER_MAX} drafts waiting for someone else's approval. Wait for those first. No card "
    "was left."
)
NO_FIGURES = "ERPNext's check gave no total in the company's currency to route this by, so no card was left."
NOBODY = (
    "Nobody else on the team may approve this in ERPNext by its rules, and with separation of duties on it can't "
    "be yours. No card was left; the principal decides who should hold that role."
)
RULES_UNREAD = "ERPNext's rules on who may approve this couldn't be checked just now, so no card was left. Try again shortly."
AWAY_ONLY = "No one else who may approve this can take it today, so no card was left. Try again on another day."
# Passed over for leave, at most this many a route (they don't use up ASK_WANT).
AWAY_MAX = 5
NOT_ROUTED = (
    "With separation of duties on, a draft is approved by someone else than who asked for it, and this card wasn't "
    "routed that way. Dismiss it and ask again in the chat."
)
NO_MORE_TRIES = "That's as many routing tries as this conversation gets for now. No card was left."
APPROVER_FULL = "The person who'd approve it has as many routed cards waiting as they can take. Try again later."
THIRD_NOTE = (
    "ERPNext's workflow will need a third person to approve the document itself, since its approver will have "
    "made the draft."
)


# A person's own card the ERP would refuse its asker under `all` and that
# isn't routed (a change, a comment, a ToDo): none is left, in these words.
OWN_CHANGE = (
    "With separation of duties on in the ERP, a change you ask for needs someone else to approve it, so no card "
    "was left. Ask a colleague who may change it, or make it in the ERP."
)
OWN_COMMENT = (
    "With separation of duties on in the ERP, a comment you ask for needs someone else to approve it, so no card "
    "was left. Ask a colleague who may comment on it, or add it in the ERP."
)
OWN_TODO = (
    "With separation of duties on in the ERP, a ToDo you ask for needs someone else to approve it, so no card "
    "was left. Ask a colleague to add it, or add it in the ERP."
)


def all_on() -> bool:
    from openexecutive.config import get_settings

    return get_settings().erpnext_draft_sod == "all"


def routes(doctype: str, operation: str) -> bool:
    """Whether a person's card of this kind is routed to someone else."""
    return all_on() and operation == "create" and doctype not in LEFT_OUT


def own_card_refusal(doctype: str, operation: str) -> str | None:
    """Why no card of a person's own is left, or None. Under ``all`` the ERP
    refuses a draft, change or comment approved by whoever asked for it,
    whatever its kind (oe_connector's separation check), and only create
    cards other than ToDo are routed to someone else (``routes``): any other
    card of theirs could never be approved, so none is left. A watch job's
    card and a credit raise have approvers of their own and never come here."""
    if not all_on() or routes(doctype, operation):
        return None
    if operation == "update":
        return OWN_CHANGE
    if operation == "comment":
        return OWN_COMMENT
    if operation == "create":
        return OWN_TODO
    return None


def waiting_routed(*, asker_id: int | None = None, approver_id: int | None = None) -> int:
    """Routed cards still waiting: an asker's, or an approver's."""
    from openexecutive.integrations import erpnext_drafts as drafts
    from openexecutive.memory.decision_ledger import STATUS_PROPOSED, list_instances

    now = datetime.now(UTC)
    count = 0
    # An approver's cards by their id, as open_cards reads them; an asker's
    # are on others' cards, so all of them.
    for card in list_instances(drafts.DECISION_CLASS, status=STATUS_PROPOSED, approver_person_id=approver_id,
                               limit=1000):
        payload = drafts._payload(card)
        if payload.get("routed") is not True or not drafts._live(card, now):
            continue
        if (asker_id is not None and payload.get("asked_by_person_id") == asker_id) or (
            approver_id is not None and card.approver_person_id == approver_id
        ):
            count += 1
    return count


def note_failed(turn: str | None) -> None:
    if turn:
        _failed_turns[turn] = _failed_turns.get(turn, 0) + 1
        if len(_failed_turns) > 1000:
            for old in list(_failed_turns)[:500]:
                _failed_turns.pop(old, None)


def tries_left(turn: str | None) -> bool:
    return bool(turn) and _failed_turns.get(str(turn), 0) < FAILED_PER_TURN


def _audit(event: str, summary: str, details: dict[str, Any]) -> None:
    """A routing row, private to the principal: it says how a colleague's
    check went, which isn't the asker's to read."""
    from openexecutive.audit import log_event

    try:
        # Ids and codes about colleagues, never anyone's mail: the
        # principal's alone even in a turn that read the asker's mail.
        log_event(event, summary, actor="executive", details=details, private=True, principal_only_always=True)
    except Exception:
        logger.warning("erpnext_sod_all: couldn't write the audit row", exc_info=True)


def already_waiting(asker_id: int, digest: str) -> bool:
    """Whether the asker already has this same draft waiting on anyone."""
    from openexecutive.integrations import erpnext_drafts as drafts
    from openexecutive.memory.decision_ledger import STATUS_PROPOSED, list_instances

    now = datetime.now(UTC)
    for card in list_instances(drafts.DECISION_CLASS, status=STATUS_PROPOSED, limit=1000):
        payload = drafts._payload(card)
        if (
            payload.get("routed") is True and payload.get("asked_by_person_id") == asker_id
            and payload.get("asked_digest") == digest and drafts._live(card, now)
        ):
            return True
    return False


ALREADY = "This same draft is already waiting for someone's approval. No second card was left."


def on_leave_today(person: Any, now: datetime | None = None) -> bool:
    """Whether People say ``person`` is on leave today (their leave date is
    today or later, on the workspace's day). Dated leave only, never daily
    hours, so when someone asks can't choose who approves. Unknown, or any
    error, is not on leave: the route then goes on as before."""
    try:
        from datetime import date as _date

        from openexecutive.memory.workspace_settings import get_user_timezone

        until = getattr(person, "on_leave_until", None)
        if not isinstance(until, _date):
            return False
        today = (now or datetime.now(UTC)).astimezone(get_user_timezone()).date()
        return until >= today
    except Exception:
        logger.warning("erpnext_sod_all: couldn't read someone's leave", exc_info=True)
        return False


def _leave_set_by_another(asker: Any) -> bool:
    """Whether leave may be passed over for ``asker``: only when the install
    has a principal (who alone sets People's leave) and the asker isn't them."""
    from openexecutive.people.store import find_principal_person

    try:
        principal = find_principal_person()
    except Exception:
        return False
    if principal is None or principal.id is None:
        return False
    try:
        return int(principal.id) != int(asker.id)
    except (TypeError, ValueError, AttributeError):
        return False


def waiting_on_others(asker_id: int) -> int:
    """The asker's routed cards still waiting for someone else."""
    from openexecutive.integrations import erpnext_drafts as drafts
    from openexecutive.memory.decision_ledger import STATUS_PROPOSED, list_instances

    now = datetime.now(UTC)
    count = 0
    for card in list_instances(drafts.DECISION_CLASS, status=STATUS_PROPOSED, limit=1000):
        payload = drafts._payload(card)
        if payload.get("routed") is True and payload.get("asked_by_person_id") == asker_id and drafts._live(card, now):
            count += 1
    return count


async def route(
    asker: Any, doctype: str, fields: dict[str, Any], check_args: dict[str, Any], checked: dict[str, Any],
) -> tuple[Any, dict[str, Any], bool] | str:
    """The approver for ``asker``'s draft, ERPNext's check of it as them, and
    whether a third person will be needed; or why no card is left."""
    from openexecutive.delegation.gmail import normalize_email
    from openexecutive.integrations import erpnext_authority as authority
    from openexecutive.integrations import erpnext_drafts as drafts
    from openexecutive.integrations.erpnext_card_authority import decide_facts
    from openexecutive.orchestrator import erpnext_caller
    from openexecutive.people.store import get_person

    if waiting_on_others(int(asker.id)) >= PER_ASKER_MAX:
        return TOO_MANY
    facts = decide_facts(doctype, fields, checked.get("summary"))
    if facts is None:
        return NO_FIGURES
    common = {
        "doctype": doctype, "company": facts["company"], "amount": facts["amount"], "action": "approve",
        "expected_currency": facts["currency"], "asker_id": int(asker.id), "use": "route", "want": 1,
    }
    asker_email = normalize_email(getattr(asker, "email", None) or "")
    # One at a time, so nobody past the first who passes is asked about, and
    # nobody checked twice across the two passes.
    tried: set[int] = {int(asker.id)}
    # Leave is skipped only while a principal sets it and isn't the asker:
    # otherwise the one who sets it could choose their own approver with it.
    skip_leave = _leave_set_by_another(asker)
    passed_over = 0
    for own, third in ((True, False), (False, True)):
        tries = 0
        while tries < ASK_WANT:
            found, fallback = await authority.erp_deciders(own=own, exclude=frozenset(tried), **common)
            if fallback and not found:
                return RULES_UNREAD
            if not found:
                break
            listed = found[0][0]
            tried.add(int(listed.id))
            person = get_person(int(listed.id))
            email = normalize_email(getattr(person, "email", None) or "")
            if (
                person is None or person.id == asker.id or not person.active or person.demo or "@" not in email
                or email == asker_email or not (person.is_principal or drafts.teammates_on())
            ):
                tries += 1
                continue
            if skip_leave and passed_over < AWAY_MAX and on_leave_today(person):
                # On leave today by People, which only the principal sets: the
                # card would wait on them, so the next who may decide is
                # asked. A private row, ids only, shows each time it happens.
                passed_over += 1
                _audit(
                    "erpnext_draft_routed_check",
                    f"Passed over someone on leave when routing person {asker.id}'s draft",
                    {"asker_id": asker.id, "approver_person_id": person.id, "doctype": doctype, "accepted": False,
                     "reason": "away"},
                )
                continue
            tries += 1
            if waiting_routed(approver_id=int(listed.id)) >= PER_APPROVER_MAX:
                # Stop rather than skip: filling one approver must never be a
                # way to choose the next.
                return APPROVER_FULL
            try:
                with erpnext_caller.draft_check_for_approver(check_args, email):
                    raw = await drafts._call(erpnext_caller.DRAFT_CHECK_TOOL, check_args)
            except Exception:
                # Fail closed: a check that didn't run says nothing about them.
                logger.warning("erpnext_sod_all: the check as the chosen approver failed", exc_info=True)
                return RULES_UNREAD
            theirs = drafts._result(raw)
            _audit(
                "erpnext_draft_routed_check",
                f"Checked person {asker.id}'s draft as the approver chosen for it",
                {"asker_id": asker.id, "approver_person_id": person.id, "doctype": doctype,
                 "accepted": theirs.get("ok") is True},
            )
            fresh = get_person(int(listed.id))
            if (
                theirs.get("ok") is not True or drafts.fingerprint_of(theirs) is None or fresh is None
                or normalize_email(fresh.email or "") != email or not fresh.active
            ):
                continue
            return fresh, theirs, third
    return AWAY_ONLY if passed_over else NOBODY


def title(doctype: str, fields: dict[str, Any], facts: dict[str, Any] | None, asker: Any) -> str:
    """The card's headline, code's own words around ERPNext's names."""
    from openexecutive.integrations import erpnext_drafts as drafts

    party = fields.get("supplier") or fields.get("customer") or ""
    parts = [doctype]
    if isinstance(party, str) and party.strip():
        parts[0] += f" for {drafts._one_line(party, drafts.NAME_MAX)}"
    if facts:
        parts.append(f"{facts['amount']:,.2f} {facts['currency']}")
    who = drafts._one_line(getattr(asker, "full_name", "") or "", drafts.NAME_MAX) or "a teammate"
    parts.append(f"asked for by {who}")
    return ", ".join(parts)


async def approval_refusal(instance: Any, payload: dict[str, Any], person: Any) -> str | None:
    """Why a routed card may not be approved by ``person`` now, or None:
    never by its asker (by id or email), only while both people are those it
    names, and only while ERPNext's rules still let them decide it."""
    from openexecutive.delegation.gmail import normalize_email
    from openexecutive.integrations import erpnext_authority as authority
    from openexecutive.people.store import get_person

    asker_id, approver_id = payload.get("asked_by_person_id"), payload.get("approver_person_id")
    if not isinstance(asker_id, int) or not isinstance(approver_id, int):
        return "This card can't be carried out. Dismiss it and ask again."
    if person.id == asker_id:
        return "Separation of duties is on: a draft you asked for is approved by someone else."
    if person.id != approver_id or instance.approver_person_id != approver_id:
        return "This card is someone else's to approve."
    if normalize_email(person.email or "") != payload.get("approver_email"):
        return "Your email changed since this card was left. Dismiss it and ask again."
    if normalize_email(person.email or "") == normalize_email(str(payload.get("asked_by") or "")):
        return "Separation of duties is on: a draft you asked for is approved by someone else."
    asker = get_person(asker_id)
    if asker is None or not asker.active or normalize_email(asker.email or "") != normalize_email(
        str(payload.get("asked_by") or "")
    ):
        return "The person who asked for this draft changed since the card was left. Dismiss it."
    facts = payload.get("decide")
    if not isinstance(facts, dict):
        return "This card can't be carried out. Dismiss it and ask again."
    # As routing asked: with own first (they will make the draft), then without.
    for own in (True, False):
        verdict = await authority.may_decide(
            int(person.id), doctype=str(payload.get("doctype")), company=str(facts.get("company")),
            amount=facts.get("amount"), action="approve", own=own, expected_currency=str(facts.get("currency")),
            asker_id=int(person.id), use="route",
        )
        if verdict.fallback:
            return "ERPNext's rules couldn't be checked just now. Try again shortly."
        if verdict.yes:
            return None
    return "ERPNext's rules no longer let you decide this. Dismiss it."
