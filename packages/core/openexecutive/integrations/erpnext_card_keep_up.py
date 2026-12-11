"""Draft cards that keep up with their documents: the card half of keeping
ERPNext alerts up to date (``integrations.erpnext_keep_up``).

**Cards an alert suggested** (``from_alert``: a follow-up ToDo, a restock
Material Request, a credit raise) close with that alert: when ERPNext's
answer closes the alert, every such card still ``proposed`` closes as
``closed_externally`` with the reason ``kept_up``. Never one being approved
(``proposed_only``), and no ERPNext call: the alert's answer is the check.

**A Dunning card** names its invoice (``fields.sales_invoice``). An answer
for that invoice's overdue alert only *flags* the card: nobody is there to
check it, and a card is checked as its approver alone. On the approver's
card list (``GET /erpnext/drafts``) a flagged card says so, and the page
then asks ``POST /erpnext/drafts/{id}/recheck``: ``draft_check`` as them,
on the server, for their own card only. A fingerprint that differs, or a
refusal that says the draft no longer applies (``NO_LONGER_APPLIES``),
closes it as ``kept_up``; anything else (a timeout, another refusal) leaves
it as it was and approval decides, as today. The GET never changes a card.
Dunning cards keep up only while ``ERPNEXT_KEEP_UP`` lists ``dunning``.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

REASON = "kept_up"
DUNNING = "Dunning"
DUNNING_TOKEN = "dunning"
# oe_connector's refusal (drafts._overdue_invoice) that means the dunning no
# longer applies, in its exact form for the card's own invoice:
# "sales_invoice '<name>': nothing outstanding on this invoice." Matched
# whole (after a gateway's error prefix), never as a substring, since other
# refusals echo names a party chose.
NOTHING_OUTSTANDING = ": nothing outstanding on this invoice."
# A flagged card is checked at most once a minute, and a viewer's checks at
# most this many a minute.
CHECK_EVERY_S = 60.0
CHECKS_PER_MINUTE = 3
# Kept in this process, as the credit raise's reads are: with several API
# processes each paces its own. Every check is the viewer's own, on their own
# flagged card, so pacing bounds load, not access.
_checked_at: dict[int, float] = {}
_viewer_checks: dict[int, list[float]] = {}

_DDL = """CREATE TABLE IF NOT EXISTS erpnext_card_flags (
    decision_id INTEGER PRIMARY KEY,
    flagged_at TEXT NOT NULL
)"""


def nothing_outstanding(reason: str, invoice: str) -> bool:
    """Whether ``reason`` is oe_connector's refusal saying ``invoice`` has
    nothing outstanding: that line exactly, alone, after at most a
    gateway's error prefix."""
    from openexecutive.orchestrator.mcp_gateway import _ERROR_TEXT_PREFIXES

    wrappers = [
        re.escape(p) + (r"[A-Za-z0-9_-]{1,80}: " if p.endswith("tool ") else r"\s*") for p in _ERROR_TEXT_PREFIXES
    ]
    line = "sales_invoice " + repr(invoice) + NOTHING_OUTSTANDING
    pattern = r"(?:" + "|".join(wrappers) + r")?" + re.escape(line)
    return isinstance(reason, str) and re.fullmatch(pattern, reason.strip()) is not None


def dunning_on() -> bool:
    from openexecutive.config import get_settings

    return DUNNING_TOKEN in {k.strip().lower() for k in get_settings().erpnext_keep_up}


def _conn(db_path: Path | None) -> Any:
    from openexecutive.alerts import store

    return store._get_conn(db_path)


def _open_cards() -> list[Any]:
    """Every card still waiting (proposed), whoever's."""
    from openexecutive.integrations.erpnext_drafts import DECISION_CLASS
    from openexecutive.memory.decision_ledger import STATUS_PROPOSED, list_instances

    return [c for c in list_instances(DECISION_CLASS, limit=1000) if c.status == STATUS_PROPOSED]


def _audit(card: Any, how: str, detail: dict[str, Any]) -> None:
    from openexecutive.audit import log_event as audit_log
    from openexecutive.integrations.erpnext_drafts import _payload

    payload = _payload(card)
    audit_log(
        "erpnext_draft_kept_up",
        f"ERPNext draft card {card.id} closed: no longer needed in ERPNext",
        actor="erpnext_keep_up",
        details={"decision_id": card.id, "doctype": payload.get("doctype"), "how": how, **detail},
        private=True,
        private_to_person=payload.get("person_id") if isinstance(payload.get("person_id"), int) else None,
    )


def close_suggested(alert_ids: Iterable[int]) -> list[int]:
    """Close the waiting cards each closed alert suggested; their ids."""
    from openexecutive.integrations.erpnext_drafts import _payload
    from openexecutive.memory.decision_ledger import close_externally

    ids = {int(a) for a in alert_ids}
    if not ids:
        return []
    closed: list[int] = []
    for card in _open_cards():
        source = _payload(card).get("from_alert")
        if (
            isinstance(source, int) and not isinstance(source, bool) and source in ids
            and close_externally(card.id, reason=REASON, proposed_only=True)
        ):
            closed.append(int(card.id))
            _audit(card, "alert", {"alert_id": source})
    return closed


