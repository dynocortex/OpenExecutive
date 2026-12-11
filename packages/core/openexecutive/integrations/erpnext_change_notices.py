"""``POST /webhook/erpnext/changes``: ERPNext saying a document changed.

oe_connector writes a row in its own outbox (OE Change Notice) in the same
transaction as a listed document's change, and its sender posts them here,
merged per document, within a minute. A notice says only *that* a document
changed: its DocType, name and company, which events happened, a status
from a fixed list, when, and the outbox row's sequence number. Never a
party, an amount, text or a person.

**Notify, then read.** A notice is never data to act on. Its subscribers
(``SUBSCRIBERS``), each run apart so one that fails never stops another:

- ``watch_jobs`` wakes a watch job early: the job then runs its own listed
  reads as on its slot, under its own caps
  (``watch.runner.start_on_notice``), so a notice can't choose a read, a
  document, an argument or an action.
- ``promises`` flags the open promises a notice may have moved
  (``erpnext_promises.flag_notices``), with no read, model or message; the
  owner's next check (opening the Promises page, or Home showing a promise
  past its date) reads the document again as them.

A handler reads the document again, so an old or reordered notice does no
harm.

**Who is speaking.** The site itself, with the panel's key
(``ERPNEXT_PANEL_PUBLIC_KEYS``), as for alerts, but for ``AUDIENCE``: an
alert's assertion is no good here and a notice's is no good there.

**Off by default.** ``ERPNEXT_CHANGE_NOTICES`` unset, the route answers 503
with a ``Retry-After`` and the site keeps its rows; every job keeps its
schedule.

**Repeats** are dropped by ``(doctype, name, modified, event)`` in SQLite
(``TABLE``, kept ``KEEP_DAYS``), so a restart, or a replay inside the
``jti`` store's per-process window, wakes nothing twice. Each row keeps its
``seq`` (strictly increasing per site, never reused; gaps are normal), read
by document with ``last_seq``. The 200 is sent only once the batch is
recorded, so a notice is never marked sent on oe_connector and then lost
here. A malformed notice is dropped (logged by its DocType only) and the
batch still answered 200, so one bad row never holds up the outbox behind
it; only a malformed envelope gets a 400.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from openexecutive.api.caller import CallerKeysError, JtiLedger
from openexecutive.integrations import erpnext_panel
from openexecutive.integrations.erpnext_panel import (
    PanelRefused,
    panel_keys,
    verify_panel_assertion,
)

logger = logging.getLogger(__name__)

router = APIRouter()

PATH = "/webhook/erpnext/changes"
ASSERTION_HEADER = erpnext_panel.ASSERTION_HEADER
# Kept in step with oe_connector's change notices sender.
AUDIENCE = "openexecutive-erpnext-changes"

MAX_NOTICES = 50
MAX_BODY_BYTES = 128 * 1024
# For the site (one site signs for this install; a key rotation's two keys
# share the room): its own room, apart from the alerts'.
#
# Both this room (``_room``) and the jti ledger (``_ledger``) are per
# process, as the alerts route's are: with more than one worker
# (``--workers`` > 1) each has its own, so the limits multiply and a replay
# could reach a second worker (the repeats table still drops it). More
# than one worker needs a shared store for both first; the API runs one
# (docs/deployment.md, "Single instance only").
POSTS_PER_MINUTE = 60
POSTS_PER_HOUR = 2000
RETRY_AFTER_OFF_S = 900
RETRY_AFTER_STORE_S = 60
KEEP_DAYS = 7
# At most this many rows kept (each a document's event): far above a site's
# real week, it bounds what a holder of the site key, or a sender that
# varies ``modified``, can write into the shared database. Full, a batch is
# refused with a 503 (the site keeps its rows and sends them later) until
# old rows age out.
MAX_ROWS = 100_000

# ``workflow``: the document's workflow state moved on a save; it names no
# state.
EVENTS = frozenset({"insert", "submit", "cancel", "update_after_submit", "status", "workflow"})
# Kept in step with oe_connector's CHANGE_DOCTYPES by the shared vector
# (tests/fixtures/erpnext/change_notices_vector.json, a byte copy of
# oe_connector's). A party DocType is never one.
#
# The statuses a DocType's ``status`` event may name (ERPNext's own list for
# it), for each DocType that sends one. Bank Transaction isn't in the vector
# yet, and keeps its entry for the bank-line job.
STATUSES: Mapping[str, frozenset[str]] = {
    "Purchase Invoice": frozenset({
        "Draft", "Return", "Debit Note Issued", "Submitted", "Paid", "Partly Paid", "Unpaid", "Overdue",
        "Cancelled", "Internal Transfer",
    }),
    "Bank Transaction": frozenset({"Pending", "Settled", "Unreconciled", "Reconciled", "Cancelled"}),
    "Purchase Order": frozenset({
        "Draft", "On Hold", "To Pay", "To Receive and Bill", "To Bill", "To Receive", "Completed", "Cancelled", "Closed",
        "Delivered",
    }),
    "Sales Invoice": frozenset({
        "Draft", "Return", "Credit Note Issued", "Submitted", "Paid", "Partly Paid", "Unpaid", "Unpaid and Discounted",
        "Partly Paid and Discounted", "Overdue and Discounted", "Overdue", "Cancelled", "Internal Transfer",
    }),
    "Material Request": frozenset({
        "Draft", "Submitted", "Stopped", "Cancelled", "Pending", "Partially Ordered", "Partially Received", "Ordered",
        "Issued", "Transferred", "Received",
    }),
}
WORKFLOW_ACTION = "Workflow Action"
# What each DocType the site sends may carry, as the shared vector's
# ``events_by_doctype`` lists it. A DocType listed here sends no other event;
# one not listed (a DocType we take before the site sends it) keeps the plain
# rule, any of EVENTS. A Workflow Action sends only its insert, for an action
# on one of the workflow DocTypes; its name is the action's.
EVENTS_BY_DOCTYPE: Mapping[str, frozenset[str]] = {
    "Purchase Invoice": frozenset({"insert", "submit", "cancel", "status", "workflow"}),
    "Purchase Order": frozenset({"submit", "cancel", "update_after_submit", "status", "workflow"}),
    "Sales Invoice": frozenset({"submit", "cancel", "status", "workflow"}),
    "Material Request": frozenset({"submit", "cancel", "status", "workflow"}),
    **{d: frozenset({"submit", "cancel", "workflow"}) for d in ("Purchase Receipt", "Sales Order", "Delivery Note")},
    **{d: frozenset({"cancel", "workflow"}) for d in ("Quotation", "Dunning")},
    **{d: frozenset({"submit", "cancel"}) for d in (
        "Payment Entry", "Journal Entry", "Stock Entry", "Stock Reconciliation",
    )},
    WORKFLOW_ACTION: frozenset({"insert"}),
}
DOCTYPES = frozenset(STATUSES) | frozenset(EVENTS_BY_DOCTYPE)
# The DocTypes whose approvals wait in ERPNext's workflows (the
# stalled-approvals job's, as its contract lists them): each one whose
# workflow state moving is sent.
APPROVAL_DOCTYPES = frozenset(d for d, events in EVENTS_BY_DOCTYPE.items() if "workflow" in events)

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._/-]{0,139}")
_MAX_COMPANY = 140
# Frappe's datetime with six fraction digits, as the sender formats it; a
# whole second without them is taken too, and kept with them.
_MODIFIED_RE = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:\.(\d{6}))?")
_KEYS = frozenset({"doctype", "name", "company", "events", "status", "modified", "seq"})
_MAX_SEQ = 2**63 - 1

TABLE = "erpnext_change_notices"
_DDL = (
    f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        doctype TEXT NOT NULL,
        name TEXT NOT NULL,
        modified TEXT NOT NULL,
        event TEXT NOT NULL,
        company TEXT NOT NULL,
        status TEXT,
        seq INTEGER NOT NULL,
        received_at TEXT NOT NULL,
        PRIMARY KEY (doctype, name, modified, event)
    )""",
    f"CREATE INDEX IF NOT EXISTS {TABLE}_received ON {TABLE} (received_at)",
    f"CREATE INDEX IF NOT EXISTS {TABLE}_ref ON {TABLE} (doctype, name, seq)",
)


