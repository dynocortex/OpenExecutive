"""Prepare on a meeting's page: the party search and the press that turns
the ERP's ``party_brief`` into a conversation of the person's own.

Both run only on the person's own request, verified as them
(``meeting_brief.home_person``, and again inside the marker), never from a
host's page, the scheduler or a turn: each ERP call is one call under
``erpnext_caller.party_brief_as``, as their own ERPNext user, which takes
the request's caller and checks it once more. Nothing here is offered to a
model as a tool: the one model call is the brief's summary, which has no
tools.

**The search** (``search``): ``find_parties`` with the letters they typed
(3 to 60) and, optionally, a party type, from the page of a meeting they
opened today: GET /today/meetings/{ref} found it in their own calendar and
noted it here (``note_opened``, per person and ref, in this process, until
the company's day ends). Any other ref is the unknown meeting's 404.
``SEARCHES_PER_HOUR`` per person in this process. It writes nothing.

**The press** (``prepare``), for a meeting the route has just found again
in their own calendar: ``party_brief`` for the party they chose (and the
company, when they chose one). An answer that isn't the shared shape
exactly (``party_brief.brief``) is a failed read. Every string in it
(``party_brief.erp_text``) then goes through the content check every other
ERP read goes through (``orchestrator.content_scan.scan``): flagged
(``erp_flagged``) or not checked (``erp_unchecked``), nothing is made and
the person is told so in fixed words. Once the read's marker has closed,
one model call writes three or four sentences above the one-pager, held to
the answer's figures by the answer check's code (``briefing.meeting_summary``;
the answer check was bound to the read, so its one result is the gateway's
own). Any failure there leaves the summary out, and the one-pager stands
alone. Then, in this order:

1. a new conversation owned by them (``session_store.create_session``),
   titled in code ("Brief: <party> · <weekday> <date>, <time>");
2. marked theirs alone (``mark_mail_private``), since it came from their
   calendar;
3. marked as having read the ERP: its ``meeting_brief_prepared`` audit row,
   which ``audit.erpnext_reads.session_read_erpnext`` counts, private to
   them, naming the tool and the party type only (never the party, the
   company, or the meeting's title or attendees), under the turn id
   ``meeting-brief:<id>`` that the usage report's ``meeting_brief`` kind
   counts. It comes before the message so the conversation never holds the
   ERP's figures unmarked;
4. the summary, if any, and the one-pager (``party_brief.one_pager``) as
   the Executive's first message;
5. a ``meeting_briefs`` row: the person, the meeting's ref, the
   conversation, the party type and when. Rows older than ``KEEP_DAYS`` are
   deleted on each write. It gives Home's row ``prepared`` and its "Open".

If any step fails, the conversation and its audit row are deleted, so the
usage report counts only briefs that landed. When the ERP refuses, nothing
is made, and the person is told why in fixed words (``party_brief.refusal``).

**Caps.** One press at a time per person, and ``BRIEFS_PER_DAY`` a day: the
presses that reached the ERP on the company's day, made or not (counted in
this process, ``_pressed``), or their ``meeting_briefs`` rows of that day
when there are more (after a restart). A press refused before the calendar
or the ERP is read doesn't count.

Nothing here logs a title, an attendee, an address or a party: the process
log carries codes and error types only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openexecutive.briefing import party_brief

if TYPE_CHECKING:
    from openexecutive.briefing.meeting_brief import Meeting
    from openexecutive.people.models import Person

logger = logging.getLogger(__name__)

TABLE = "meeting_briefs"
PREPARED_EVENT = "meeting_brief_prepared"
TURN_PREFIX = "meeting-brief:"
BRIEFS_PER_DAY = 10
SEARCHES_PER_HOUR = 30
KEEP_DAYS = 2
CALL_TIMEOUT_S = 30.0


class PressRefused(Exception):
    """A search or press that can't go ahead: an HTTP status, a code and the
    words the person sees."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Prepared:
    """A brief made: its conversation, the company it is for and the
    others with this party's documents."""

    session_id: str
    title: str
    company: str
    other_companies: tuple[str, ...]


def _now() -> datetime:
    return datetime.now(UTC)


def _db() -> Path:
    from openexecutive.memory import episodic

    return Path(episodic.DB_PATH)


def tools_pinned() -> bool:
    """Whether this install pins both tools (their pin pair has landed)."""
    from openexecutive.orchestrator.erpnext_tool_pin import TOOL_DIGESTS

    return all(t.removeprefix("erpnext__") in TOOL_DIGESTS for t in _tools())


