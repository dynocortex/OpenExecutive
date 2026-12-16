"""``who_decides_in_erp``: the chat's own tool for "who decides this in
ERPNext?", answered from ERPNext's rules (``integrations.erpnext_authority``).

The model never sees oe_connector's ``may_decide``. It asks this tool with a
DocType, a company, an amount in the company's currency and an action, all
from fixed lists and one number; this tool's code chooses whom to ask (the
team, in ``find_approvers``' order) and asks ERPNext as OpenExecutive's own
``service`` caller, one person at a time.

- **Offered** only while the read is live (``ERPNEXT_ROLE_READS`` on and
  ``may_decide`` in this install's pin) and only to a person speaking as
  themselves in their own conversation: the principal, or a verified
  teammate where ERPNext answers them as their own user. Never on a run
  nobody is watching, an email turn, ERPNext's panel or a turn from the desk.
- **The asker** is the verified speaker, read from the turn's own caller,
  never from the model's input.
- **Before it asks,** the asker must be able to open that DocType in
  ERPNext, checked as them (``describe_doctype``), so nobody learns who
  decides documents they can't read. The company's currency is read as them
  too, and an answer in any other is dropped.
- **It names** up to three deciders. To the principal each with ERPNext's
  fixed reason; to anyone else the names only, since a reason names a
  person's role. With none, it says nobody on the team may decide it, or,
  when the team is larger than one lookup asks, that none of those asked
  may and the rest weren't checked.
  The answer is wrapped as ERPNext's content: role, workflow and state names
  are text a System Manager wrote.
- **Only in a private conversation** (the person's own chat), so a reason
  never reaches anyone else reading a shared channel.
- **Caps:** ``PER_TURN`` a turn, and a day ``PER_DAY`` for the principal and
  ``PER_DAY_TEAMMATE`` for a teammate (who could otherwise learn approval
  ceilings by trying amounts). Kept in this process, as the authority read's
  own pacing, which bounds what reaches ERPNext either way.
- When ERPNext's rules can't be read (off on the site, too many reads, an
  error), it says so and that People's settings apply instead.
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from openexecutive.integrations import erpnext_authority as authority

logger = logging.getLogger(__name__)

TOOL_NAME = "who_decides_in_erp"
PER_TURN = 3
PER_DAY = 30
PER_DAY_TEAMMATE = 10
NAMED_MAX = 3
_turn_counts: dict[str, int] = {}
_day_counts: dict[tuple[int, str], int] = {}

DEFINITION: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Who on the team may decide a kind of document in the ERP, by the ERP's own approval rules, "
        "workflows and permissions: approve one at an amount, or raise a customer's credit limit. Give the "
        "document type, the company, and for approve the amount in the company's currency. It names up to "
        "three people, with the ERP's reason when you may see it. Use it when asked who approves, signs off "
        "or decides something in the ERP; never guess it from job titles."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "doctype": {"type": "string", "enum": sorted(authority.DECIDE_DOCTYPES)},
            "company": {"type": "string", "description": "The company, as the ERP names it."},
            "amount": {
                "type": "number", "minimum": 0,
                "description": "For approve: the document's total in the company's currency.",
            },
            "action": {"type": "string", "enum": sorted(authority.ACTIONS)},
        },
        "required": ["doctype", "company", "action"],
        "additionalProperties": False,
    },
}

NONE_LINE = "Nobody on the team may decide this in the ERP by its rules."
CUT_LINE = (
    "None of the first {asked} team members asked may decide this in the ERP by its rules; the rest of the team "
    "wasn't checked."
)
FALLBACK_LINE = (
    "The ERP's approval rules couldn't be read, so this goes by the team's own settings in People instead. Say so."
)

CANT_OPEN_LINE = "You can't open {doctype} in the ERP, so who decides it isn't shown here."


def live() -> bool:
    """The read is on here and the tool is pinned, or an eval's stand-in is
    bound for this turn (``authority.eval_who_decides``), for this tool alone."""
    from openexecutive.orchestrator import erpnext_tool_pin

    on = authority.role_reads_on() or authority.eval_who_decides.get() is not None
    return on and "may_decide" in erpnext_tool_pin.TOOL_DIGESTS


def _speaker(session: Any) -> Any:
    """The verified speaker's People row, from the session (the principal,
    or the verified teammate on this surface) and matching the turn's own
    ERPNext caller, never from the model's input; else None."""
    from openexecutive.orchestrator import erpnext_caller
    from openexecutive.orchestrator.content_trust import principal_speaking
    from openexecutive.orchestrator.people_tools import teammate_on_verified_surface
    from openexecutive.people.demo import demo_turn
    from openexecutive.people.store import find_principal_person

    if demo_turn(session):
        return None
    caller = erpnext_caller.caller_for(session)
    if caller.kind != "user" or "@" not in caller.email:
        return None
    person = find_principal_person() if principal_speaking(session) else teammate_on_verified_surface(session)
    email = (getattr(person, "email", None) or "").strip().lower()
    if (
        person is None or getattr(person, "id", None) is None or email != caller.email or not person.active
        or getattr(person, "kind", "") != "team" or getattr(person, "demo", False)
    ):
        return None
    return person