@dataclass(frozen=True)
class Notice:
    # ``company`` and ``name`` are ERPNext's text, held to their patterns
    # only: a subscriber treats them as untrusted, never as a read's
    # argument or a model's input.
    doctype: str
    name: str
    company: str
    events: tuple[str, ...]
    status: str | None
    modified: str
    seq: int


@dataclass(frozen=True)
class Subscriber:
    """Code that takes notices: the ``(DocType, event)`` pairs it takes, and
    its handler, given each batch's new events only (repeats left out),
    which answers with counts by outcome code. Defined here, in code only:
    nothing a person or a model writes adds one."""

    name: str
    takes: Callable[[], frozenset[tuple[str, str]]]
    handle: Callable[[Sequence[Notice], datetime], Awaitable[Mapping[str, int]]]


def switch_on() -> bool:
    """``ERPNEXT_CHANGE_NOTICES``: the operator's switch; off by default."""
    from openexecutive.config import get_settings

    return bool(get_settings().erpnext_change_notices)


# --------------------------------------------------------------------------- #
# What a notice is
# --------------------------------------------------------------------------- #


def parse_envelope(raw: Any) -> list[Any]:
    """The notices of a well-formed ``{"notices": [...]}``, at most
    ``MAX_NOTICES``; raises ValueError otherwise (the route's 400)."""
    if not isinstance(raw, dict) or set(raw) != {"notices"} or not isinstance(raw["notices"], list):
        raise ValueError('The body is {"notices": [...]}.')
    if len(raw["notices"]) > MAX_NOTICES:
        raise ValueError(f"At most {MAX_NOTICES} notices a request.")
    return list(raw["notices"])