def _tools() -> tuple[str, str]:
    from openexecutive.orchestrator.erpnext_caller import FIND_PARTIES_TOOL, PARTY_BRIEF_TOOL

    return PARTY_BRIEF_TOOL, FIND_PARTIES_TOOL


# --------------------------------------------------------------------------- #
# Caps
# --------------------------------------------------------------------------- #

_busy: set[int] = set()
_busy_lock = threading.Lock()
# person id → monotonic times of their searches in the last hour.
_searches: dict[int, deque[float]] = {}
# person id → (the company's day, how many presses reached the ERP on it).
_pressed: dict[int, tuple[str, int]] = {}
# (person id, ref) → the company's day they opened that meeting's page.
_opened: dict[tuple[int, str], str] = {}


@contextmanager
def one_at_a_time(person_id: int) -> Iterator[None]:
    """Hold this person's one press; raises ``PressRefused`` while another
    of theirs is under way in this process."""
    with _busy_lock:
        if person_id in _busy:
            raise PressRefused(429, "busy", "A brief is already being prepared for you. Wait for it to finish.")
        _busy.add(person_id)
    try:
        yield
    finally:
        with _busy_lock:
            _busy.discard(person_id)


def _take_search(person_id: int, at: float | None = None) -> bool:
    stamp = time.monotonic() if at is None else at
    with _busy_lock:
        held = _searches.setdefault(person_id, deque())
        while held and stamp - held[0] >= 3600:
            held.popleft()
        if len(held) >= SEARCHES_PER_HOUR:
            return False
        held.append(stamp)
        return True


def _pressed_on(person_id: int, day: str) -> int:
    with _busy_lock:
        held = _pressed.get(person_id)
    return held[1] if held is not None and held[0] == day else 0


def _count_press(person_id: int, day: str) -> None:
    """One more press of ``person_id``'s that reached the ERP on ``day``."""
    with _busy_lock:
        held = _pressed.get(person_id)
        _pressed[person_id] = (day, (held[1] if held is not None and held[0] == day else 0) + 1)


def note_opened(person_id: int, ref: str, now: datetime | None = None) -> None:
    """``person_id`` opened the page of their meeting ``ref`` (found in
    their calendar just now): its search may run until the company's day
    ends. Earlier days' notes are dropped."""
    day = _local_day(now or _now())
    with _busy_lock:
        for key in [k for k, d in _opened.items() if d != day]:
            del _opened[key]
        _opened[(person_id, ref)] = day


def opened_today(person_id: int, ref: str, now: datetime | None = None) -> bool:
    """Whether ``person_id`` opened the page of meeting ``ref`` on the
    company's day (``note_opened``)."""
    day = _local_day(now or _now())
    with _busy_lock:
        return _opened.get((person_id, ref)) == day


def reset() -> None:
    """Forget every press under way, every search and press counted and
    every page opened (tests)."""
    with _busy_lock:
        _busy.clear()
        _searches.clear()
        _pressed.clear()
        _opened.clear()


# --------------------------------------------------------------------------- #
# meeting_briefs
# --------------------------------------------------------------------------- #


def _local_day(now: datetime) -> str:
    from openexecutive.memory.workspace_settings import get_user_timezone

    return now.astimezone(get_user_timezone()).date().isoformat()


def _create(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE} ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, person_id INTEGER NOT NULL, ref TEXT NOT NULL, "
        "session_id TEXT NOT NULL, party_type TEXT NOT NULL, day TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_person ON {TABLE} (person_id, day)")


def _has_table(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (TABLE,)
    ).fetchone() is not None


def briefs_on(person_id: int, day: str, *, db_path: Path | None = None) -> int:
    """How many briefs ``person_id`` made on the company's ``day``. Read
    only: no table is no briefs."""
    path = db_path or _db()
    if not path.exists():
        return 0
    conn = sqlite3.connect(str(path))
    try:
        if not _has_table(conn):
            return 0
        row = conn.execute(
            f"SELECT COUNT(*) FROM {TABLE} WHERE person_id = ? AND day = ?",  # noqa: S608 — constant table name
            (person_id, day),
        ).fetchone()
    finally:
        conn.close()
    return int(row[0])


