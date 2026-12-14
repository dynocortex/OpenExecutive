"""How long the audit log keeps a conversation's words.

The audit log keeps a row for every turn, tool call and specialist consult
(``logger.TEXT_EVENT_TYPES``), for oversight: when, in whose conversation,
how long. Their words, what was said and answered, the tools' inputs and
results and the specialists' questions and analyses, are cleared:

- after ``CHAT_TURN_TEXT_DAYS`` (90 by default), once a day from the
  scheduler (:func:`clear_old_text`);
- at once when a conversation is deleted (:func:`clear_session`, from
  ``memory.session_store.delete_session``), every speaker's;
- at once when a person is removed, i.e. archived (:func:`clear_person`, from
  ``people.store._after_archive``), never when they are only suspended.

Clearing keeps the row, its time, session, turn, actor and privacy, its
numbers and the names in it (the tool, the model, the specialist): see
``logger.redact_text_rows``. The text leaves the file: the clearing connection
runs ``secure_delete``, and a write-ahead-log checkpoint follows.

``CHAT_TURN_TEXT_DAYS=keep`` is a legal hold an operator sets, never the web
app or the API: nothing is cleared, by the period, a delete or a removal.

Copies of the whole database a client slot keeps (``clients/slots.py``) are
cleared the same way: on save, before a restore goes live, and every one on
disk on the first daily run after the upgrade. That first run also VACUUMs the
live file once, so text cleared earlier, before ``secure_delete`` was on,
leaves its free pages too.

Every clearing that changed something leaves one ``audit_text_cleared`` row,
private to the principal: why, a count and the cutoff, never text.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STATE_LOGGER = "openexecutive.chat_text_hold"
MARKER_EVENT = "audit_text_cleared"

# The day the period was last applied, in this process.
_cleared_on: date | None = None


def text_days() -> int | None:
    """The days a conversation's words are kept, or None under a hold."""
    from openexecutive.config import get_settings

    value = get_settings().chat_turn_text_days
    return None if value == "keep" else int(value)


def on_hold() -> bool:
    return text_days() is None


def log_hold_at_startup() -> None:
    """One fixed line at boot, whatever ``LOG_LEVEL`` is: whether a legal
    hold stops every clearing. A boolean only."""
    state_logger = logging.getLogger(STATE_LOGGER)
    state_logger.setLevel(logging.INFO)
    state_logger.info("chat_text_hold=%s", "true" if on_hold() else "false")


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _mark(reason: str, count: int, **extra: Any) -> None:
    from openexecutive.audit import log_event

    log_event(
        MARKER_EVENT,
        f"Cleared the words of {count} audit row(s) ({reason})",
        actor="system",
        details={"reason": reason, "count": count, **extra},
        private=True,
    )


def clear_session(session_id: str) -> int:
    """Clear the words of the conversation ``session_id``'s rows, every
    speaker's, unless a hold is set. Called by ``delete_session`` alone,
    after its caller's access check, and before it deletes anything: a
    failure raises, so the delete fails rather than leave the words."""
    if on_hold() or not session_id:
        return 0
    from openexecutive.audit.logger import get_audit_logger

    count = get_audit_logger().redact_session_text(session_id)
    if count:
        _mark("conversation_deleted", count)
    return count


def clear_person(person_id: int, session_ids: list[str]) -> int:
    """Clear the words of ``person_id``'s own rows and of their
    conversations ``session_ids``, unless a hold is set. Called by
    ``people.store._after_archive`` alone. Raises on a database error; the
    daily run clears archived people's words too, so none is left for long."""
    if on_hold():
        return 0
    from openexecutive.audit.logger import get_audit_logger

    count = get_audit_logger().redact_person_text(person_id, session_ids)
    if count:
        _mark("person_removed", count)
    return count


def _archived_where(conn: sqlite3.Connection) -> str | None:
    """The rows of archived people and their conversations, on a file that
    holds the people and sessions tables; None when it doesn't."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "people" not in tables:
        return None
    archived = "SELECT id FROM people WHERE archived = 1"
    where = f"private_to_person IN ({archived})"
    if "sessions" in tables:
        where += f" OR session_id IN (SELECT session_id FROM sessions WHERE caller_person_id IN ({archived}))"
    return where


def clear_file(path: Path, now: datetime) -> int:
    """Clear a whole-database copy at ``path`` (a client slot's): rows past
    the period and archived people's, then VACUUM it, so the copy keeps no
    cleared text anywhere. Nothing under a hold. Raises on a database error."""
    days = text_days()
    if days is None or not path.exists():
        return 0
    from openexecutive.audit.logger import redact_text_rows

    conn = sqlite3.connect(str(path), timeout=30.0)
    try:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'audit_log'"
        ).fetchone():
            return 0
        conn.execute("PRAGMA secure_delete=ON")
        count = redact_text_rows(
            conn, "ts < ?", (_stamp(now - timedelta(days=days)),), why=f" after {days} days", reason="period",
        )
        where = _archived_where(conn)
        if where:
            count += redact_text_rows(conn, where, (), why=": person removed", reason="removed")
        conn.commit()
        conn.execute("VACUUM")
        return count
    finally:
        conn.close()


def _slot_copies() -> list[Path]:
    from openexecutive.config import get_settings

    root = Path(get_settings().company_profile_path).parent / "_client_slots"
    if not root.is_dir():
        return []
    return sorted(p for p in root.glob("*/state.db") if p.is_file())


def _vacuumed_before() -> bool:
    """Whether a first run already VACUUMed the live file and cleared the
    slot copies on disk: its marker row says so."""
    from openexecutive.audit.logger import get_audit_logger

    rows = get_audit_logger().query(event_type=MARKER_EVENT, limit=200, include_private=True, all_owners=True)
    return any((row.details or {}).get("first_run") for row in rows)


def clear_old_text(now: datetime, *, force: bool = False) -> int:
    """Once a day, from the scheduler: clear the words of rows past the
    period, and of archived people's rows the archive itself didn't reach.
    The first run after the upgrade also clears every slot copy on disk and
    VACUUMs the live file. Nothing under a hold. Never raises."""
    global _cleared_on
    today = now.astimezone(UTC).date()
    if not force and _cleared_on == today:
        return 0
    _cleared_on = today
    try:
        days = text_days()
        if days is None:
            return 0
        from openexecutive.audit.logger import get_audit_logger

        audit = get_audit_logger()
        cutoff = now - timedelta(days=days)
        count = audit.redact_text(cutoff, days=days)
        removed = audit.redact_archived_text(_archived_where)
        first = not _vacuumed_before()
        slots = 0
        if first:
            for copy in _slot_copies():
                try:
                    slots += clear_file(copy, now)
                except Exception:
                    logger.warning("text_retention: clearing a slot copy failed", exc_info=True)
            audit.vacuum()
        if count or removed or slots or first:
            _mark(
                "period", count + removed + slots, cutoff=_stamp(cutoff), days=days,
                removed=removed, slot_rows=slots, first_run=first,
            )
        return count + removed
    except Exception:
        logger.warning("text_retention: clearing old conversation text failed", exc_info=True)
        return 0