def parse_notice(raw: Any) -> Notice | None:
    """One notice in its exact shape, or None (dropped)."""
    if not isinstance(raw, dict) or set(raw) != _KEYS:
        return None
    doctype, name, company = raw["doctype"], raw["name"], raw["company"]
    events, status, modified, seq = raw["events"], raw["status"], raw["modified"], raw["seq"]
    if not isinstance(doctype, str) or doctype not in DOCTYPES:
        return None
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        return None
    if (
        not isinstance(company, str)
        or not company.strip()
        or len(company) > _MAX_COMPANY
        or not company.isprintable()
    ):
        return None
    if (
        not isinstance(events, list)
        or not events
        or not all(isinstance(e, str) and e in EVENTS for e in events)
        or len(set(events)) != len(events)
        or not set(events) <= EVENTS_BY_DOCTYPE.get(doctype, EVENTS)
    ):
        return None
    if ("status" in events) != (status is not None):
        return None
    if status is not None and (not isinstance(status, str) or status not in STATUSES.get(doctype, frozenset())):
        return None
    when = _MODIFIED_RE.fullmatch(modified) if isinstance(modified, str) else None
    if when is None:
        return None
    try:
        datetime.strptime(when.group(1), "%Y-%m-%d %H:%M:%S")  # noqa: DTZ007 - a site-local stamp, compared only as text
    except ValueError:
        return None
    if isinstance(seq, bool) or not isinstance(seq, int) or not 0 < seq <= _MAX_SEQ:
        return None
    return Notice(
        # In one order whatever the sender's, so a batch reads the same.
        doctype=doctype, name=name, company=company, events=tuple(sorted(events)), status=status,
        modified=f"{when.group(1)}.{when.group(2) or '000000'}", seq=seq,
    )


def _doctype_of(raw: Any) -> str:
    """A dropped notice's DocType for its log line when it is one we know,
    else "other": never the notice's own text."""
    value = raw.get("doctype") if isinstance(raw, dict) else None
    return value if isinstance(value, str) and value in DOCTYPES else "other"


# --------------------------------------------------------------------------- #
# Repeats
# --------------------------------------------------------------------------- #


def _db_path(path: Path | None) -> Path:
    if path is not None:
        return path
    from openexecutive.memory import episodic

    return Path(episodic.DB_PATH)


def connect(path: Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db_path(path)), timeout=10, isolation_level=None)
    for statement in _DDL:
        conn.execute(statement)
    return conn


