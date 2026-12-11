"""A draft card's "who submits it" line, from ERPNext's own rules.

A card's approver makes the draft in ERPNext as themselves; whether they may
then *submit* it there is ERPNext's to say (an Authorization Rule above an
amount, a workflow's approving role). When they may not, their card says who
may: "Submitting it in the ERP needs Ellen Brooks." The principal's card adds
ERPNext's reason; anyone else's names the person only (a reason names a
role).

- **When:** only while the read is live (``erpnext_who_decides.live``), and
  only when the card's approver opens their own card list
  (``GET /erpnext/drafts``), verified as themselves: never from a runner,
  so nothing here calls ERPNext with nobody there. A watch job's card gets
  its line when its reviewer opens the list.
- **Once a card:** a card never changes in place, so its line is worked out
  once and kept (table ``erpnext_card_submit_lines``), at most
  ``PER_REQUEST`` cards a request. A lookup that couldn't run (the rules
  unread, the hour's reads used up) is tried again on a later look.
- **What it asks:** the approver first, with ``own`` (they will make the
  draft); when they may submit, no line. Otherwise the rest of the team, at
  most ``erpnext_authority.ASK_MAX``, for one who may.
- **Only for a card ERPNext priced:** its company, its total in the
  company's currency and that currency are kept from ERPNext's check when
  the card is left (``decide`` in the payload); a card without them gets no
  line.
"""
from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

PER_REQUEST = 2
# The whole of a request's lines, so a slow or hung ERP never holds the list.
DEADLINE_S = 8.0
# A card whose line couldn't be worked out this many times gets none.
ATTEMPTS_MAX = 3
NEEDS = "Submitting it in the ERP needs {name}."
NEEDS_WITH_REASON = "Submitting it in the ERP needs {name}. The ERP's reason: {reason}"
NOBODY = "Nobody on the team may submit it in the ERP by its rules."
CUT = "None of the first {asked} team members asked may submit it in the ERP; the rest weren't checked."

_DDL = """CREATE TABLE IF NOT EXISTS erpnext_card_submit_lines (
    decision_id INTEGER PRIMARY KEY,
    approver_id INTEGER NOT NULL,
    line TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    worked_out_at TEXT NOT NULL
)"""
# Rows older than this go (a card lives three days).
KEEP_DAYS = 7


def decide_facts(doctype: str, fields: dict[str, Any], summary: Any) -> dict[str, Any] | None:
    """What a card keeps from ERPNext's check for its line: the company, its
    total in the company's currency and that currency; None for a DocType
    the read doesn't take or a check without them."""
    from openexecutive.integrations import erpnext_authority as authority

    if doctype not in authority.DECIDE_DOCTYPES or not isinstance(summary, dict):
        return None
    company = fields.get("company")
    # The company's own currency, only as the check states it.
    currency = summary.get("company_currency")
    total = summary.get("base_grand_total")
    if total is None and summary.get("currency") == currency:
        total = summary.get("grand_total")
    if (
        not isinstance(company, str) or not company.strip() or not isinstance(currency, str)
        or not authority._CURRENCY_RE.fullmatch(currency) or isinstance(total, bool)
        or not isinstance(total, int | float) or not _finite(total) or total < 0
    ):
        return None
    return {"company": company, "amount": float(total), "currency": currency}


def _finite(value: float) -> bool:
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _conn(db_path: Path | None) -> Any:
    from openexecutive.alerts import store

    return store._get_conn(db_path)


def _kept(decision_ids: list[int], approver_id: int, db_path: Path | None = None) -> dict[int, tuple[str | None, int]]:
    """Each card's kept line (None: not worked out yet) and attempts, for
    this approver only."""
    if not decision_ids:
        return {}
    try:
        with _conn(db_path) as conn:
            conn.execute(_DDL)
            conn.execute(
                "DELETE FROM erpnext_card_submit_lines WHERE worked_out_at < ?",
                ((datetime.now(UTC) - timedelta(days=KEEP_DAYS)).isoformat(),),
            )
            rows = conn.execute(
                "SELECT decision_id, line, attempts FROM erpnext_card_submit_lines WHERE approver_id = ? AND "
                f"decision_id IN ({','.join('?' * len(decision_ids))})", [approver_id, *decision_ids],
            ).fetchall()
    except sqlite3.Error:
        logger.warning("erpnext card authority: couldn't read the kept lines", exc_info=True)
        return {}
    return {int(r[0]): (r[1], int(r[2])) for r in rows}


