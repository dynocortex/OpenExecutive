"""Whether a conversation read ERPNext, from the audit log.

A conversation that read ERPNext can restate the asker's own ERPNext figures,
so what it said stays out of everything other people's turns read (peer and
department memory, open loops, standing facts). The Executive's turn sets
``session.read_erpnext`` when it reads; a channel adapter builds a new Session
per message and a restart rebuilds them all, so the audit log's
``mcp:erpnext__`` rows for the conversation's id are the record that lasts.
Both answers fail closed: an unreadable audit log answers yes."""
from __future__ import annotations

import contextlib
import logging
from contextvars import ContextVar
from typing import Any

logger = logging.getLogger(__name__)


# Set while the scheduler delivers text that holds ERPNext figures (the
# morning brief's ERP numbers, a scheduled ERP metric): the chat
# conversation it is saved into is marked (``mark_carried``), since
# nothing there called ERPNext.
DELIVERING_ERPNEXT: ContextVar[bool] = ContextVar("delivering_erpnext", default=False)

# Audit event for a conversation that took in what another one read from
# ERPNext (a past-chat hit): from then on it counts as having read it too.
CARRIED_EVENT = "erpnext_carried"
# Audit event for a meeting's brief (briefing.meeting_press): written for
# its conversation before the one-pager is saved there, so that
# conversation counts as having read ERPNext from its first message (and
# deleted with the conversation when the brief doesn't land).
BRIEF_EVENT = "meeting_brief_prepared"
# Audit event for an approval limit's check (integrations.erpnext_rules):
# made from code, so the dispatcher's row names the chat tool, not an
# ``mcp:erpnext__`` call. Written for its conversation whenever the check
# answers, card or no card, so that conversation counts as having read
# ERPNext from then on.
RULE_CHECK_EVENT = "erpnext_rule_checked"


def session_read_erpnext(session_id: str | None) -> bool:
    """Whether the conversation ``session_id`` read ERPNext in any turn, took
    in what one read (``CARRIED_EVENT``), holds a meeting's brief
    (``BRIEF_EVENT``) or checked an approval limit (``RULE_CHECK_EVENT``), by
    the audit log. False for no id. Fails closed."""
    if not session_id:
        return False
    try:
        from openexecutive.audit.logger import get_audit_logger

        audit = get_audit_logger()
        # Every owner's rows: a teammate's turn writes its rows as theirs
        # (private_to_person), and those count as much as the principal's.
        return bool(
            audit.query(
                event_type="tool_invocation", session_id=session_id, q="mcp:erpnext__", limit=1, all_owners=True
            )
            or audit.query(event_type=CARRIED_EVENT, session_id=session_id, limit=1, all_owners=True)
            or audit.query(event_type=BRIEF_EVENT, session_id=session_id, limit=1, all_owners=True)
            or audit.query(event_type=RULE_CHECK_EVENT, session_id=session_id, limit=1, all_owners=True)
        )
    except Exception:
        logger.warning("couldn't check whether a conversation read ERPNext — keeping it private", exc_info=True)
        return True


def conversation_read_erpnext(session: Any) -> bool:
    """Whether this conversation has read ERPNext in any turn: the session's
    flag, else :func:`session_read_erpnext` for its id (and then the flag is
    set). Fails closed."""
    if getattr(session, "read_erpnext", False) is True:
        return True
    session_id = getattr(session, "session_id", None)
    found = session_read_erpnext(session_id) or _left_a_draft_card(session_id)
    if found and session is not None:
        # A frozen stand-in still gets the answer.
        with contextlib.suppress(Exception):
            session.read_erpnext = True
    return found


def _left_a_draft_card(session_id: Any) -> bool:
    """Whether conversation ``session_id`` left an ERPNext draft card: its
    later turns are told what became of it
    (``erpnext_drafts.decided_cards_note``), so it counts as having read
    ERPNext. Fails closed: an unreadable ledger answers yes."""
    if not isinstance(session_id, str) or not session_id:
        return False
    try:
        from openexecutive.integrations.erpnext_drafts import conversation_has_cards

        return conversation_has_cards(session_id)
    except Exception:
        logger.warning("couldn't check whether the conversation left a draft card — keeping it private", exc_info=True)
        return True


def mark_carried(session_id: str | None, from_session_ids: set[str]) -> bool:
    """Record, lastingly, that ``session_id`` took in what the conversations
    ``from_session_ids`` read from ERPNext, so every later turn of it counts
    as having read ERPNext (a channel adapter builds a new Session per
    message, and a restart rebuilds them all). False when it couldn't be
    recorded: the caller then withholds what it would have carried."""
    if not session_id:
        return False
    try:
        from openexecutive.audit.logger import get_audit_logger

        row = get_audit_logger().log(
            CARRIED_EVENT,
            "Took in an earlier chat that read ERPNext",
            session_id=session_id,
            details={"from_sessions": sorted(from_session_ids)[:20]},
        )
        return row is not None
    except Exception:
        logger.warning("couldn't record that a conversation took in ERPNext figures", exc_info=True)
        return False


