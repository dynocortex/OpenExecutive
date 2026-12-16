"""Home's "Meetings to prepare": a person's meetings with someone outside
the company, today's still ahead and tomorrow's, each with a page of its own.

**Whose Home.** Checked in code on every load (``home_person``), before
anything is read:

- an active team member with an email, never a demo person;
- Act as me allowed and on for them, and Read my calendar on
  (``delegation.settings``, ``delegation.calendar``). Their mailbox opening
  as theirs is checked at each calendar read, as the morning brief's own
  read checks it (``briefing.top_three``);
- the request verified as them (``delegation.verified.caller_refusal``):
  the principal by their signed sign-in or local login, a teammate by their
  signed sign-in only, since local login passes the operator for any email;
- per-person ERPNext access on (``erpnext_caller.signing_setting``);
- ``MEETING_BRIEF`` covering them: ``principal`` (the principal alone) or
  ``all``. Unset, or any other value, is off: no rows, and the page's read
  answers 404.

**Which meetings.** From one read of their own calendar for today and
tomorrow, in the company's time zone: timed meetings (not all-day) that
haven't ended, that they organized or accepted (tentatively too; never
declined or unanswered, since an invite from a stranger can name anyone),
with at least one attendee outside the company. Outside is an address that
isn't theirs (primary or alias), isn't a team member's
(``identity.resolve_email_sender``) and isn't on the company's own domains;
a free-mail address counts. A name with no address doesn't count, nor does
a room: Google's are on ``resource.calendar.google.com``, and an Outlook
room's mailbox is on the company's own domain. The organizer counts as an
attendee (Outlook lists them apart). At most ``MAX_MEETINGS``, soonest first.

**A row** carries the day, start and end (ISO 8601 with the company's
offset), the title cut to one line of 80 characters, how many people
outside, ``prepared`` (set by GET /today from the person's
``meeting_briefs`` rows, ``briefing.meeting_press``, never here), and
an opaque ``ref``: a keyed hash of the person's id and the event's id
(``ref_for``), never a provider's id. Never an attendee or a party. The key
is this install's own: a random key made the first time a ref is, kept in
``meeting_brief_key``, and never derived from any secret, so nothing outside
the install can work a ref out.

**How it is read.** Never on the request path and never by the scheduler:
``GET /today`` serves what this process already holds (``rows_for``), then
queues one background read (``refresh``) at most every
``READ_EVERY_SECONDS`` per person. A miss shows nothing until the next
load. The read is one call to their calendar with a ``READ_TIMEOUT_SECONDS``
timeout, and what is kept is the rows alone, in memory, with no attendee,
under the address they had when it was read: a held list is served only
while that is still their address, and is dropped when a load finds the
checks no longer pass, when it is too old, or when they turn Act as me or
Read my calendar off. Neither read records a sign-in notice
(``gmail_status(notify=False)``): a GET tells nobody their sign-in broke.
It is attached last in ``today._today_for``, never in ``_build_today``, so
the scheduler's tick (which builds Home for the principal's narrative) never
reads a calendar for it, and the narrative never sees the list.

**The page's read** (``meeting``): ``GET /today/meetings/{ref}`` reads their
calendar again for the two days and finds the meeting by ``ref``, then
returns its outside attendees' names and addresses, from their own
calendar, to them alone. It reads no ERPNext and writes nothing. Its
``parties`` list stays empty: a meeting's parties come from the person's
own party links, and this release has no links code to ask, so the page's
picker finds the party (``briefing.meeting_press``). (The first ref an
install ever makes writes its key; nothing else.)

**The one write.** The first background read of a local day that lists a
meeting writes one ``meeting_brief_offered`` audit row for that person,
private to them, holding the count alone. The day of each person's last row
is kept in ``meeting_brief_days``, so a restart or a second process doesn't
write it twice. Nothing here logs a title, an attendee, an address, a
domain or a party: the process log carries counts and error types only.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from openexecutive.people.models import Person

logger = logging.getLogger(__name__)

SWITCH_ENV = "MEETING_BRIEF"
MAX_MEETINGS = 8
TITLE_MAX = 80
READ_EVERY_SECONDS = 15 * 60
READ_TIMEOUT_SECONDS = 4.0
# Rows older than this are not served at all (a stalled background read).
_HARD_MAX_AGE_SECONDS = 3 * 60 * 60
# Events asked of the calendar for the two days.
_READ_MAX_EVENTS = 100
# Rooms and other resources on Google Calendar.
_GOOGLE_RESOURCE_DOMAIN = "resource.calendar.google.com"
# The answers that put a meeting on the list: never declined or unanswered.
_ATTENDING = frozenset({"organizer", "accepted", "tentative"})
# What a ref looks like (the desk skips any other): URL-safe base64.
REF_LENGTH = 22
REF_RE = re.compile(r"[A-Za-z0-9_-]{8,32}")
# "Name <address>", as the calendar reads give an attendee, and an address.
_NAMED = re.compile(r"(.*?)\s*<([^<>]*)>")
_ADDRESS = re.compile(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+")

OFFERED_EVENT = "meeting_brief_offered"
DAYS_TABLE = "meeting_brief_days"
KEY_TABLE = "meeting_brief_key"


@dataclass(frozen=True)
class Meeting:
    """One listed meeting, as kept in memory: no attendee in it."""

    ref: str
    day: str
    start: str
    end: str
    title: str
    outside: int
    prepared: bool = False


@dataclass(frozen=True)
class Attendee:
    name: str
    email: str


@dataclass(frozen=True)
class MeetingDetail:
    """One meeting for its own page: the row, and who is outside."""

    meeting: Meeting
    attendees: tuple[Attendee, ...]


class CalendarUnavailable(Exception):
    """Their calendar couldn't be read just now. Its message is a code:
    ``NOT_CONNECTED``, or the type of the error the read raised."""


NOT_CONNECTED = "not_connected"


def _now() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------------------- #
# The switch and whose Home
# --------------------------------------------------------------------------- #


def switch() -> str:
    """``principal``, ``all``, or "" (off). Never raises."""
    try:
        from openexecutive.config import get_settings

        raw = (get_settings().meeting_brief or "").strip().lower()
    except Exception:
        raw = os.environ.get(SWITCH_ENV, "").strip().lower()
    return raw if raw in ("principal", "all") else ""


def _covers(person: Person, mode: str) -> bool:
    return mode == "all" or (mode == "principal" and bool(person.is_principal))


def _load_person(person_id: int) -> Person | None:
    from openexecutive.people.store import get_person

    return get_person(person_id)


def _is_demo(person: Person) -> bool:
    from openexecutive.people.demo import is_demo_person

    return bool(person.demo) or is_demo_person(person.id)


def _delegation_on(person: Person) -> bool:
    from openexecutive.delegation import calendar
    from openexecutive.delegation import settings as delegation_settings

    return (
        delegation_settings.can_delegate(person)
        and delegation_settings.is_enabled(person.id)
        and calendar.enabled(person.id)
    )


def _erp_access_on() -> bool:
    from openexecutive.orchestrator.erpnext_caller import signing_setting

    return bool(signing_setting())


def verified_as(person: Person, request: Any) -> bool:
    """Whether ``request`` is ``person`` themselves: the principal by their
    signed sign-in or local login, a teammate by their signed sign-in only
    (``caller_refusal`` passes the local operator for any address, which is
    the owner at the keyboard, never a teammate)."""
    from openexecutive.api import caller as api_caller
    from openexecutive.delegation.verified import caller_refusal

    email = (person.email or "").strip().lower()
    if not email:
        return False
    who = api_caller.caller(request)
    if caller_refusal(who, email) is not None:
        return False
    if person.is_principal:
        return True
    return api_caller.signing_on() and who.kind == "user" and who.email == email


def home_person(person_id: int | None, request: Any) -> Person | None:
    """The person whose Home may list meetings to prepare, or None. Every
    check but the mailbox's (made at each read) runs here, on every load.
    Never raises: anything unreadable is a no. A no drops whatever this
    process holds for ``person_id``."""
    person = _home_person(person_id, request)
    if person is None and person_id is not None:
        forget(person_id)
    return person


def _home_person(person_id: int | None, request: Any) -> Person | None:
    mode = switch()
    if not mode or person_id is None:
        return None
    try:
        person = _load_person(person_id)
        if (
            person is None
            or person.id is None
            or not person.active
            or person.kind != "team"
            or not (person.email or "").strip()
            or not _covers(person, mode)
            or _is_demo(person)
            or not _erp_access_on()
            or not verified_as(person, request)
            or not _delegation_on(person)
        ):
            return None
    except Exception as exc:
        logger.warning("meeting_brief: checking whose Home failed (%s)", type(exc).__name__)
        return None
    return person


# --------------------------------------------------------------------------- #
# Outside attendees
# --------------------------------------------------------------------------- #


def _who(entry: str) -> tuple[str, str]:
    """``("Name", "address")`` from ``"Name <address>"``, a bare address or a
    bare name; the address is lowercased, "" when there is none."""
    text = " ".join((entry or "").split())
    if not text:
        return "", ""
    match = _NAMED.fullmatch(text)
    if match:
        name, address = match.group(1).strip().strip('"'), match.group(2).strip().lower()
    elif " " not in text:
        name, address = "", text.lower()
    else:
        return text, ""
    if not _ADDRESS.fullmatch(address):
        return name or text, ""
    return name, address


def is_room(address: str) -> bool:
    """Whether ``address`` is a Google room or resource calendar. (An
    Outlook room's mailbox is on the company's own domain, so it is inside
    already.)"""
    domain = address.rpartition("@")[2]
    return domain == _GOOGLE_RESOURCE_DOMAIN or domain.endswith("." + _GOOGLE_RESOURCE_DOMAIN)


def default_inside() -> Callable[[str], bool]:
    """Whether an address is the company's: a team member's
    (``resolve_email_sender``) or on one of the company's own domains."""
    from openexecutive.people import identity

    domains = identity.company_domains()

    def inside(address: str) -> bool:
        if domains and identity.company_local(address, domains) is not None:
            return True
        return identity.resolve_email_sender(address) is not None

    return inside