def record(
    person_id: int, ref: str, session_id: str, party_type: str, now: datetime, *, db_path: Path | None = None,
) -> None:
    """Write the press's row, and delete every row older than KEEP_DAYS."""
    conn = sqlite3.connect(str(db_path or _db()))
    try:
        _create(conn)
        conn.execute(
            f"DELETE FROM {TABLE} WHERE created_at < ?",  # noqa: S608 — constant table name
            ((now - timedelta(days=KEEP_DAYS)).isoformat(),),
        )
        conn.execute(
            f"INSERT INTO {TABLE} (person_id, ref, session_id, party_type, day, created_at) "  # noqa: S608
            "VALUES (?, ?, ?, ?, ?, ?)",
            (person_id, ref, session_id, party_type, _local_day(now), now.isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


def prepared_for(person_id: int, now: datetime | None = None, *, db_path: Path | None = None) -> dict[str, str]:
    """Each of ``person_id``'s meetings (by ref) with a brief from the last
    KEEP_DAYS whose conversation is still theirs, to the latest one's id.
    Read only, for GET /today: no table, or none, is ``{}``. Never raises."""
    path = db_path or _db()
    if not path.exists():
        return {}
    since = ((now or _now()) - timedelta(days=KEEP_DAYS)).isoformat()
    try:
        conn = sqlite3.connect(str(path))
    except sqlite3.Error:
        return {}
    try:
        if not _has_table(conn):
            return {}
        rows = conn.execute(
            f"SELECT b.ref, b.session_id FROM {TABLE} b "  # noqa: S608 — constant table name
            "JOIN sessions s ON s.session_id = b.session_id AND s.caller_person_id = b.person_id "
            "WHERE b.person_id = ? AND b.created_at >= ? ORDER BY b.id",
            (person_id, since),
        ).fetchall()
    except sqlite3.Error as exc:
        logger.warning("meeting_press: reading the briefs failed (%s)", type(exc).__name__)
        return {}
    finally:
        conn.close()
    return {str(ref): str(session_id) for ref, session_id in rows}


# --------------------------------------------------------------------------- #
# The ERP call
# --------------------------------------------------------------------------- #


async def _ask(
    tool: str, arguments: dict[str, Any], person: Person, caller: Any, *, calling: Callable[[], None] | None = None,
) -> Any:
    """One call of ``tool`` as ``person`` under its marker: the parsed
    answer. ``calling`` runs just before the call goes to the ERP, once the
    marker holds. Raises ``PressRefused`` when the call can't be made or the
    ERP refuses."""
    from openexecutive.orchestrator import erpnext_caller
    from openexecutive.orchestrator.mcp_gateway import gateway_server_names, get_active_gateway
    from openexecutive.prompts.connected_systems import ERPNEXT_SERVER

    gateway = get_active_gateway()
    if gateway is None or ERPNEXT_SERVER not in gateway_server_names(gateway):
        raise PressRefused(503, "erp_unavailable", "The ERP isn't connected right now.")
    try:
        with erpnext_caller.party_brief_as(arguments, person, tool=tool, caller=caller):
            if calling is not None:
                calling()
            raw = await asyncio.wait_for(
                gateway.call_tool({"name": tool, "arguments": arguments}), timeout=CALL_TIMEOUT_S,
            )
    except erpnext_caller.WatchRefused as refused:
        logger.info("meeting_press: the read wasn't marked (%s)", refused.reason)
        if refused.reason in ("watch-needs-keys", "key-malformed"):
            raise PressRefused(409, "erp_access_off", "Per-person access to the ERP is off here.") from None
        raise PressRefused(404, "gone", "That meeting isn't on your calendar any more.") from None
    except TimeoutError:
        raise PressRefused(504, "erp_timeout", "The ERP didn't answer in time. Try again in a moment.") from None
    except Exception as exc:
        logger.warning("meeting_press: the ERP call failed (%s)", type(exc).__name__)
        raise PressRefused(502, "erp_failed", "The ERP didn't answer just now. Try again in a moment.") from None
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else None
    except (TypeError, ValueError, RecursionError):
        parsed = None
    if isinstance(parsed, dict) and "error" not in parsed:
        return parsed
    said = parsed.get("error") if isinstance(parsed, dict) else raw
    code, message = party_brief.refusal(str(said or ""), party_type=arguments.get("party_type"))
    logger.info("meeting_press: the ERP refused (%s)", code)
    raise PressRefused(409 if code in ("not_shared", "erp_off") else 502, code, message)


def _check_pinned() -> None:
    if not tools_pinned():
        raise PressRefused(409, "not_shared", party_brief.NOT_SHARED)


# --------------------------------------------------------------------------- #
# The search
# --------------------------------------------------------------------------- #


async def search(
    person: Person, caller: Any, ref: str, text: str, party_type: str | None = None,
) -> tuple[list[party_brief.Party], bool]:
    """The parties ``find_parties`` finds for ``text`` as ``person``, from
    the page of their meeting ``ref`` (opened today, ``note_opened``), and
    whether there were more. Raises ``PressRefused``."""
    from openexecutive.orchestrator.erpnext_caller import FIND_PARTIES_TOOL

    _check_pinned()
    if person.id is None or not opened_today(person.id, ref):
        raise PressRefused(404, "gone", "That meeting isn't on your calendar any more.")
    if not _take_search(person.id):
        raise PressRefused(429, "search_limit", "That's a lot of searches. Try again in a while.")
    arguments: dict[str, Any] = {"text": text}
    if party_type is not None:
        arguments["party_type"] = party_type
    answer = await _ask(FIND_PARTIES_TOOL, arguments, person, caller)
    found = party_brief.parties(answer, party_type=party_type)
    if found is None:
        logger.info("meeting_press: the search's answer wasn't the agreed shape")
        raise PressRefused(502, "bad_answer", "The ERP's answer couldn't be read. Try again in a moment.")
    return found


# --------------------------------------------------------------------------- #
# The press
# --------------------------------------------------------------------------- #


def check_day_cap(person_id: int, now: datetime | None = None) -> None:
    """Raises ``PressRefused`` once ``person_id`` has pressed BRIEFS_PER_DAY
    times on the company's day: the presses that reached the ERP, made or
    not, or the briefs made, whichever is more."""
    day = _local_day(now or _now())
    if max(_pressed_on(person_id, day), briefs_on(person_id, day)) >= BRIEFS_PER_DAY:
        raise PressRefused(429, "day_limit", f"You've prepared {BRIEFS_PER_DAY} briefs today. Try again tomorrow.")


def ready(person_id: int, now: datetime | None = None) -> None:
    """Whether a press may start, before the calendar is read: both tools
    pinned and the day's cap not reached. Raises ``PressRefused``."""
    _check_pinned()
    check_day_cap(person_id, now)


def _who_decides() -> str:
    from openexecutive.integrations.erpnext_credit import who_can_prepare

    try:
        names = who_can_prepare(None)
    except Exception as exc:
        logger.warning("meeting_press: reading who decides on credit failed (%s)", type(exc).__name__)
        return "your credit controller"
    if names == "your credit controller":
        return names
    return f"{names} (customer credit authority)"


def _land(
    person: Person, *, ref: str, title: str, text: str, details: dict[str, Any], actor: str, now: datetime,
    session_id: str, turn_id: str,
) -> str:
    """The conversation ``session_id``, its two marks (the audit row under
    ``turn_id``), its first message and the press's row, in that order; on
    any failure the conversation and the audit row are deleted and the error
    raised."""
    from openexecutive.audit.logger import get_audit_logger
    from openexecutive.memory.session_store import (
        create_session,
        delete_session,
        mark_mail_private,
        save_message,
        update_session_timestamp,
    )

    if person.id is None:
        raise RuntimeError("no person")
    path = _db()
    create_session(session_id, title, now.isoformat(), caller_person_id=person.id, db_path=path)
    row: int | None = None
    try:
        if mark_mail_private(session_id, person.id, path, history_len=0) != person.id:
            raise RuntimeError("the conversation isn't theirs")
        row = get_audit_logger().log(
            PREPARED_EVENT,
            "Prepared a meeting brief from the ERP",
            session_id=session_id,
            turn_id=turn_id,
            actor=actor,
            details=details,
            private=bool(person.is_principal),
            private_to_person=None if person.is_principal else person.id,
        )
        if row is None:
            raise RuntimeError("the audit row wasn't written")
        save_message(session_id, "assistant", text, db_path=path)
        update_session_timestamp(session_id, db_path=path)
        record(person.id, ref, session_id, details["party_type"], now, db_path=path)
    except Exception:
        with suppress(Exception):
            delete_session(session_id, db_path=path)
        if row is not None:
            # Written first so the conversation is never unmarked; a brief
            # that didn't land isn't one the usage report counts.
            with suppress(Exception):
                get_audit_logger().withdraw(row, PREPARED_EVENT)
        raise
    return session_id


async def prepare(
    person: Person,
    caller: Any,
    meeting: Meeting,
    *,
    party_type: str,
    party: str,
    company: str | None = None,
    actor: str = "api",
    found: str = party_brief.PICKED_BY_YOU,
    now: datetime | None = None,
) -> Prepared:
    """The brief for ``meeting`` (found again in their calendar by the
    caller) on the party they chose, as a new conversation of theirs.
    Raises ``PressRefused``; the caller holds ``one_at_a_time``."""
    from openexecutive.briefing import meeting_summary
    from openexecutive.orchestrator import answer_check, content_scan
    from openexecutive.orchestrator.erpnext_caller import PARTY_BRIEF_TOOL

    if person.id is None:
        raise PressRefused(404, "gone", "That meeting isn't on your calendar any more.")
    _check_pinned()
    check_day_cap(person.id, now)
    arguments: dict[str, Any] = {"party_type": party_type, "party": party}
    if company is not None:
        arguments["company"] = company
    # Once the call goes to the ERP, the press counts toward the day's cap,
    # whatever comes of it.
    pid, day = person.id, _local_day(now or _now())
    # The answer check holds the summary to this read's result, noted by the
    # gateway as for any checked read (the morning brief's way: its context
    # call is the service caller's).
    check = answer_check.AnswerCheckTurn(brief=True)
    with answer_check.collect(check):
        answer = await _ask(
            PARTY_BRIEF_TOOL, arguments, person, caller, calling=lambda: _count_press(pid, day),
        )
    result = party_brief.brief(answer, party_type=party_type, party=party, company=company)
    if result is None:
        logger.info("meeting_press: the brief's answer wasn't the agreed shape")
        raise PressRefused(502, "bad_answer", "The ERP's answer couldn't be read, so no brief was made.")
    # What the ERP sent becomes the Executive's first message, which later
    # turns read as history and never check again: it is checked here, as
    # every other ERP read is, and only a clean verdict makes a brief.
    verdict = await content_scan.scan(party_brief.erp_text(result))
    if verdict.flagged:
        logger.info("meeting_press: the check flagged the ERP's answer (%s)", ",".join(verdict.categories))
        raise PressRefused(502, "erp_flagged", party_brief.FLAGGED)
    if verdict.unchecked:
        logger.info("meeting_press: the ERP's answer couldn't be checked")
        raise PressRefused(503, "erp_unchecked", party_brief.UNCHECKED)
    decides = await asyncio.to_thread(_who_decides) if "credit" in result else ""
    text = party_brief.one_pager(result, start=meeting.start, end=meeting.end, found=found, decides_people=decides)
    title = party_brief.conversation_title(result, meeting.start)
    session_id = str(uuid.uuid4())
    turn_id = f"{TURN_PREFIX}{uuid.uuid4().hex[:12]}"
    # After the marker has closed: the gateway refuses Home's reads inside an
    # answer-check run, and the check's own call runs here. Never the
    # meeting's title, place or attendees.
    lead = await meeting_summary.summary(
        result, check, start=meeting.start, end=meeting.end, decides_people=decides, person_id=person.id,
        session_id=session_id, turn_id=turn_id,
    )
    if lead:
        text = party_brief.with_summary(lead, text)
    # Kinds only: the party and the company stay in the conversation.
    details = {"tool": PARTY_BRIEF_TOOL, "party_type": party_type}
    try:
        session_id = await asyncio.to_thread(
            _land, person, ref=meeting.ref, title=title, text=text, details=details, actor=actor,
            now=now or _now(), session_id=session_id, turn_id=turn_id,
        )
    except Exception as exc:
        logger.warning("meeting_press: saving the brief failed (%s)", type(exc).__name__)
        raise PressRefused(500, "not_saved", "The brief couldn't be saved. Try again in a moment.") from None
    logger.info("meeting_press: prepared a brief")
    return Prepared(
        session_id=session_id, title=title, company=result["company"],
        other_companies=tuple(result["other_companies"]),
    )


__all__ = [
    "BRIEFS_PER_DAY",
    "PREPARED_EVENT",
    "SEARCHES_PER_HOUR",
    "TABLE",
    "TURN_PREFIX",
    "PressRefused",
    "Prepared",
    "briefs_on",
    "check_day_cap",
    "note_opened",
    "one_at_a_time",
    "opened_today",
    "prepare",
    "prepared_for",
    "ready",
    "record",
    "reset",
    "search",
    "tools_pinned",
]