# ── Reads outside someone's own turn, for workflow runs' documents ──────────
#
# A workflow run's document can be shared by link only when no ERPNext read
# happened outside someone's own turn while the run was going: a run's
# reads aren't tied to its id (it has no one place it runs from), so the
# record is by time. A run that started before the record began, is still
# going, or overlaps a read that couldn't be recorded counts as one that read
# ERPNext.

_READS_TABLE = "erpnext_reads_outside_turns"
# Reads this process couldn't write down: their times, so a run around one
# still counts as having read ERPNext until a restart (logged too).
_UNRECORDED: list[str] = []
_FINISHED = frozenset({"done", "error", "stopped"})


def own_turn(session: Any) -> bool:
    """Whether ``session`` is someone's own turn, whose ERPNext reads the
    audit log ties to it: the web chat, a chat channel or the command line,
    watched, not another AI app's call."""
    if session is None or getattr(session, "unattended", False) is True:
        return False
    if getattr(session, "from_mcp_client", False) is True:
        return False
    return bool(
        getattr(session, "from_web_chat", False)
        or getattr(session, "origin_channel", "")
        or getattr(session, "from_cli", False)
    )


def _now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()


def _reads_conn() -> Any:
    import sqlite3
    from pathlib import Path

    from openexecutive.memory import episodic

    path = Path(episodic.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {_READS_TABLE} ("  # noqa: S608 — constant table name
        "id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL)"
    )
    # When the record began: a run older than this was never watched.
    if conn.execute(f"SELECT 1 FROM {_READS_TABLE} WHERE kind = 'since'").fetchone() is None:  # noqa: S608
        conn.execute(f"INSERT INTO {_READS_TABLE} (at, kind) VALUES (?, 'since')", (_now(),))  # noqa: S608
    conn.commit()
    return conn


def start_recording() -> None:
    """Begin the record (idempotent). Never raises."""
    try:
        _reads_conn().close()
    except Exception:
        logger.warning("couldn't start the record of ERPNext reads outside a turn", exc_info=True)


def _record_read() -> bool:
    """Write down a read now. False when it couldn't be written: it is kept
    in this process's memory instead. Never raises."""
    at = _now()
    try:
        conn = _reads_conn()
        try:
            conn.execute(f"INSERT INTO {_READS_TABLE} (at, kind) VALUES (?, 'read')", (at,))  # noqa: S608
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception:
        logger.error("couldn't record an ERPNext read outside a turn; runs around it count as reading ERPNext")
        _UNRECORDED.append(at)
        return False


def note_outside_read(session: Any) -> bool:
    """Record that ERPNext was just read outside someone's own turn: no
    session, an unattended or code-built one, another AI app's call, or a
    workflow step's call (``erpnext_caller.in_workflow_call``) whatever
    session it runs under. False when such a read couldn't be written down
    (the gateway then refuses the call); True otherwise. Never raises."""
    try:
        from openexecutive.orchestrator.erpnext_caller import in_workflow_call

        if own_turn(session) and not in_workflow_call():
            return True
    except Exception:
        logger.warning("couldn't tell whose turn an ERPNext read was in — recording it", exc_info=True)
    return _record_read()


def note_run_input() -> bool:
    """A workflow run was just started, or a waiting one answered, by the
    current turn (``workflows.persistence``): what it is given (inputs, a
    note, an answer) comes from that turn's context. Unless that is someone's
    own turn in a conversation that read no ERPNext, count it as a read inside
    the run, so its document isn't shared by link: a chat that read ERPNext,
    an unattended or code-built session, another AI app, and no session at all
    (a scheduled run's inputs were written in some earlier turn). False when
    such a read couldn't be written down. Never raises."""
    try:
        from openexecutive.orchestrator.schedule_tools import current_session

        session = current_session.get()
        if own_turn(session) and not conversation_read_erpnext(session):
            return True
    except Exception:
        logger.warning("couldn't tell what a run was started from — counting it as an ERPNext read", exc_info=True)
    return _record_read()


def run_read_erpnext(run_id: str) -> bool:
    """Whether workflow run ``run_id`` counts as having read ERPNext: True
    unless it started after the record began, has finished, and no read
    outside someone's own turn (recorded or not) fell between its start and
    its last update. An unknown run is True. Raises on a database error, so
    a caller can fail closed."""
    from openexecutive.workflows.persistence import get_run

    run = get_run(run_id)
    if run is None or str(run.get("status") or "") not in _FINISHED:
        return True
    started, ended = str(run.get("created_at") or ""), str(run.get("updated_at") or "")
    if not started or not ended:
        return True
    if any(started <= at <= ended for at in _UNRECORDED):
        return True
    conn = _reads_conn()
    try:
        since = conn.execute(f"SELECT MIN(at) FROM {_READS_TABLE} WHERE kind = 'since'").fetchone()[0]  # noqa: S608
        if since is None or started < since:
            return True
        hit = conn.execute(
            f"SELECT 1 FROM {_READS_TABLE} WHERE kind = 'read' AND at >= ? AND at <= ? LIMIT 1",  # noqa: S608
            (started, ended),
        ).fetchone()
    finally:
        conn.close()
    return hit is not None