def _keep(decision_id: int, approver_id: int, line: str | None, db_path: Path | None = None) -> None:
    """Keep a worked-out line, or count a failed attempt (after
    ``ATTEMPTS_MAX`` the card gets no line)."""
    now = datetime.now(UTC).isoformat()
    with _conn(db_path) as conn:
        conn.execute(_DDL)
        if line is not None:
            conn.execute(
                "INSERT INTO erpnext_card_submit_lines (decision_id, approver_id, line, attempts, worked_out_at) "
                "VALUES (?, ?, ?, 0, ?) ON CONFLICT(decision_id) DO UPDATE SET line = excluded.line, "
                "worked_out_at = excluded.worked_out_at",
                (decision_id, approver_id, line, now),
            )
        else:
            conn.execute(
                "INSERT INTO erpnext_card_submit_lines (decision_id, approver_id, line, attempts, worked_out_at) "
                "VALUES (?, ?, NULL, 1, ?) ON CONFLICT(decision_id) DO UPDATE SET attempts = attempts + 1, "
                "line = CASE WHEN line IS NULL AND attempts + 1 >= ? THEN '' ELSE line END",
                (decision_id, approver_id, now, ATTEMPTS_MAX),
            )


# Fallbacks that pass with time (the hour's reads, a site briefly off):
# tried again later without counting against the card.
PASSING = frozenset({"limited", "off"})


class _Unread(Exception):
    """The line couldn't be worked out now; ``lasting`` when asking again
    won't help (an answer this side can't use)."""

    def __init__(self, lasting: bool) -> None:
        super().__init__()
        self.lasting = lasting


async def _line(viewer: Any, doctype: str, facts: dict[str, Any]) -> str:
    """The line for a card ``viewer`` approves, "" for none; raises
    ``_Unread`` when it couldn't be worked out now."""
    from openexecutive.integrations import erpnext_authority as authority

    common = {
        "doctype": doctype, "company": facts["company"], "action": "approve", "amount": facts["amount"],
        "expected_currency": facts["currency"], "asker_id": int(viewer.id), "use": "card_line",
    }
    own = await authority.may_decide(int(viewer.id), own=True, **common)
    if own.fallback:
        raise _Unread(own.fallback not in PASSING)
    if own.yes:
        return ""
    found, fallback = await authority.erp_deciders(exclude=frozenset({int(viewer.id)}), want=1, **common)
    if found:
        from openexecutive.integrations.erpnext_drafts import NAME_MAX, _one_line

        person, verdict = found[0]
        name = _one_line(person.full_name, NAME_MAX) or "a team member"
        if getattr(viewer, "is_principal", False):
            return NEEDS_WITH_REASON.format(name=name, reason=verdict.reason)
        return NEEDS.format(name=name)
    if fallback:
        raise _Unread(fallback not in PASSING)
    if len([p for p in authority.team() if p.id != viewer.id]) > authority.ASK_MAX:
        return CUT.format(asked=authority.ASK_MAX)
    return NOBODY


async def annotate(viewer: Any, cards: list[Any], caller: Any) -> None:
    """``_annotate`` within ``DEADLINE_S``: a slow ERP leaves the rest for a
    later look, never holding the list. Never raises."""
    try:
        await asyncio.wait_for(_annotate(viewer, cards, caller), timeout=DEADLINE_S)
    except Exception:
        logger.warning("erpnext card authority: the who-submits lines took too long or failed")


async def _annotate(viewer: Any, cards: list[Any], caller: Any) -> None:
    """Add each card's line to its notes (``viewer``'s own cards only, the
    API knowing the caller is them); work out at most ``PER_REQUEST`` new
    ones, a card that failed ``ATTEMPTS_MAX`` times getting none."""
    from openexecutive.delegation.gmail import normalize_email
    from openexecutive.delegation.verified import caller_refusal
    from openexecutive.integrations import erpnext_drafts as drafts
    from openexecutive.integrations.erpnext_who_decides import live
    from openexecutive.memory.decision_ledger import get_decision_instance

    try:
        if not live() or viewer is None or viewer.id is None or not cards:
            return
        email = normalize_email(viewer.email or "")
        if "@" not in email or caller_refusal(caller, email) is not None:
            return
        kept = _kept([c.decision_id for c in cards], int(viewer.id))
        # Kept lines first, so a slow lookup below never hides them.
        for card in cards:
            line = kept.get(card.decision_id, (None, 0))[0]
            if line:
                card.notes = [*card.notes, line]
        worked = 0
        for card in cards:
            line = kept.get(card.decision_id, (None, 0))[0]
            if line is None and worked < PER_REQUEST:
                instance = get_decision_instance(card.decision_id)
                payload = drafts._payload(instance) if instance is not None else {}
                facts = payload.get("decide")
                if (
                    instance is None or instance.approver_person_id != viewer.id or not isinstance(facts, dict)
                    or payload.get("doctype") != card.doctype
                ):
                    continue
                worked += 1
                try:
                    line = await _line(viewer, card.doctype, facts)
                except _Unread as unread:
                    if unread.lasting:
                        _keep(card.decision_id, int(viewer.id), None)
                    continue
                _keep(card.decision_id, int(viewer.id), line)
                if line:
                    card.notes = [*card.notes, line]
    except Exception:
        logger.warning("erpnext card authority: couldn't add the who-submits lines", exc_info=True)
