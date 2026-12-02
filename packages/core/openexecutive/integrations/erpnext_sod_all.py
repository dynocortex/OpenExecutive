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

Left out: ToDo (it decides nothing, so its card stays the asker's), and a
card asked for in ERPNext's panel or from the desk, which only the asker
could confirm: under ``all`` none is left there.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

PER_ASKER_MAX = 3
LEFT_OUT = frozenset({"ToDo"})
ASK_WANT = 3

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
THIRD_NOTE = (
    "ERPNext's workflow will need a third person to approve the document itself, since its approver will have "
    "made the draft."
)


def all_on() -> bool:
    from openexecutive.config import get_settings

    return get_settings().erpnext_draft_sod == "all"


def routes(doctype: str, operation: str) -> bool:
    """Whether a person's card of this kind is routed to someone else."""
    return all_on() and operation == "create" and doctype not in LEFT_OUT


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
    for own, third in ((True, False), (False, True)):
        # One at a time, so nobody past the first who passes is asked about.
        tried: set[int] = {int(asker.id)}
        for _ in range(ASK_WANT):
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
                or not (person.is_principal or drafts.teammates_on())
            ):
                continue
            try:
                with erpnext_caller.draft_check_for_approver(check_args, email):
                    raw = await drafts._call(erpnext_caller.DRAFT_CHECK_TOOL, check_args)
            except Exception:
                logger.warning("erpnext_sod_all: the check as the chosen approver failed", exc_info=True)
                continue
            theirs = drafts._result(raw)
            drafts.audit(
                "erpnext_draft_routed_check",
                f"Checked person {asker.id}'s draft as the approver chosen for it",
                {"person_id": asker.id, "approver_person_id": person.id, "doctype": doctype,
                 "accepted": theirs.get("ok") is True},
            )
            fresh = get_person(int(listed.id))
            if (
                theirs.get("ok") is not True or drafts.fingerprint_of(theirs) is None or fresh is None
                or normalize_email(fresh.email or "") != email or not fresh.active
            ):
                continue
            return fresh, theirs, third
    return NOBODY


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


def approval_refusal(instance: Any, payload: dict[str, Any], person: Any) -> str | None:
    """Why a routed card may not be approved by ``person`` now, or None:
    never by its asker, and only while both people are those it names."""
    from openexecutive.delegation.gmail import normalize_email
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
    asker = get_person(asker_id)
    if asker is None or not asker.active or normalize_email(asker.email or "") != normalize_email(
        str(payload.get("asked_by") or "")
    ):
        return "The person who asked for this draft changed since the card was left. Dismiss it."
    return None
