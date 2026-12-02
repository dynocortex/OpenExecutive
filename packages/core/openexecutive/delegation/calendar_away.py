"""Act as me: "Tell approvers when my calendar says I'm out".

A person who has Read my calendar on may also let the stalled-approvals watch
job count them as away when their own calendar says they are out
(``watch.jobs.stalled_approvals``): then the others who may act on an
approval waiting on them are told, and nobody is told why.

**The switch.** One row per person in ``delegation_calendar_away``; absent,
unreadable or off all mean off. Only they turn it on (``PUT
/delegation/calendar-away``), only while Act as me and Read my calendar are
on, and only on an install that offers it (``ERPNEXT_APPROVALS_CALENDAR``).
Turning Read my calendar or Act as me off turns it off too, and it counts
as on only while all of those still hold (``on``): off is off at the next
run.

**What it reads** (``read_away``): their own calendar, through the client
for their own mailbox (Gmail or Outlook), as invite cards read it with
nobody watching. Only an event the provider itself marks out-of-office
(Google's ``eventType`` ``outOfOffice``, Outlook's ``showAs`` ``oof``)
counts, and only one that covers now and runs at least to the end of today's
working hours; a day of meetings never counts. An event's title, place and
people are never looked at. Only the yes or no is kept (``cached``), for an
hour; nothing reaches a model, a notice or a log but the error's type when
a read fails, which counts as not away.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time as _clock
from collections.abc import Iterable
from datetime import UTC, date, datetime, time, tzinfo
from pathlib import Path
from typing import Any

from openexecutive.delegation.schema import CALENDAR_AWAY_TABLE, ensure_schema

logger = logging.getLogger(__name__)

# The most calendars one run reads, how long each read may take, and how
# long its answer is kept.
READS_PER_RUN = 20
READ_TIMEOUT_S = 10.0
KEEP_S = 3600.0

# email -> (when it was read, monotonic; the company's day it was read for; away)
_ANSWERS: dict[str, tuple[float, str, bool]] = {}


def _db(db_path: Path | None) -> Path:
    if db_path is not None:
        return db_path
    from openexecutive.memory import episodic

    return Path(episodic.DB_PATH)


def _connect(db_path: Path | None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db(db_path)))
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    return conn


def offered() -> bool:
    """Whether this install offers the switch (``ERPNEXT_APPROVALS_CALENDAR``)."""
    from openexecutive.config import get_settings

    try:
        return bool(get_settings().erpnext_approvals_calendar)
    except Exception:
        return False


def stored(person_id: int | None, *, db_path: Path | None = None) -> bool:
    """Whether ``person_id`` turned the switch on, as stored. Never raises."""
    if person_id is None:
        return False
    try:
        conn = _connect(db_path)
        try:
            row = conn.execute(
                f"SELECT enabled FROM {CALENDAR_AWAY_TABLE} WHERE person_id = ?",  # noqa: S608 — constant table name
                (person_id,),
            ).fetchone()
        finally:
            conn.close()
    except Exception:
        logger.warning("delegation.calendar_away: couldn't read the switch — treating it as off")
        return False
    return bool(row is not None and row["enabled"])


def on(person_id: int | None) -> bool:
    """Whether the job may read ``person_id``'s calendar for this now: their
    switch, Read my calendar and Act as me all on, on an install that offers
    it. Never raises."""
    from openexecutive.delegation import calendar
    from openexecutive.delegation.settings import is_enabled

    try:
        return (
            offered() and person_id is not None and stored(person_id)
            and calendar.enabled(person_id) and is_enabled(person_id)
        )
    except Exception:
        return False


def set_enabled(person_id: int, enabled: bool, *, updated_by: str, db_path: Path | None = None) -> None:
    """Turn it on or off (callers authorize first)."""
    conn = _connect(db_path)
    try:
        conn.execute(
            f"INSERT INTO {CALENDAR_AWAY_TABLE} (person_id, enabled, updated_at, updated_by) "  # noqa: S608
            "VALUES (?, ?, ?, ?) ON CONFLICT(person_id) DO UPDATE SET enabled = excluded.enabled, "
            "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
            (person_id, int(enabled), datetime.now(UTC).isoformat(), updated_by),
        )
        conn.commit()
    finally:
        conn.close()


def _moment(value: str, zone: tzinfo) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=zone)


def covers(event: Any, *, now: datetime, day_end: datetime, today: date, zone: tzinfo) -> bool:
    """Whether ``event`` is an out-of-office that covers ``now`` and runs at
    least to ``day_end`` (today's working hours' end). Only the provider's
    out-of-office mark, start, end and all-day flag are read: never a title."""
    if getattr(event, "out_of_office", False) is not True:
        return False
    start, end = str(getattr(event, "start", "") or ""), str(getattr(event, "end", "") or "")
    if getattr(event, "all_day", False):
        from openexecutive.delegation.calendar import last_day

        try:
            first = date.fromisoformat(start[:10])
            through = date.fromisoformat(last_day(start, end))
        except ValueError:
            return False
        return first <= today <= through
    begins, ends = _moment(start, zone), _moment(end, zone)
    return begins is not None and ends is not None and begins <= now and ends >= day_end


def cached(email: str, today: date) -> bool | None:
    """The kept answer for ``email`` today, or None when there is none (or
    it is older than an hour)."""
    found = _ANSWERS.get(email.strip().lower())
    if found is None:
        return None
    read_at, day, away = found
    if day != today.isoformat() or _clock.monotonic() - read_at > KEEP_S:
        return None
    return away


async def read_away(
    person: Any, *, now: datetime, zone: tzinfo, hours: tuple[time, time],
) -> bool:
    """Whether ``person``'s own calendar says they are out for the rest of
    today's working hours (``covers``). A read that fails, or takes longer
    than ``READ_TIMEOUT_S``, is not away; only its error's type is logged."""
    from openexecutive.delegation.gmail import gmail_for

    local = now.astimezone(zone)
    today = local.date()
    day_end = datetime.combine(today, hours[1], tzinfo=zone)
    if local >= day_end:
        return False
    try:
        events = await asyncio.wait_for(
            gmail_for(str(person.email or "")).list_events(local, day_end, max_results=50),
            timeout=READ_TIMEOUT_S,
        )
    except Exception as exc:
        logger.info("delegation.calendar_away: couldn't read a calendar (%s); not counted as away", type(exc).__name__)
        return False
    return any(covers(e, now=local, day_end=day_end, today=today, zone=zone) for e in events)