def outside_attendees(
    event: Any, own: Iterable[str], inside: Callable[[str], bool]
) -> list[Attendee]:
    """The event's attendees (its organizer among them) outside the company,
    each once, in the calendar's order. ``own``: the person's addresses."""
    mine = {a.strip().lower() for a in own if a}
    seen: set[str] = set()
    out: list[Attendee] = []
    entries = [str(getattr(event, "organizer", "") or ""), *(str(a) for a in getattr(event, "attendees", ()) or ())]
    for entry in entries:
        name, address = _who(entry)
        if not address or address in seen or address in mine or is_room(address):
            continue
        seen.add(address)
        if inside(address):
            continue
        out.append(Attendee(name=name, email=address))
    return out


# --------------------------------------------------------------------------- #
# Rows
# --------------------------------------------------------------------------- #


# DB path → this install's own key, once read.
_install_keys: dict[str, bytes] = {}


def _install_key(db_path: Path | None = None) -> bytes:
    """A random key made the first time an install needs one and kept in
    its own database (``meeting_brief_key``), so refs are stable for the
    install and differ between installs."""
    path = str(_db_path(db_path))
    held = _install_keys.get(path)
    if held is not None:
        return held
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS {KEY_TABLE} ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), key BLOB NOT NULL)"
        )
        conn.execute(
            f"INSERT OR IGNORE INTO {KEY_TABLE} (id, key) VALUES (1, ?)",  # noqa: S608 — constant table name
            (secrets.token_bytes(32),),
        )
        conn.commit()
        row = conn.execute(f"SELECT key FROM {KEY_TABLE} WHERE id = 1").fetchone()  # noqa: S608
    finally:
        conn.close()
    key = bytes(row[0])
    _install_keys[path] = key
    return key