def flag_dunning(invoice: str, db_path: Path | None = None) -> list[int]:
    """Flag the waiting Dunning cards for ``invoice``; their ids."""
    from openexecutive.integrations.erpnext_drafts import _payload

    if not dunning_on():
        return []
    found = []
    for card in _open_cards():
        payload = _payload(card)
        fields = payload.get("fields")
        if payload.get("doctype") == DUNNING and isinstance(fields, dict) and fields.get("sales_invoice") == invoice:
            found.append(int(card.id))
    if found:
        now = datetime.now(UTC).isoformat()
        with _conn(db_path) as conn:
            conn.execute(_DDL)
            conn.executemany(
                "INSERT OR REPLACE INTO erpnext_card_flags (decision_id, flagged_at) VALUES (?, ?)",
                [(d, now) for d in found],
            )
    return found


def flagged(decision_ids: Iterable[int], db_path: Path | None = None) -> set[int]:
    ids = [int(d) for d in decision_ids]
    if not ids:
        return set()
    try:
        with _conn(db_path) as conn:
            conn.execute(_DDL)
            rows = conn.execute(
                f"SELECT decision_id FROM erpnext_card_flags WHERE decision_id IN ({','.join('?' * len(ids))})", ids
            ).fetchall()
    except sqlite3.Error:
        logger.warning("erpnext card keep-up: couldn't read the flags", exc_info=True)
        return set()
    return {int(r[0]) for r in rows}


def flagged_at(decision_id: int, db_path: Path | None = None) -> str | None:
    """When the card was last flagged, or None."""
    with _conn(db_path) as conn:
        conn.execute(_DDL)
        row = conn.execute(
            "SELECT flagged_at FROM erpnext_card_flags WHERE decision_id = ?", (decision_id,)
        ).fetchone()
    return str(row[0]) if row is not None else None


def unflag(decision_id: int, at: str, db_path: Path | None = None) -> None:
    """Clear the flag a check answered, only if no newer one replaced it
    while the check was out."""
    with _conn(db_path) as conn:
        conn.execute(_DDL)
        conn.execute("DELETE FROM erpnext_card_flags WHERE decision_id = ? AND flagged_at = ?", (decision_id, at))


def annotate(cards: list[Any]) -> None:
    """Mark the listed cards that are flagged (``DraftCard.flagged``). Reads
    only: the page asks for each check with its own POST."""
    if not dunning_on():
        return
    marked = flagged(c.decision_id for c in cards)
    for card in cards:
        card.flagged = card.decision_id in marked


def _room(viewer_id: int, decision_id: int, now: float) -> bool:
    if now - _checked_at.get(decision_id, -CHECK_EVERY_S) < CHECK_EVERY_S:
        return False
    recent = [t for t in _viewer_checks.get(viewer_id, []) if now - t < 60]
    if len(recent) >= CHECKS_PER_MINUTE:
        _viewer_checks[viewer_id] = recent
        return False
    _viewer_checks[viewer_id] = [*recent, now]
    _checked_at[decision_id] = now
    return True


async def recheck(viewer: Any, decision_id: int, caller: Any) -> str:
    """Check one flagged card of ``viewer``'s again, as them, and close it
    when it no longer applies. An outcome code: ``closed``, ``still`` (the
    flag cleared), ``kept`` (couldn't tell: the flag stays), or a refusal
    (``not_flagged``, ``not_yours``, ``not_you``, ``too_soon``, ``off``)."""
    from openexecutive.delegation.gmail import normalize_email
    from openexecutive.delegation.verified import caller_refusal
    from openexecutive.integrations import erpnext_drafts as drafts
    from openexecutive.memory.decision_ledger import (
        STATUS_PROPOSED,
        close_externally,
        get_decision_instance,
    )
    from openexecutive.orchestrator import erpnext_caller

    if not dunning_on():
        return "off"
    if viewer is None or viewer.id is None:
        return "not_you"
    email = normalize_email(viewer.email or "")
    if "@" not in email or caller_refusal(caller, email) is not None:
        return "not_you"
    card = get_decision_instance(decision_id)
    payload = drafts._payload(card) if card is not None else {}
    fields = payload.get("fields")
    if (
        card is None or card.decision_class != drafts.DECISION_CLASS or card.status != STATUS_PROPOSED
        or card.approver_person_id != viewer.id or payload.get("doctype") != DUNNING or not isinstance(fields, dict)
    ):
        return "not_yours"
    at = flagged_at(decision_id)
    if at is None:
        return "not_flagged"
    if not _room(int(viewer.id), decision_id, time.monotonic()):
        return "too_soon"
    args: dict[str, Any] = {"doctype": DUNNING, "fields": fields}
    try:
        with erpnext_caller.draft_recheck_as(args, email):
            raw = await drafts._call(erpnext_caller.DRAFT_CHECK_TOOL, args)
    except Exception:
        logger.warning("erpnext card keep-up: the check of card %d failed", decision_id, exc_info=True)
        return "kept"
    checked = drafts._result(raw)
    if checked.get("ok") is not True:
        invoice = fields.get("sales_invoice")
        if not isinstance(invoice, str) or not nothing_outstanding(drafts._refusal_text(raw), invoice):
            return "kept"
        how = "refused"
    else:
        now, then = drafts.fingerprint_of(checked), payload.get("fingerprint")
        if not isinstance(now, str) or not isinstance(then, str):
            # A card stored without one, or an answer without a sound one:
            # nothing says it changed, so it stays as it was.
            return "kept"
        if now == then:
            unflag(decision_id, at)
            return "still"
        how = "fingerprint"
    unflag(decision_id, at)
    if close_externally(decision_id, reason=REASON, proposed_only=True):
        _audit(card, how, {})
        return "closed"
    return "kept"
