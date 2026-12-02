""""I'll take it": a reader covers a stalled approval with their own ToDo.

On a reader's own stalled-approvals notice (``watch.jobs.stalled_approvals``),
a row of an approval they may act on beyond whom it waits on (a cover row,
kept with the notice: ``watch.settings.notice_covers``) offers "I'll take
it" (``POST /alerts/{id}/rows/{row}/take``, the reader's own open notice
only, as a row's dismiss is).

**The tap** (``take``): a ToDo for that person alone, their own ERPNext user,
on the document, in code's own words, "Cover the approval of <DocType>
<name>", dated today. ERPNext checks it as them (``draft_check``, inside
``erpnext_caller.draft_check_as``, as an alert's Prepare is), with the
approval's Workflow Action (``waiting``), and the usual draft card is left
(``erpnext_drafts.propose``): theirs, approved like any other, in the frame
with its seen-proof. Once per person and approval: a second tap answers with
the waiting card.

**At approval** (``approval_refusal``, from ``erpnext_drafts.approve``): the
taker must still be one who may cover it (their notice still open and still
listing that approval as theirs to cover, from the job's latest read); if not,
the card is closed. ``draft_todo`` then carries ``waiting`` too, and
ERPNext refuses with ``NO_LONGER_WAITING`` once the approval moved on: the
card closes with that reason (``erpnext_drafts._carry_out``). Once made, the
take is recorded (``made``) for the job's next run to tell the others.

Offered only once the pinned ``draft_check`` and ``draft_todo``
definitions declare ``waiting`` (``erpnext_tool_pin.DECLARE_WAITING``), with
ToDo drafts on (``ERPNEXT_DRAFT_DOCTYPES``) and, for a teammate, teammates'
drafts (``ERPNEXT_DRAFTS_TEAMMATES``): otherwise there is no button.
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Any

from openexecutive.integrations import erpnext_drafts as drafts

logger = logging.getLogger(__name__)

DOCTYPE = "ToDo"
DESCRIPTION = "Cover the approval of {doctype} {name}"
# oe_connector's refusal, word for word (the shared draft_todo vector).
NO_LONGER_WAITING = "This approval is no longer waiting."
NOT_A_COVER = (
    "You're no longer one of those who may act on this approval, so nothing was made and the card is closed."
)
ALREADY_TAKEN = "You already took this one: its task is in the ERP."
BEING_MADE = "That card is already being made."
# The card's own code for why it closed (erpnext_drafts._CLOSED_SAYS).
CLOSED_NOT_WAITING = "no_longer_waiting"
CLOSED_NOT_A_COVER = "not_a_cover"
_TAKEN = ("proposed", "executing", "approved_unchanged", "approved_with_edit", "executed")
# The tools that must declare ``waiting`` in their pinned definitions.
WAITING_TOOLS = frozenset({"draft_check", "draft_todo"})


def waiting_pinned() -> bool:
    """Whether the pinned draft_check and draft_todo take ``waiting``: both
    named in ``DECLARE_WAITING`` with the digest ``TOOL_DIGESTS`` pins."""
    from openexecutive.orchestrator.erpnext_tool_pin import DECLARE_WAITING, TOOL_DIGESTS

    return all(
        name in DECLARE_WAITING and name in TOOL_DIGESTS and DECLARE_WAITING[name] == TOOL_DIGESTS[name]
        for name in WAITING_TOOLS
    )


def offered(person: Any) -> bool:
    """Whether ``person`` may take an approval on: ToDo drafts on, and, for
    anyone but the principal, teammates' drafts; an active team member who
    isn't a demo person. Never raises."""
    try:
        if person is None or not person.active or person.kind != "team" or person.demo:
            return False
        if not waiting_pinned() or not drafts.drafts_on() or DOCTYPE not in drafts.enabled_doctypes():
            return False
        return bool(person.is_principal or drafts.teammates_on())
    except Exception:
        return False


def _today() -> date:
    from datetime import UTC, datetime

    from openexecutive.memory.workspace_settings import get_user_timezone

    return datetime.now(UTC).astimezone(get_user_timezone()).date()


def notice_of(alert: Any) -> str:
    key = str(getattr(alert, "dedup_key", "") or "")
    return key[len("private:"):] if key.startswith("private:") else ""


def cover_of(alert: Any, row: str) -> tuple[str, str, str] | None:
    """``(Workflow Action, DocType, document)`` of ``row`` when it is a cover
    row of ``alert``'s notice, as the run that wrote it kept it; else None."""
    from openexecutive.watch.settings import notice_covers

    key = notice_of(alert)
    return notice_covers(key).get(row) if key else None