def record(notices: Sequence[Notice], now: datetime, *, path: Path | None = None) -> tuple[list[Notice], int]:
    """Record each notice's events in one transaction, dropping rows older
    than ``KEEP_DAYS``: the notices with an event not seen before (only
    those events kept on each), and how many events were repeats. Raises
    ``TableFull`` when the batch would take the table past ``MAX_ROWS``, or
    the store's error, having recorded nothing."""
    stamp = now.astimezone(UTC).isoformat()
    fresh: list[Notice] = []
    repeats = 0
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            f"DELETE FROM {TABLE} WHERE received_at < ?",  # noqa: S608
            ((now - timedelta(days=KEEP_DAYS)).astimezone(UTC).isoformat(),),
        )
        for notice in notices:
            new: list[str] = []
            for event in notice.events:
                cursor = conn.execute(
                    f"INSERT OR IGNORE INTO {TABLE} "  # noqa: S608
                    "(doctype, name, modified, event, company, status, seq, received_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        notice.doctype, notice.name, notice.modified, event, notice.company,
                        notice.status if event == "status" else None, notice.seq, stamp,
                    ),
                )
                if cursor.rowcount == 1:
                    new.append(event)
                else:
                    repeats += 1
            if new:
                fresh.append(replace(notice, events=tuple(new), status=notice.status if "status" in new else None))
        # Counted once the batch's new rows are in, so a resent batch (all
        # repeats) is never refused for the room it doesn't take.
        (kept,) = conn.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()  # noqa: S608
        if int(kept) > MAX_ROWS:
            raise TableFull
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return fresh, repeats


class TableFull(Exception):
    """The repeats table is at ``MAX_ROWS``."""


def last_seq(doctype: str, name: str, *, path: Path | None = None) -> int | None:
    """The highest ``seq`` received for one document in the last
    ``KEEP_DAYS``, or None: for a subscriber that keeps the last update it
    applied per document and drops older ones."""
    conn = connect(path)
    try:
        row = conn.execute(
            f"SELECT MAX(seq) FROM {TABLE} WHERE doctype = ? AND name = ?",  # noqa: S608
            (doctype, name),
        ).fetchone()
    finally:
        conn.close()
    return int(row[0]) if row and row[0] is not None else None


# --------------------------------------------------------------------------- #
# Subscribers
# --------------------------------------------------------------------------- #


def _job_wakes() -> frozenset[tuple[str, str]]:
    from openexecutive.watch import registry

    return frozenset(pair for job in registry.JOBS.values() for pair in job.wakes)


async def _wake_jobs(notices: Sequence[Notice], now: datetime) -> Mapping[str, int]:
    """Each job declaring one of the batch's ``(DocType, event)`` pairs
    (``WatchJob.wakes``) woken once for the batch, whichever documents it
    names: the job runs its own listed reads. Counts by outcome code."""
    from openexecutive.watch import registry, runner

    outcomes: Counter[str] = Counter()
    pairs = {(n.doctype, e) for n in notices for e in n.events}
    for job in list(registry.JOBS.values()):
        if pairs & job.wakes:
            outcomes[await runner.start_on_notice(job, now)] += 1
    return outcomes


def _promise_pairs() -> frozenset[tuple[str, str]]:
    from openexecutive.integrations import erpnext_promises

    return erpnext_promises.notice_pairs()


async def _flag_promises(notices: Sequence[Notice], _now: datetime) -> Mapping[str, int]:
    """Raise ``flag_seq`` on the open promises the batch names (by document,
    or by company for a payment, journal, receipt or credit note), off the
    event loop. Flags only: no ERPNext read, model call or message. Answers
    how many notices it took, never how many promises it flagged: the
    batch's audit row is the principal's to read, and a count of promises
    on one invoice would tell them a teammate holds one."""
    from openexecutive.integrations import erpnext_promises

    await asyncio.to_thread(erpnext_promises.flag_notices, notices)
    return {"taken": len(notices)}


SUBSCRIBERS: tuple[Subscriber, ...] = (
    Subscriber("watch_jobs", _job_wakes, _wake_jobs),
    Subscriber("promises", _promise_pairs, _flag_promises),
)


async def dispatch(notices: Sequence[Notice], now: datetime) -> dict[str, dict[str, int]]:
    """Hand each subscriber the notices it takes, with only those events.
    One that raises is logged by name and counted ``failed``; the batch
    stands, since every job's slot still catches up."""
    done: dict[str, dict[str, int]] = {}
    for subscriber in SUBSCRIBERS:
        try:
            takes = subscriber.takes()
            mine = []
            for notice in notices:
                events = tuple(e for e in notice.events if (notice.doctype, e) in takes)
                if events:
                    mine.append(replace(notice, events=events))
            if mine:
                done[subscriber.name] = dict(await subscriber.handle(mine, now))
        except Exception:
            logger.exception("erpnext change notices: subscriber %s failed", subscriber.name)
            done[subscriber.name] = {"failed": 1}
    return done


# --------------------------------------------------------------------------- #
# The route
# --------------------------------------------------------------------------- #


_ledger = JtiLedger()
_recent: deque[float] = deque()


