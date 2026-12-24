"""A leaver's cards pass to the account owner.

When someone is archived (``people.store._after_archive``), the cards still
waiting that only they could decide (the classes ``api/routes/decisions``
keeps to their approver: a reply from their mailbox, an invite in their
calendar, a change they asked for, an ERPNext draft or limit they asked
for) are passed to the principal, who sees each one and may dismiss it.

None of them can be carried out any more: each would act as the leaver (send
from their mailbox, answer in their calendar, ask ERPNext in their name), and
their mailbox credential is gone. So a passed card is never approved, by
anyone: the principal reads it, does it themselves if it still matters, and
dismisses it. The approver stays the leaver (``decision_instances.passed_at``
marks the pass), so every list, cap and executor that keys on the approver
still reads the card as theirs, and none offers it to the principal with an
Approve that would act as someone else.

Cards the principal could already decide (a meeting, a department's or Take
the lead's action) are left as they are. A promise or party-link card is
closed or deleted by archiving before this runs.
"""
from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

SOURCE = "cards_passed"

# What each kind of passed card is, in the notice's words.
LABELS: dict[str, str] = {
    "delegation_reply": "A reply to send from their mailbox",
    "delegation_actions": "Actions from their mail",
    "delegation_invite": "An invitation in their calendar",
    "app_action": "A change they asked for in the app",
    "erpnext_draft": "An ERPNext draft they asked for",
    "erpnext_rule": "An approval limit they were asked to propose",
}
_OTHER = "A card waiting on them"


def passed_classes() -> list[str]:
    """The classes only their approver may decide (``approver_only``)."""
    from openexecutive.api.routes.decisions import DECISION_CLASSES

    return sorted(name for name, spec in DECISION_CLASSES.items() if spec.approver_only)


def pass_to_principal(person_id: int, db_path: Path | None = None) -> list[int]:
    """Pass archived ``person_id``'s waiting approver-only cards to the
    principal, tell them on Home, and audit it. Returns the cards' ids.
    Nothing passes when there is no principal or the leaver is the
    principal."""
    from openexecutive.memory.decision_ledger import get_decision_instances, pass_waiting
    from openexecutive.people.store import find_principal_person

    principal = find_principal_person(db_path)
    if principal is None or principal.id is None or principal.id == person_id:
        return []
    ids = pass_waiting(person_id, passed_classes(), db_path=db_path)
    if not ids:
        return []
    cards = get_decision_instances(ids, db_path=db_path)
    kinds = {card_id: card.decision_class for card_id, card in cards.items()}
    _audit(person_id, principal.id, kinds)
    _notice(person_id, principal.id, kinds, db_path)
    return ids


def card_words(instance: object) -> str:
    """What a passed card says, for the principal to read before dismissing
    it: the chat app's text for the card when it has one
    (``integrations.channel_cards.card_text``), else its kind and what it
    was for. Never raises."""
    import json

    kind = str(getattr(instance, "decision_class", ""))
    try:
        from openexecutive.integrations.channel_cards import card_text

        text = card_text(int(getattr(instance, "id", 0)))
        if text:
            return text
    except Exception:
        logger.debug("passed card: no chat text", exc_info=True)
    try:
        payload = json.loads(getattr(instance, "proposed_payload_json", "") or "{}")
    except ValueError:
        payload = {}
    lines = [LABELS.get(kind, _OTHER)]
    if isinstance(payload, dict):
        for key in ("why", "doctype"):
            value = str(payload.get(key) or "").strip()[:300]
            if value:
                lines.append(value)
    return "\n".join(lines)


def notice_text(name: str, kinds: dict[int, str]) -> tuple[str, str]:
    """The Home notice's headline and body for cards ``kinds`` (id → class)
    passed from ``name``."""
    count = len(kinds)
    headline = f"{count} card{'s' if count != 1 else ''} waiting on {name} passed to you"
    lines = [
        f"{name} has left, so what was waiting on them is yours to look at. These can't be "
        f"carried out as {name} any more: do what still matters yourself, then dismiss each one.",
        "",
    ]
    lines += [f"- {LABELS.get(kind, _OTHER)}: [open it](/cards/{card_id})" for card_id, kind in sorted(kinds.items())]
    return headline, "\n".join(lines)


def _notice(person_id: int, principal_id: int, kinds: dict[int, str], db_path: Path | None) -> None:
    """A card on the principal's Home, private to them. Never raises."""
    try:
        from openexecutive.alerts import store
        from openexecutive.alerts.models import PRIVATE_ALERT_TAG
        from openexecutive.people.store import get_person

        leaver = get_person(person_id, db_path=db_path)
        name = (getattr(leaver, "full_name", "") or "").strip() or "Someone who left"
        headline, body = notice_text(name, kinds)
        store.insert_alert(
            source=SOURCE,
            external_id=f"person:{person_id}",
            severity="medium",
            headline=headline,
            body=body,
            suggested_action="Open each card, then dismiss it.",
            topic_tags=["operations", PRIVATE_ALERT_TAG],
            dedup_key=f"private:{SOURCE}:{person_id}",
            routed_to_person_id=principal_id,
            db_path=db_path,
        )
    except Exception:
        logger.warning("archive_person: the Home notice for passed cards failed", exc_info=True)


def _audit(person_id: int, principal_id: int, kinds: dict[int, str]) -> None:
    """One audit row for the principal: card ids and kinds, never contents."""
    try:
        from openexecutive.audit.logger import log_event

        log_event(
            "cards_passed_to_principal",
            f"{len(kinds)} card(s) waiting on an archived person passed to the account owner",
            actor="system",
            details={"person_id": person_id, "to_person_id": principal_id,
                     "cards": [{"id": i, "class": k} for i, k in sorted(kinds.items())]},
            principal_only=True,
        )
    except Exception:
        logger.warning("archive_person: auditing the passed cards failed", exc_info=True)