async def refresh(
    people: Iterable[Any], *, now: datetime, zone: tzinfo, hours: tuple[time, time], limit: int = READS_PER_RUN,
) -> int:
    """Read the calendars of ``people`` (those with the switch on, ``on``)
    whose answer isn't kept, at most ``limit``, and keep each answer for an
    hour. How many were read. A failed read keeps nothing."""
    today = now.astimezone(zone).date()
    read = 0
    for person in people:
        email = str(getattr(person, "email", "") or "").strip().lower()
        if read >= limit:
            break
        if "@" not in email or not on(getattr(person, "id", None)) or cached(email, today) is not None:
            continue
        read += 1
        started = _clock.monotonic()
        away = await read_away(person, now=now, zone=zone, hours=hours)
        _ANSWERS[email] = (started, today.isoformat(), away)
    return read


def away_now(people: Iterable[Any], today: date) -> set[int]:
    """The People ids among ``people`` whose kept answer today says away and
    whose switch is still on. Never raises."""
    out: set[int] = set()
    for person in people:
        email = str(getattr(person, "email", "") or "").strip().lower()
        person_id = getattr(person, "id", None)
        try:
            if isinstance(person_id, int) and cached(email, today) is True and on(person_id):
                out.add(person_id)
        except Exception:
            continue
    return out


def forget() -> None:
    """Drop every kept answer (tests, and a switch turned off)."""
    _ANSWERS.clear()


__all__ = [
    "KEEP_S", "READS_PER_RUN", "READ_TIMEOUT_S", "away_now", "cached", "covers", "forget", "offered", "on",
    "read_away", "refresh", "set_enabled", "stored",
]