def _room(now: float) -> int:
    """0 when one more POST fits this minute and this hour (it is counted),
    else the seconds until one does (the 429's ``Retry-After``)."""
    while _recent and now - _recent[0] >= 3600:
        _recent.popleft()
    minute = [t for t in _recent if now - t < 60]
    if len(minute) >= POSTS_PER_MINUTE:
        return max(1, int(minute[0] + 60 - now) + 1)
    if len(_recent) >= POSTS_PER_HOUR:
        return max(1, int(_recent[0] + 3600 - now) + 1)
    _recent.append(now)
    return 0


def _error(status: int, code: str, message: str, *, retry_after: int | None = None) -> JSONResponse:
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
    return JSONResponse({"error": code, "message": message}, status_code=status, headers=headers)


async def _read_capped(request: Request) -> bytes | None:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            return None
    return bytes(body)


@router.post(PATH)
async def erpnext_change_notices(request: Request) -> JSONResponse:
    off = "Change notices are off on OpenExecutive."
    if not switch_on():
        return _error(503, "not_enabled", off, retry_after=RETRY_AFTER_OFF_S)
    try:
        keys = panel_keys()
    except CallerKeysError:
        logger.error("ERPNEXT_PANEL_PUBLIC_KEYS is malformed; refusing ERPNext change notices")
        keys = {}
    if not keys:
        # The same code as switched off: an unsigned caller learns nothing
        # of how this install is set up.
        return _error(503, "not_enabled", off, retry_after=RETRY_AFTER_OFF_S)
    body = await _read_capped(request)
    if body is None:
        return _error(413, "too_large", "The request is over 128 KiB.")
    tokens = request.headers.getlist(ASSERTION_HEADER)
    try:
        if len(tokens) != 1:
            raise PanelRefused("missing" if not tokens else "duplicate_header")
        verify_panel_assertion(
            tokens[0].strip(), keys=keys, body=body, now=int(time.time()), ledger=_ledger, audience=AUDIENCE
        )
    except PanelRefused as refused:
        logger.warning("erpnext change notices refused reason=%s", refused.reason)
        return _error(401, "unauthorized", "This request was not signed by the ERPNext site.")
    wait = _room(time.monotonic())
    if wait:
        return _error(
            429, "rate_limited",
            f"At most {POSTS_PER_MINUTE} requests a minute and {POSTS_PER_HOUR} an hour; send the rest later.",
            retry_after=wait,
        )
    try:
        raw = parse_envelope(json.loads(body))
    except (ValueError, RecursionError) as bad:
        return _error(400, "bad_request", str(bad)[:200])
    notices: list[Notice] = []
    dropped: Counter[str] = Counter()
    for item in raw:
        notice = parse_notice(item)
        if notice is None:
            dropped[_doctype_of(item)] += 1
        else:
            notices.append(notice)
    if dropped:
        logger.warning("erpnext change notices: dropped malformed notices %s", dict(sorted(dropped.items())))
    now = datetime.now(UTC)
    try:
        # Off the event loop: a busy database never stalls other requests.
        fresh, repeats = await asyncio.to_thread(record, notices, now)
    except TableFull:
        logger.error("erpnext change notices: the repeats table is full; refusing batches until rows age out")
        return _error(503, "unavailable", "Couldn't record the notices; send them again.", retry_after=RETRY_AFTER_OFF_S)
    except Exception:
        logger.error("erpnext change notices: couldn't record a batch; the site sends it again")
        return _error(503, "unavailable", "Couldn't record the notices; send them again.", retry_after=RETRY_AFTER_STORE_S)
    # The clock again after the store's wait: quiet hours and the day are
    # judged on the time the jobs are woken.
    subscribers = await dispatch(fresh, datetime.now(UTC)) if fresh else {}
    from openexecutive.audit import log_event as audit_log

    audit_log(
        "integration_inbound",
        f"Inbound erpnext change notices: {len(fresh)} new, {repeats} repeat event(s), "
        f"{sum(dropped.values())} dropped",
        actor="erpnext_change_notices",
        details={
            "channel": "erpnext",
            "kind": "erpnext_changes",
            "by_doctype": dict(sorted(Counter(n.doctype for n in fresh).items())),
            "repeats": repeats,
            "dropped": dict(sorted(dropped.items())),
            "subscribers": subscribers,
        },
        private=True,
    )
    return JSONResponse({"accepted": len(notices), "repeats": repeats, "dropped": sum(dropped.values())})