def card_for(person_id: int, row: str, *, tidy: bool = True) -> Any | None:
    """``person_id``'s card that still counts for ``row`` (waiting, being
    made or made), after ``open_cards`` closed any waiting past its time
    (``tidy``; a read for Home passes False, so it writes nothing)."""
    from types import SimpleNamespace

    from openexecutive.memory.decision_ledger import _db_path as ledger_path
    from openexecutive.memory.episodic import _get_conn

    if tidy:
        drafts.open_cards(person_id)
    statuses = ",".join("?" * len(_TAKEN))
    with _get_conn(ledger_path()) as conn:
        found = conn.execute(
            f"SELECT id, status FROM decision_instances WHERE decision_class = ? AND status IN ({statuses}) "  # noqa: S608
            "AND approver_person_id = ? AND json_extract(proposed_payload_json, '$.cover.row') = ? "
            "ORDER BY id DESC LIMIT 1",
            (drafts.DECISION_CLASS, *_TAKEN, person_id, row),
        ).fetchone()
    return SimpleNamespace(id=int(found[0]), status=str(found[1])) if found else None


def _already(person_id: int, row: str) -> int | None:
    """The waiting card's id for ``row``, None when it may have one; raises
    when its ToDo was made."""
    card = card_for(person_id, row)
    if card is None:
        return None
    if card.status in ("proposed", "executing"):
        return int(card.id)
    raise drafts.ApproveRefused(409, "already_taken", ALREADY_TAKEN)


async def take(alert: Any, row: str, *, person: Any, caller: Any) -> tuple[int, bool]:
    """Leave ``person`` the ToDo card covering ``row`` of ``alert`` (their
    own notice: the route checked it); its decision id and whether it is
    new. Raises ``erpnext_drafts.ApproveRefused``."""
    from openexecutive.delegation.gmail import normalize_email
    from openexecutive.delegation.verified import NOT_YOURS, caller_refusal
    from openexecutive.orchestrator import erpnext_caller
    from openexecutive.watch.jobs.stalled_approvals import JOB_ID

    refused = drafts.ApproveRefused
    if not offered(person):
        raise refused(409, "not_offered", "Taking an approval on isn't offered here.")
    email = normalize_email(person.email or "")
    if "@" not in email:
        raise refused(409, "no_email", "Your People entry has no email, so the ERP can't tell who you are.")
    why_not = caller_refusal(caller, email)
    if why_not == NOT_YOURS:
        raise refused(403, "not_yours", "Only you can take this one on.")
    if why_not is not None:
        raise refused(
            409, "caller_signing_required",
            "Taking an approval on needs signed sign-ins on this server, so that nobody else can do it for you.",
        )
    found = cover_of(alert, row)
    if found is None:
        raise refused(404, "not_a_cover", "This isn't on your list any more.")
    action, doctype, name = found
    waiting_card = _already(person.id, row)
    if waiting_card is not None:
        return waiting_card, False
    fields = drafts.check_fields(DOCTYPE, {
        "description": DESCRIPTION.format(doctype=doctype, name=name),
        "allocated_to": email,
        "date": _today().isoformat(),
        "reference_type": doctype,
        "reference_name": name,
    })
    if isinstance(fields, str):
        raise refused(409, "not_offered", f"This task can't be prepared: {fields}")
    _room_for(person.id, fields)
    check_args = {"doctype": DOCTYPE, "fields": fields, "waiting": action}
    try:
        with erpnext_caller.draft_check_as(check_args, email):
            raw = await drafts._call(erpnext_caller.DRAFT_CHECK_TOOL, check_args)
    except Exception:
        logger.warning("erpnext_cover: draft_check failed")
        raise refused(502, "check_failed", "The ERP didn't answer the check. Try again in a moment.") from None
    checked = drafts._result(raw)
    if checked.get("ok") is not True:
        if NO_LONGER_WAITING in drafts._refusal_text(raw):
            raise refused(409, CLOSED_NOT_WAITING, NO_LONGER_WAITING)
        raise refused(502, "not_accepted", f"The ERP did not accept this task: {drafts._refusal_text(raw)}")
    view = drafts.card_view(DOCTYPE, checked.get("summary"), fields)
    # Read again after the check, with no await before the card is stored,
    # so two taps at once leave one card.
    waiting_card = _already(person.id, row)
    if waiting_card is not None:
        return waiting_card, False
    waiting = _room_for(person.id, fields)
    key = notice_of(alert)
    decision_id, new, _ = drafts.propose(
        person, DOCTYPE, fields, view, DESCRIPTION.format(doctype=doctype, name=name), asked_by=email,
        session_id=None, waiting=waiting, fingerprint=drafts.fingerprint_of(checked),
        extra={"cover": {"job": JOB_ID, "notice": key, "row": row, "waiting": action}}, scope=f"cover:{row}",
    )
    if new:
        drafts.audit("erpnext_cover_proposed", f"Left person {person.id} a ToDo card covering an approval", {
            "person_id": person.id, "decision_id": decision_id, "row": row,
        })
    return decision_id, new


