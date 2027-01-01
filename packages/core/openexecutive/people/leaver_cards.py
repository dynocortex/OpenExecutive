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
from collections.abc import Callable
from pathlib import Path
from typing import Any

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
    """Everything a passed card says, in full and about the leaver ("their
    mailbox"), for the principal to redo what still matters before
    dismissing it: from the card's own stored payload, whatever its status,
    so it still reads after the dismissal. In the install's own product
    words (``connected_systems.in_product_reply``). Never raises."""
    import json

    from openexecutive.prompts.connected_systems import in_product_reply

    kind = str(getattr(instance, "decision_class", ""))
    try:
        payload = json.loads(getattr(instance, "proposed_payload_json", "") or "{}")
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    try:
        lines = [LABELS.get(kind, _OTHER), *_RENDER.get(kind, _why)(payload)]
    except Exception:
        logger.debug("passed card %s: couldn't read its payload", getattr(instance, "id", None), exc_info=True)
        lines = [LABELS.get(kind, _OTHER)]
    return in_product_reply("\n".join(line for line in lines if line is not None).strip())


def _text(value: object) -> str:
    return str(value or "").strip()


def _why(payload: dict[str, Any]) -> list[str]:
    return [_text(payload.get("why"))] if _text(payload.get("why")) else []


def _reply(payload: dict[str, Any]) -> list[str]:
    lines = []
    sender = _text(payload.get("from_name") or payload.get("from_email"))
    if sender:
        lines.append(f"In reply to: {sender}")
    to = ", ".join(_text(a) for a in payload.get("draft_to") or [] if _text(a))
    if to:
        lines.append(f"To: {to}")
    subject = _text(payload.get("draft_subject") or payload.get("subject"))
    if subject:
        lines.append(f"Subject: {subject}")
    body = _text(payload.get("draft_body"))
    if body:
        lines += ["", body]
    return lines


def _invite(payload: dict[str, Any]) -> list[str]:
    from openexecutive.integrations.channel_cards import _when

    lines = [_text(payload.get("title")) or "Meeting"]
    when = _when(payload.get("start"), payload.get("end"))
    if when:
        lines.append(when)
    sender = _text(payload.get("from_name") or payload.get("from_email"))
    if sender:
        lines.append(f"From: {sender}")
    if payload.get("clashes"):
        lines.append("It clashed with something in their calendar.")
    return lines


def _actions(payload: dict[str, Any]) -> list[str]:
    lines = _why(payload)
    for action in payload.get("actions") or []:
        if not isinstance(action, dict):
            continue
        if _text(action.get("summary")):
            lines.append(f"- {_text(action['summary'])}")
        # What the action carries, as the card shows it (action_cards): the
        # message to send, an invite's description, the files' names.
        if _text(action.get("text")):
            lines += [f"  {line}" for line in _text(action["text"]).split("\n")]
    return lines


def _app_action(payload: dict[str, Any]) -> list[str]:
    return [_text(payload.get("card"))] if _text(payload.get("card")) else _why(payload)


def _draft(payload: dict[str, Any]) -> list[str]:
    lines = _why(payload)
    raw = payload.get("view")
    view: dict[str, Any] = raw if isinstance(raw, dict) else {}
    if _text(payload.get("doctype")):
        lines.append(_text(payload.get("doctype")))
    for field in view.get("fields") or []:
        if isinstance(field, dict) and _text(field.get("value")):
            lines.append(f"{_text(field.get('label'))}: {_text(field.get('value'))}")
    for row in view.get("lines") or []:
        if isinstance(row, dict):
            cells = [f"{k.replace('_', ' ')} {_text(v)}" for k, v in row.items() if _text(v)]
            if cells:
                lines.append("- " + ", ".join(cells))
    lines += [_text(n) for n in view.get("notes") or [] if _text(n)]
    return lines


def _rule(payload: dict[str, Any]) -> list[str]:
    raw = payload.get("view")
    view: dict[str, Any] = raw if isinstance(raw, dict) else {}
    lines = [_text(view.get(k)) for k in ("rule", "why", "preview") if _text(view.get(k))]
    for label, key in (("Company", "company"), ("Transaction", "transaction"), ("Amount", "amount"),
                       ("Role", "role")):
        if _text(view.get(key)):
            lines.append(f"{label}: {_text(view.get(key))}")
    lines += [f"- {_text(e)}" for e in view.get("exceptions") or [] if _text(e)]
    lines += [_text(n) for n in view.get("notes") or [] if _text(n)]
    return lines


# What each passed card shows, by class: its whole stored text.
_RENDER: dict[str, Callable[[dict[str, Any]], list[str]]] = {
    "delegation_reply": _reply,
    "delegation_invite": _invite,
    "delegation_actions": _actions,
    "app_action": _app_action,
    "erpnext_draft": _draft,
    "erpnext_rule": _rule,
}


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
        from openexecutive.prompts.connected_systems import in_product_reply

        headline, body = notice_text(name, kinds)
        body = in_product_reply(body)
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
