"""How long the audit log keeps people's words.

The audit log keeps a row for every turn, tool call, specialist consult,
incoming message, knowledge search and the checks and passes over them, for
oversight: when, in whose conversation, how long. Their words, what was said,
asked, sent in and answered, the tools' inputs and results and the
specialists' questions and analyses, are cleared from every kind of row but
those ``audit.kept_text`` lists (records of decisions, and rows with no words):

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

The period also replaces the email address of whoever acted, on every row, the
kept ones and sign-ins too, with their person number
(``logger.replace_addresses``); a delete or a removal doesn't.

Mail from someone outside the team has no conversation and no person here, so
only the period clears its rows: deleting a chat or removing a person never
reaches them.

``CHAT_TURN_TEXT_DAYS=keep`` is a legal hold an operator sets, never the web
app or the API: nothing is cleared, by the period, a delete or a removal, nor
the answer check's record of changed sentences, which otherwise loses its text
after 30 days (``orchestrator.answer_check.clear_old_changes``).

Copies of the whole database a client slot keeps (``clients/slots.py``) are
cleared the same way: on save, before a restore goes live, and every one on
disk on the first daily run after the upgrade. That first run also VACUUMs the
live file once, so text cleared earlier, before ``secure_delete`` was on,
leaves its free pages too.

Records of decisions, which keep their words past the period, lose them
after 6 months (``audit.decision_retention``), in the same daily pass, and in
a slot copy whenever ``clear_file`` clears it (as for the period: on the
first run, and when a copy is saved or restored; a copy at rest in between
keeps what it had).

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
# What marks the first run done. Renamed when what it clears grew (all kinds,
# then decision records after 6 months), so an installation that ran it
# before clears its slot copies on disk of the rest too.
FIRST_RUN = "first_run_decisions_6m"

# The day the period was last applied, in this process.
_cleared_on: date | None = None


def text_days() -> int | None:
    """The days a conversation's words are kept, or None under a hold."""
    from openexecutive.config import get_settings

    # A settings stand-in without the field (some tests pass one) gets the
    # default period, never a hold.
    value = getattr(get_settings(), "chat_turn_text_days", 90)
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


def _began(created_at: str) -> datetime | None:
    """A session row's ``created_at`` as an aware time, a minute early (the
    first turn's rows are written as it is created); None when unreadable."""
    try:
        moment = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment - timedelta(minutes=1)


def clear_session(session_id: str, created_at: str) -> int:
    """Clear the words of the conversation ``session_id``'s rows, every
    speaker's, written since it began (``created_at``, its row's), unless a
    hold is set. Called by ``delete_session`` alone, and
    only with ``clear_audit_text``, which only ``DELETE /sessions/{id}``
    (after its access check) and ``people.erasure`` (an archived teammate's
    chats, on the client's request) pass, before anything is deleted: a
    failure raises, so the delete fails rather than leave the words."""
    if on_hold() or not session_id:
        return 0
    began = _began(created_at)
    if began is None:
        # Never every row under a reused id: the period clears these.
        logger.warning("text_retention: a deleted conversation's start couldn't be read; left to the period")
        return 0
    from openexecutive.audit.logger import get_audit_logger

    count = get_audit_logger().redact_session_text(session_id, since=began)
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
    from openexecutive.audit.logger import person_text_where

    archived = "SELECT id FROM people WHERE archived = 1"
    where = person_text_where(archived)
    if "sessions" in tables:
        where += f" OR session_id IN (SELECT session_id FROM sessions WHERE caller_person_id IN ({archived}))"
    return where


def _clear_decisions(now: datetime) -> int:
    """Records of decisions past ``decision_retention.DECISION_DAYS``, in the
    live files (the hold is already checked). One marker row when any changed.
    Never raises: the period's clearing above stands either way."""
    from openexecutive.audit import decision_retention

    try:
        done = decision_retention.clear_live(now)
    except Exception:
        logger.warning("text_retention: clearing old decision records failed", exc_info=True)
        return 0
    if done.total:
        _mark(
            decision_retention.REASON, done.total, cutoff=_stamp(decision_retention.cutoff(now)),
            days=decision_retention.DECISION_DAYS, audit_rows=done.audit, cards=done.cards,
            approvals=done.approvals, signals=done.signals,
        )
    return done.total


def clear_file(path: Path, now: datetime) -> int:
    """Clear a whole-database copy at ``path`` (a client slot's): rows past
    the period and archived people's, then VACUUM it, so the copy keeps no
    cleared text anywhere. Nothing under a hold. Raises on a database error."""
    days = text_days()
    if days is None or not path.exists():
        return 0
    from openexecutive.audit.logger import redact_text_rows, replace_addresses

    conn = sqlite3.connect(str(path), timeout=30.0)
    try:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'audit_log'"
        ).fetchone():
            return 0
        conn.execute("PRAGMA secure_delete=ON")
        cutoff = _stamp(now - timedelta(days=days))
        count = replace_addresses(conn, cutoff) + redact_text_rows(
            conn, "ts < ?", (cutoff,), why=f" after {days} days", reason="period",
        )
        where = _archived_where(conn)
        if where:
            count += redact_text_rows(conn, where, (), why=": person removed", reason="removed")
        from openexecutive.audit import decision_retention

        count += decision_retention.clear_connection(conn, now).total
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
    """Whether a first run already VACUUMed the live file and cleared every
    slot copy on disk: its marker row says so, however many others follow."""
    from openexecutive.audit.logger import get_audit_logger

    return get_audit_logger().has_detail(MARKER_EVENT, FIRST_RUN)


def clear_old_text(now: datetime, *, force: bool = False) -> int:
    """Once a day, from the scheduler: clear the words of rows past the
    period, and of archived people's rows the archive itself didn't reach.
    The first run after the upgrade also clears every slot copy on disk and
    VACUUMs the live file. Nothing under a hold. Never raises."""
    global _cleared_on
    today = now.astimezone(UTC).date()
    if not force and _cleared_on == today:
        return 0
    try:
        days = text_days()
    except Exception:
        # A hold that can't be read counts as on.
        logger.warning("text_retention: the hold couldn't be read; nothing cleared", exc_info=True)
        return 0
    if days is None:
        # No day is marked done while held: the first run after a hold clears.
        return 0
    _cleared_on = today
    try:
        from openexecutive.audit.logger import get_audit_logger

        audit = get_audit_logger()
        cutoff = now - timedelta(days=days)
        count = audit.redact_text(cutoff, days=days)
        addresses = audit.replace_old_addresses(cutoff)
        removed = audit.redact_archived_text(_archived_where)
        # Each day, even with nothing new: a checkpoint a reader held off
        # before leaves cleared pages in the log until one completes.
        audit.checkpoint()
        first = not _vacuumed_before()
        slots = failed = 0
        if first:
            for copy in _slot_copies():
                try:
                    slots += clear_file(copy, now)
                except Exception:
                    failed += 1
                    logger.warning("text_retention: clearing a slot copy failed", exc_info=True)
            audit.vacuum()
        if count or addresses or removed or slots or first:
            # The first run is marked done only when every slot copy cleared:
            # otherwise the next day's pass tries them all again.
            _mark(
                "period", count + removed + slots, cutoff=_stamp(cutoff), days=days,
                addresses=addresses, removed=removed, slot_rows=slots, slot_failures=failed,
                **{FIRST_RUN: first and not failed},
            )
        return count + removed + _clear_decisions(now)
    except Exception:
        logger.warning("text_retention: clearing old conversation text failed", exc_info=True)
        return 0