def offered(session: Any) -> bool:
    """Whether this turn is offered ``who_decides_in_erp``. Fails closed."""
    try:
        if not live() or session is None or getattr(session, "unattended", False) is True:
            return False
        if str(getattr(session, "origin_channel", "") or "") == "email":
            return False
        if getattr(session, "from_host", False) is True or "@" in str(getattr(session, "erpnext_panel_email", "") or ""):
            return False
        from openexecutive.memory.history_chat import private_chat

        # The person's own chat only: a reason must never reach a channel.
        if not private_chat(session):
            return False
        return _speaker(session) is not None
    except Exception:
        logger.warning("who_decides_in_erp: couldn't tell who is asking — not offered", exc_info=True)
        return False


def _error(message: str) -> str:
    return json.dumps({"error": message})


def _room(turn: str, asker_id: int, per_day: int) -> bool:
    day = datetime.now(UTC).date().isoformat()
    for key in [k for k in _day_counts if k[1] != day]:
        _day_counts.pop(key, None)
    if _turn_counts.get(turn, 0) >= PER_TURN or _day_counts.get((asker_id, day), 0) >= per_day:
        return False
    if turn not in _turn_counts and len(_turn_counts) >= 1000:
        # Forget the oldest turns, never the running one.
        for old in list(_turn_counts)[:500]:
            _turn_counts.pop(old, None)
    _turn_counts[turn] = _turn_counts.get(turn, 0) + 1
    _day_counts[(asker_id, day)] = _day_counts.get((asker_id, day), 0) + 1
    return True


async def _can_open(doctype: str) -> bool:
    """Whether the turn's own caller may read ``doctype`` in ERPNext."""
    from openexecutive.integrations import erpnext_drafts as drafts

    case = authority.eval_who_decides.get()
    raw = case.describe(doctype) if case is not None else await drafts._call(
        "erpnext__describe_doctype", {"doctype": doctype}
    )
    checked = drafts._result(raw)
    # A positive answer only: its own DocType named, and no refusal in it.
    return checked.get("doctype") == doctype and "error" not in checked and "message" not in checked


async def _currency(company: str) -> str:
    """The company's currency, read as the turn's own caller, or ""."""
    from openexecutive.integrations import erpnext_drafts as drafts

    case = authority.eval_who_decides.get()
    raw = case.company(company) if case is not None else await drafts._call(
        "erpnext__get_record", {"doctype": "Company", "name": company}
    )
    checked = drafts._result(raw)
    record = checked.get("record") if isinstance(checked.get("record"), dict) else checked
    value = record.get("default_currency") if isinstance(record, dict) else None
    return value if isinstance(value, str) and authority._CURRENCY_RE.fullmatch(value) else ""


async def handle(tool_input: dict[str, Any]) -> str:
    from openexecutive.audit.context import get_active_turn_id
    from openexecutive.orchestrator.content_trust import wrap_untrusted
    from openexecutive.orchestrator.schedule_tools import current_session

    session = current_session.get()
    if not offered(session):
        return _error("This isn't available in this conversation.")
    speaker = _speaker(session)
    if speaker is None:
        return _error("This isn't available in this conversation.")
    doctype, company, action = tool_input.get("doctype"), tool_input.get("company"), tool_input.get("action")
    amount = tool_input.get("amount")
    if not isinstance(doctype, str) or doctype not in authority.DECIDE_DOCTYPES:
        return _error(f"doctype must be one of: {', '.join(sorted(authority.DECIDE_DOCTYPES))}.")
    if action not in authority.ACTIONS:
        return _error("action must be approve or raise_credit.")
    if action == "raise_credit" and doctype != "Customer":
        return _error("raise_credit is only for a Customer.")
    if not isinstance(company, str) or not company.strip():
        return _error("Give the company.")
    if action == "approve" and (
        isinstance(amount, bool) or not isinstance(amount, int | float) or not amount >= 0
    ):
        return _error("Give the amount, in the company's currency.")
    turn = get_active_turn_id()
    if not turn:
        return _error("This isn't available in this conversation.")
    principal = bool(getattr(speaker, "is_principal", False))
    if not _room(turn, int(speaker.id), PER_DAY if principal else PER_DAY_TEAMMATE):
        return _error("That's as many of these as can be asked for now; answer from what you have.")
    if not await _can_open(doctype):
        return json.dumps({"answer": CANT_OPEN_LINE.format(doctype=doctype)})
    currency = await _currency(company)
    if not currency:
        return _error("The company's currency couldn't be read, so who decides isn't shown. Check the company's name.")
    found, fallback = await authority.erp_deciders(
        doctype=doctype, company=company,
        amount=float(amount) if action == "approve" and isinstance(amount, int | float) else None, action=str(action),
        expected_currency=currency, asker_id=int(speaker.id), use="who_decides", want=NAMED_MAX,
    )
    if fallback and not found:
        return json.dumps({"answer": FALLBACK_LINE})
    lines = []
    for person, verdict in found:
        name = person.full_name or "a team member"
        lines.append(f"{name}: {verdict.reason}" if principal else name)
    if lines:
        answer: dict[str, Any] = {"deciders": lines}
    elif len(authority.team()) > authority.ASK_MAX:
        # The lookup stops at ASK_MAX: never "nobody on the team" then.
        answer = {"answer": CUT_LINE.format(asked=authority.ASK_MAX)}
    else:
        answer = {"answer": NONE_LINE}
    # Names the ERP gave stand on their own: the fallback is said only when
    # it named nobody (above).
    return json.dumps({"result": wrap_untrusted(json.dumps(answer), source="erpnext", author="who_decides")})