def _ref_key() -> bytes:
    """The key refs are made with: the install's own random key."""
    return _install_key()


def ref_for(person_id: int, event_id: str) -> str:
    """The opaque, stable ``ref`` of a person's event: never the provider's
    id, which is long and carries ``/``, ``+`` and ``=``."""
    digest = hmac.new(_ref_key(), f"{person_id}:{event_id}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii")[:REF_LENGTH]


def _moment(value: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _one_line(text: object) -> str:
    return " ".join(str(text or "").split())[:TITLE_MAX] or "(no title)"


def _window(now: datetime, tz: tzinfo) -> tuple[date, datetime, datetime]:
    today = now.astimezone(tz).date()
    start = datetime(today.year, today.month, today.day, tzinfo=tz)
    return today, start, start + timedelta(days=2)


def select_meetings(
    events: Iterable[Any],
    *,
    person: Person,
    now: datetime,
    tz: tzinfo,
    inside: Callable[[str], bool],
    limit: int | None = MAX_MEETINGS,
) -> list[tuple[Meeting, list[Attendee]]]:
    """The events that go on the list, each with its outside attendees,
    soonest first, at most ``limit``."""
    from openexecutive.people.identity import addresses_of

    if person.id is None:
        return []
    person_id = person.id
    today, _, _ = _window(now, tz)
    days = {today, today + timedelta(days=1)}
    own = addresses_of(person)
    picked: list[tuple[datetime, Meeting, list[Attendee]]] = []
    for event in events:
        if getattr(event, "all_day", False) or getattr(event, "response", "") not in _ATTENDING:
            continue
        event_id = str(getattr(event, "id", "") or "")
        start = _moment(getattr(event, "start", ""))
        end = _moment(getattr(event, "end", "")) or start
        if not event_id or start is None or end is None or end <= now:
            continue
        local_start = start.astimezone(tz)
        if local_start.date() not in days:
            continue
        outside = outside_attendees(event, own, inside)
        if not outside:
            continue
        meeting = Meeting(
            ref=ref_for(person_id, event_id),
            day=local_start.date().isoformat(),
            start=local_start.isoformat(),
            end=end.astimezone(tz).isoformat(),
            title=_one_line(getattr(event, "title", "")),
            outside=len(outside),
        )
        picked.append((start, meeting, outside))
    picked.sort(key=lambda p: p[0])
    return [(m, o) for _, m, o in (picked if limit is None else picked[:limit])]


def _company_tz() -> tzinfo:
    from openexecutive.memory.workspace_settings import get_user_timezone

    return get_user_timezone()


async def _read_window(person: Person, now: datetime, tz: tzinfo) -> list[Any]:
    """Their own events for today and tomorrow: one read, with a timeout.
    Raises ``CalendarUnavailable`` when their mailbox doesn't open as theirs
    or the read fails."""
    from openexecutive.delegation import calendar
    from openexecutive.delegation.gmail import gmail_for, gmail_status

    email = (person.email or "").strip()
    try:
        mailbox = gmail_for(email)
        # A GET never tells anyone their sign-in broke.
        if await gmail_status(email, gmail=mailbox, notify=False) != "connected":
            raise CalendarUnavailable(NOT_CONNECTED)
        _, start, end = _window(now, tz)
        events: list[Any] = await asyncio.wait_for(
            calendar.events_for(mailbox, start, end, max_results=_READ_MAX_EVENTS),
            timeout=READ_TIMEOUT_SECONDS,
        )
    except CalendarUnavailable:
        raise
    except Exception as exc:
        raise CalendarUnavailable(type(exc).__name__) from None
    return events


async def _meetings_now(
    person: Person, now: datetime, *, limit: int | None = MAX_MEETINGS
) -> list[tuple[Meeting, list[Attendee]]]:
    tz = await asyncio.to_thread(_company_tz)
    events = await _read_window(person, now, tz)
    return await asyncio.to_thread(
        lambda: select_meetings(events, person=person, now=now, tz=tz, inside=default_inside(), limit=limit)
    )


# --------------------------------------------------------------------------- #
# The in-memory list, and the background read
# --------------------------------------------------------------------------- #

# person id → (monotonic read time, the address it was read for, the rows).
# Never an attendee.
_cache: dict[int, tuple[float, str, tuple[Meeting, ...]]] = {}
# person id → monotonic time a read was last queued.
_queued: dict[int, float] = {}


def _address(person: Person) -> str:
    return (person.email or "").strip().lower()


def reset() -> None:
    """Forget every held list and key (tests; a calendar reconnect)."""
    _cache.clear()
    _queued.clear()
    _install_keys.clear()


def forget(person_id: int) -> None:
    """Drop what this process holds for ``person_id``, so their next load
    reads again: Act as me or Read my calendar going off, or a load that
    finds the checks no longer pass. Never raises."""
    _cache.pop(person_id, None)
    _queued.pop(person_id, None)


def rows_for(person: Person, now: datetime | None = None) -> list[Meeting]:
    """What this process holds for ``person``, minus what has ended since:
    only while it was read for the address they have now, and dropped once
    too old. Never calls out."""
    if person.id is None:
        return []
    held = _cache.get(person.id)
    if held is None:
        return []
    if time.monotonic() - held[0] > _HARD_MAX_AGE_SECONDS:
        forget(person.id)
        return []
    if not held[1] or held[1] != _address(person):
        # Read for an address that isn't theirs now: never served again.
        forget(person.id)
        return []
    now = now or _now()
    out: list[Meeting] = []
    for meeting in held[2]:
        end = _moment(meeting.end)
        if end is not None and end > now:
            out.append(meeting)
    return out


def due(person_id: int) -> bool:
    """Claim the next background read for ``person_id``: True at most once
    every ``READ_EVERY_SECONDS`` in this process."""
    at = _queued.get(person_id)
    stamp = time.monotonic()
    if at is not None and stamp - at < READ_EVERY_SECONDS:
        return False
    _queued[person_id] = stamp
    return True


def _still_covered(person_id: int, address: str) -> bool:
    """Whether ``person_id`` still passes every check a background read can
    make (all but the request's, which it has none of), at the address
    ``address`` (or any, when ""). Never raises."""
    mode = switch()
    if not mode:
        return False
    try:
        person = _load_person(person_id)
        return bool(
            person is not None
            and person.id is not None
            and person.active
            and person.kind == "team"
            and _address(person)
            and (not address or _address(person) == address)
            and _covers(person, mode)
            and not _is_demo(person)
            and _erp_access_on()
            and _delegation_on(person)
        )
    except Exception as exc:
        logger.warning("meeting_brief: checking the person again failed (%s)", type(exc).__name__)
        return False


async def refresh(person_id: int) -> None:
    """The background read after ``GET /today``: check the person again,
    read their two days, check again, keep the rows, and note the day's
    offer. A check that fails either time keeps nothing. Never raises; logs
    counts and error types only."""
    try:
        person = await asyncio.to_thread(_load_person, person_id)
        if person is None or person.id is None or not person.email:
            return
        if not await asyncio.to_thread(_still_covered, person_id, _address(person)):
            forget(person_id)
            return
        now = _now()
        found = await _meetings_now(person, now)
    except CalendarUnavailable as exc:
        logger.info("meeting_brief: calendar unavailable (%s)", exc)
        _cache.pop(person_id, None)
        return
    except Exception as exc:
        logger.warning("meeting_brief: reading the meetings failed (%s)", type(exc).__name__)
        return
    rows = tuple(m for m, _ in found)
    # Turned off, or re-pointed, while the calendar was being read: keep nothing.
    if not await asyncio.to_thread(_still_covered, person_id, _address(person)):
        forget(person_id)
        logger.info("meeting_brief: checks no longer pass; nothing kept")
        return
    _cache[person_id] = (time.monotonic(), _address(person), rows)
    logger.info("meeting_brief: listed %d meeting(s)", len(rows))
    if rows:
        await asyncio.to_thread(note_offered, person, len(rows), now)


# --------------------------------------------------------------------------- #
# The day's offer
# --------------------------------------------------------------------------- #


def _db_path(db_path: Path | None) -> Path:
    if db_path is not None:
        return db_path
    from openexecutive.memory import episodic

    return Path(episodic.DB_PATH)


def _connect(db_path: Path | None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db_path(db_path)))
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {DAYS_TABLE} ("
        "person_id INTEGER PRIMARY KEY, day TEXT NOT NULL)"
    )
    return conn