def _room_for(person_id: int, fields: dict[str, Any]) -> list[Any]:
    waiting = drafts.open_cards(person_id)
    digest = drafts._digest(person_id, DOCTYPE, fields)
    if len(waiting) >= drafts.OPEN_CARDS_MAX and not any(drafts._payload(c).get("digest") == digest for c in waiting):
        raise drafts.ApproveRefused(
            409, "too_many", f"You already have {drafts.OPEN_CARDS_MAX} draft cards waiting. Clear some first.",
        )
    return waiting


def cover_payload(payload: dict[str, Any]) -> dict[str, str] | None:
    """A card's cover, when it is one, with exactly its keys; else None."""
    cover = payload.get("cover")
    if not isinstance(cover, dict) or set(cover) != {"job", "notice", "row", "waiting"}:
        return None
    if not all(isinstance(v, str) and v for v in cover.values()):
        return None
    return {k: str(v) for k, v in cover.items()}


def approval_refusal(instance: Any, payload: dict[str, Any], person: Any) -> None:
    """Before a cover card is carried out: its taker must still be one who
    may cover the approval, by the job's latest read (their own notice still
    open, still listing that approval, the same Workflow Action, as theirs to
    cover). If not, the card is closed. Raises ``ApproveRefused``."""
    from openexecutive.memory.decision_ledger import close_externally

    cover = cover_payload(payload)
    if cover is None or payload.get("doctype") != DOCTYPE or payload.get("operation", "create") != "create":
        raise drafts.ApproveRefused(409, "malformed", "This card can't be carried out. Dismiss it.")
    # The pin gate too: once off, no such card is carried out.
    if waiting_pinned() and _still_a_cover(cover, person):
        return
    # Only a card still waiting: one being carried out meanwhile is that
    # approval's, and isn't closed or audited as closed here.
    if not close_externally(instance.id, reason=CLOSED_NOT_A_COVER, proposed_only=True):
        raise drafts.ApproveRefused(409, "already_handled", BEING_MADE)
    drafts.audit("erpnext_cover_closed", f"Person {person.id}'s ToDo card covering an approval closed", {
        "person_id": person.id, "decision_id": instance.id, "row": cover["row"], "reason": CLOSED_NOT_A_COVER,
    })
    raise drafts.ApproveRefused(409, CLOSED_NOT_A_COVER, NOT_A_COVER)


def _still_a_cover(cover: dict[str, str], person: Any) -> bool:
    """The take route's own gate, again: the taker's notice still open and
    still theirs to read (``alerts.readers.is_reader``: signed callers, the
    job on and listed, not stale), and the row still a cover of theirs with
    the same Workflow Action. Fails closed."""
    from openexecutive.alerts import store
    from openexecutive.alerts.readers import is_reader
    from openexecutive.watch.runner import SOURCE
    from openexecutive.watch.settings import notice_covers

    try:
        if not store._resolve_db_path(None).exists():
            return False
        with store._get_conn() as conn:
            row = conn.execute(
                "SELECT * FROM alerts WHERE source = ? AND dedup_key = ? AND routed_to_person_id = ? "
                "AND status IN ('unread', 'read') ORDER BY id DESC LIMIT 1",
                (SOURCE, f"private:{cover['notice']}", person.id),
            ).fetchone()
        if row is None or not is_reader(store._row_to_alert(row), person.id):
            return False
        kept = notice_covers(cover["notice"]).get(cover["row"])
    except Exception:
        logger.warning("erpnext_cover: couldn't read whether a card still covers its approval")
        return False
    return kept is not None and kept[0] == cover["waiting"]


def made(payload: dict[str, Any], person: Any) -> None:
    """A cover card's ToDo was made: recorded for the job's next run to tell
    the others (``watch.takes``). Never raises."""
    from openexecutive.watch import takes

    cover = cover_payload(payload)
    if cover is None:
        return
    try:
        takes.record(cover["job"], cover["row"], int(person.id))
    except Exception:
        logger.warning("erpnext_cover: couldn't record a take")