def claim_day(person_id: int, day: str, *, db_path: Path | None = None) -> bool:
    """Record ``day`` as ``person_id``'s last offered day: True when it
    wasn't already (so this caller writes the day's row)."""
    conn = _connect(db_path)
    try:
        cur = conn.execute(
            f"INSERT INTO {DAYS_TABLE} (person_id, day) VALUES (?, ?) "  # noqa: S608 — constant table name
            "ON CONFLICT(person_id) DO UPDATE SET day = excluded.day WHERE day != excluded.day",
            (person_id, day),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def note_offered(person: Person, listed: int, now: datetime, *, db_path: Path | None = None) -> bool:
    """Write the day's ``meeting_brief_offered`` row once per person and
    local day: the count alone, private to them. True when written."""
    from openexecutive.audit.logger import log_event

    if person.id is None:
        return False
    try:
        day = now.astimezone(_company_tz()).date().isoformat()
        if not claim_day(person.id, day, db_path=db_path):
            return False
    except Exception as exc:
        logger.warning("meeting_brief: noting the day failed (%s)", type(exc).__name__)
        return False
    log_event(
        OFFERED_EVENT,
        f"Listed {listed} meeting(s) to prepare",
        actor="executive",
        details={"listed": int(listed)},
        private=bool(person.is_principal),
        private_to_person=None if person.is_principal else person.id,
    )
    return True


# --------------------------------------------------------------------------- #
# The page's read
# --------------------------------------------------------------------------- #


async def meeting(person: Person, ref: str, now: datetime | None = None) -> MeetingDetail | None:
    """The person's meeting with this ``ref``, read again from their
    calendar, or None when it is gone (or never was theirs). Raises
    ``CalendarUnavailable`` when the calendar can't be read."""
    if not REF_RE.fullmatch(ref or ""):
        return None
    found = await _meetings_now(person, now or _now(), limit=None)
    for row, outside in found:
        if hmac.compare_digest(row.ref, ref):
            return MeetingDetail(meeting=row, attendees=tuple(outside))
    return None


__all__ = [
    "MAX_MEETINGS",
    "NOT_CONNECTED",
    "OFFERED_EVENT",
    "REF_RE",
    "Attendee",
    "CalendarUnavailable",
    "Meeting",
    "MeetingDetail",
    "claim_day",
    "default_inside",
    "due",
    "forget",
    "home_person",
    "is_room",
    "meeting",
    "note_offered",
    "outside_attendees",
    "ref_for",
    "refresh",
    "reset",
    "rows_for",
    "select_meetings",
    "switch",
    "verified_as",
]
