"""Promises a customer made to pay, or a supplier made to deliver, each kept
to one ERPNext document and checked against it as the person who recorded it.

**What a promise is.** A customer's promise to pay is kept to one submitted
Sales Invoice; a supplier's promise to deliver to one submitted Purchase
Order. Its owner is the team member who recorded it, and it is theirs alone:
nobody else lists, checks, closes or reopens it, the principal included.
Nothing here starts a turn, sends a message or writes to ERPNext.

**Where it lives.** Two tables in the shared SQLite database beside People
(``people.store.DB_PATH``): ``erpnext_promises`` and
``erpnext_promise_proposals`` (a card's fields until the card is answered;
kept minimal until cards propose promises). Each promise keeps only its own
terms and the figure it was made against, as its owner read them; every
current figure is read live at each check.

**Recording** (``record``) reads the named document as the owner, under the
code marker ``erpnext_caller.promise_check_as``, and keeps it only when it
is submitted and its party is the one named; an invoice that isn't a return
and still owes at least the amount; an order not fully received, closed or
on hold; and a date from 30 days ago to 60 days ahead. A date already past
is checked at once from that same read. The rest of ERPNext's answer (which
can name a contact person) is dropped here and never stored or logged. At
most ``OPEN_CAP`` promises are open, and ``DAY_CAP`` recorded a day, per
owner, and one open promise per owner per document (a unique index).

**Checking** (``check``), as the owner on their own request: flagged
promises first (``flag_seq`` above ``checked_seq``), then those past their
date and not checked in ``RECHECK_AFTER``; at most ``READS_PER_CHECK``
ERPNext reads a request, and each promise at most once every
``READ_EVERY``. ``outcome_to_pay`` and ``outcome_to_deliver`` hold the rules.
Each check carries when it read, and applies in one ``BEGIN IMMEDIATE``
transaction only while the promise is still open, isn't held by its owner,
and no check that read later has applied; it sets ``checked_seq`` to the
``flag_seq`` it read when it started, so a flag raised during the read
leaves the promise flagged.

**Flags from the ERP's change notices** (``flag_notices``, the change
notices receiver's ``promises`` subscriber): a notice raises ``flag_seq``
on the promises it may have moved, by ``NOTICE_FLAGS``: those on the
document it names, or every one in its company when it names a payment,
a journal, a receipt or a credit note, none of which says which invoice
or order it settles. That is all it does: no ERPNext read, no model, no
message, no audit row of its own (the receiver's batch row counts it).
Opening the Promises page checks what is flagged first, then what is past
its date (``_candidates``); the web app's Home sends the same check when it
shows a promise past its date, and Check now checks one. Without notices, a
promise is checked on Check now and, once past its date, on a look.

**A breaker.** A check closes at most ``BREAKER_CLOSES`` promises an hour
across the install; past that it leaves them open and flagged, for a
later look, and logs it. A runaway (a bug, or a flood of documents) can't
close everyone's promises at once.

**The owner's own close holds.** A close by hand holds the promise
(``held``): no check changes it. A reopen by hand is open and held, and a
check then only adds a note. This code reopens only what it closed: a kept
promise whose payment or receipt was canceled within ``REOPEN_WITHIN``.

**Expiry and retention** (``sweep``, from the scheduler's tick): an open
promise ends ``EXPIRE_AFTER`` days after its date, as missed when its last
check found it unkept, otherwise as expired (never checked); a quote goes
``QUOTE_KEEP`` after its promise closes, a closed promise after
``CLOSED_KEEP``, and a proposal ``PROPOSAL_KEEP`` after its card closes.
``forget`` deletes an owner's promises and proposals; archiving a person
does too (``people.store._after_archive``).

**Audit.** Every row is private to the owner: ``promise_recorded``,
``promise_checked`` (state and reason code), ``promise_closed`` (state, day
and the document that moved it), ``promise_reopened`` and
``promise_forgotten`` (counts). Never a party's name, a quote or an amount.

No alert, score, credit or collections module reads promises (a test keeps
them from importing this module).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

PROMISES_TABLE = "erpnext_promises"
PROPOSALS_TABLE = "erpnext_promise_proposals"
# Record attempts per owner and day, refused or not (``ATTEMPT_CAP``). Forget
# leaves it: it is a budget, not the owner's data.
ATTEMPTS_TABLE = "erpnext_promise_attempts"
# Children first is not needed (no foreign keys); all go on every wipe list.
TABLES = (PROPOSALS_TABLE, PROMISES_TABLE, ATTEMPTS_TABLE)

GET_RECORD = "erpnext__get_record"
LIST_RECORDS = "erpnext__list_records"

INVOICE = "Sales Invoice"
ORDER = "Purchase Order"
RECEIPT = "Purchase Receipt"
DOCTYPE_FOR: dict[str, str] = {"customer": INVOICE, "supplier": ORDER}
PARTY_FIELD: dict[str, str] = {INVOICE: "customer", ORDER: "supplier"}

Maker = Literal["customer", "supplier"]
# Where the owner says a promise came from. A label for them only: nothing
# trusts it (a "card" source is whatever the request says; every term is
# checked against ERPNext as the owner whatever the source).
Source = Literal["speaker", "card", "mail"]
SOURCES = ("speaker", "card", "mail")
LIVE_STATES = ("open", "missed")
CLOSED_STATES = (
    "missed", "kept", "kept_late", "credited", "canceled", "gone", "closed_by_owner", "replaced", "expired",
)
STATES = ("open", *CLOSED_STATES)

OPEN_CAP = 25
DAY_CAP = 10
ATTEMPT_CAP = 20
QUOTE_MAX = 400
MAX_LINES = 50
PAST_DAYS = 30
AHEAD_DAYS = 60
READS_PER_CHECK = 3
READ_EVERY = timedelta(minutes=1)
RECHECK_AFTER = timedelta(hours=6)
REOPEN_WITHIN = timedelta(days=30)
BREAKER_CLOSES = 100
BREAKER_WINDOW = timedelta(hours=1)
EXPIRE_AFTER = 30
QUOTE_KEEP = timedelta(days=30)
CLOSED_KEEP = timedelta(days=365)
WAITING_PROPOSAL_KEEP = timedelta(days=30)
PROPOSAL_KEEP = timedelta(days=30)
LISTED_FOR = timedelta(days=365)
CALL_TIMEOUT_S = 30.0
# Money compared to the cent.
_CENT = 0.005
_NAME_RE = re.compile(r"[^\x00-\x1f\x7f-\x9f]{1,140}")
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


class PromiseRefused(Exception):
    """A promise that can't be recorded, checked, closed or reopened:
    ``status`` for the route, ``code`` for the audit, ``message`` in plain
    words for the person."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Switches, time and the database
# ---------------------------------------------------------------------------


def mode() -> str:
    """``ERPNEXT_PROMISES``: "off", "principal" or "all"."""
    from openexecutive.config import get_settings

    return get_settings().erpnext_promises


def grace_days() -> int:
    from openexecutive.config import get_settings

    return int(get_settings().erpnext_promise_grace_days)


def flags_on() -> bool:
    """Whether change notices flag promises: the switch is on for anyone."""
    return mode() != "off"


def covers(person: Any) -> bool:
    """Whether the switch lets ``person`` record and check promises."""
    current = mode()
    if current == "off":
        return False
    return current == "all" or getattr(person, "is_principal", False) is True


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _today() -> date:
    from openexecutive.memory.workspace_settings import get_user_timezone

    return datetime.now(get_user_timezone()).date()


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def _db_path() -> Path:
    from openexecutive.people import store as people_store

    return Path(str(people_store.DB_PATH))


_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {PROMISES_TABLE} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner INTEGER NOT NULL,
    owner_email TEXT NOT NULL DEFAULT '',
    maker TEXT NOT NULL,
    party TEXT NOT NULL,
    doctype TEXT NOT NULL,
    name TEXT NOT NULL,
    company TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT '',
    amount REAL,
    outstanding_when_made REAL,
    lines TEXT,
    by_day TEXT NOT NULL,
    made_on TEXT NOT NULL,
    source TEXT NOT NULL,
    quote TEXT,
    message_id TEXT,
    state TEXT NOT NULL DEFAULT 'open',
    reason TEXT NOT NULL DEFAULT '',
    outcome_day TEXT,
    outcome_doc TEXT,
    outcome_doc_type TEXT,
    note TEXT NOT NULL DEFAULT '',
    closed_by TEXT,
    replaced_by INTEGER,
    flag_seq INTEGER NOT NULL DEFAULT 0,
    checked_seq INTEGER NOT NULL DEFAULT 0,
    checked_at TEXT,
    read_at TEXT,
    outstanding_checked REAL,
    held INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS {PROMISES_TABLE}_one_open
    ON {PROMISES_TABLE} (owner, owner_email, doctype, name) WHERE closed_at IS NULL;
CREATE INDEX IF NOT EXISTS {PROMISES_TABLE}_owner ON {PROMISES_TABLE} (owner, closed_at);
CREATE TABLE IF NOT EXISTS {PROPOSALS_TABLE} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner INTEGER NOT NULL,
    payload TEXT NOT NULL,
    card_id INTEGER,
    state TEXT NOT NULL DEFAULT 'waiting',
    created_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS {PROPOSALS_TABLE}_owner ON {PROPOSALS_TABLE} (owner);
CREATE TABLE IF NOT EXISTS {ATTEMPTS_TABLE} (
    owner INTEGER NOT NULL,
    day TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, day)
);
"""


def initialize_db(db_path: Path | None = None) -> None:
    conn = sqlite3.connect(str(db_path or _db_path()))
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (PROMISES_TABLE,)).fetchone():
            have = {row[1] for row in conn.execute(f"PRAGMA table_info({PROMISES_TABLE})")}
            for column in ("owner_email TEXT NOT NULL DEFAULT ''", "outcome_doc_type TEXT", "outstanding_checked REAL"):
                if column.split()[0] not in have:
                    conn.execute(f"ALTER TABLE {PROMISES_TABLE} ADD COLUMN {column}")
            index = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (f"{PROMISES_TABLE}_one_open",)
            ).fetchone()
            if index is not None and "owner_email" not in str(index[0]):
                conn.execute(f"DROP INDEX {PROMISES_TABLE}_one_open")
            conn.commit()
        conn.executescript(_SCHEMA)
    finally:
        conn.close()


@contextmanager
def _conn(db_path: Path | None = None, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    path = db_path or _db_path()
    initialize_db(path)
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Line:
    item: str
    # For a promise: what was still to receive of the item when it was made.
    qty: float


@dataclass(frozen=True)
class Promise:
    id: int
    owner: int
    # The owner's People email when it was recorded: a promise shows and is
    # checked only while it is still their email.
    owner_email: str
    maker: str
    party: str
    doctype: str
    name: str
    company: str
    currency: str
    amount: float | None
    outstanding_when_made: float | None
    lines: tuple[Line, ...]
    by: str
    made_on: str
    source: str
    quote: str | None
    message_id: str | None
    state: str
    reason: str
    outcome_day: str | None
    outcome_doc: str | None
    outcome_doc_type: str | None
    note: str
    closed_by: str | None
    replaced_by: int | None
    flag_seq: int
    checked_seq: int
    checked_at: str | None
    read_at: str | None
    held: bool
    created_at: str
    closed_at: str | None
    # To pay: the invoice's outstanding as the last check read it; None
    # until one has.
    outstanding_checked: float | None = None

    @property
    def live(self) -> bool:
        return self.closed_at is None


def _lines_from(raw: Any) -> tuple[Line, ...]:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else []
    except ValueError:
        return ()
    out = []
    for entry in parsed if isinstance(parsed, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("item"), str) and isinstance(entry.get("qty"), int | float):
            out.append(Line(entry["item"], float(entry["qty"])))
    return tuple(out)


def _promise(row: sqlite3.Row) -> Promise:
    return Promise(
        id=int(row["id"]), owner=int(row["owner"]), owner_email=row["owner_email"] or "",
        maker=row["maker"], party=row["party"],
        doctype=row["doctype"], name=row["name"], company=row["company"], currency=row["currency"] or "",
        amount=row["amount"], outstanding_when_made=row["outstanding_when_made"], lines=_lines_from(row["lines"]),
        by=row["by_day"], made_on=row["made_on"], source=row["source"], quote=row["quote"],
        message_id=row["message_id"], state=row["state"], reason=row["reason"] or "",
        outcome_day=row["outcome_day"], outcome_doc=row["outcome_doc"],
        outcome_doc_type=row["outcome_doc_type"], note=row["note"] or "",
        closed_by=row["closed_by"], replaced_by=row["replaced_by"], flag_seq=int(row["flag_seq"]),
        checked_seq=int(row["checked_seq"]), checked_at=row["checked_at"], read_at=row["read_at"],
        held=bool(row["held"]), created_at=row["created_at"], closed_at=row["closed_at"],
        # A read-only reader may meet a table from before the column (Home
        # never migrates). ``in row`` would test the values, not the names.
        outstanding_checked=row["outstanding_checked"] if "outstanding_checked" in row.keys() else None,  # noqa: SIM118
    )


def email_of(person: Any) -> str:
    """``person``'s People email, lowercased; "" for none."""
    email = getattr(person, "email", None)
    return email.strip().lower() if isinstance(email, str) and "@" in email else ""


def get(promise_id: int, owner: int, email: str, db_path: Path | None = None) -> Promise | None:
    """``owner``'s promise ``promise_id`` while ``email`` (their current
    People email) is the one it was recorded under, or None (anyone else's,
    or one recorded under another email, is None)."""
    if not email:
        return None
    with _conn(db_path) as conn:
        row = conn.execute(
            f"SELECT * FROM {PROMISES_TABLE} WHERE id = ? AND owner = ? AND owner_email = ?",
            (promise_id, owner, email),
        ).fetchone()
    return _promise(row) if row is not None else None


def listed(owner: int, email: str, *, now: datetime | None = None, db_path: Path | None = None) -> list[Promise]:
    """``owner``'s own promises recorded under ``email`` (their current
    People email): every open one, and those closed in the last
    ``LISTED_FOR``. Missed first, then open by date, then closed, newest
    first. Reads OpenExecutive's own rows only, never ERPNext."""
    if not email:
        return []
    since = _iso((now or _utcnow()) - LISTED_FOR)
    with _conn(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM {PROMISES_TABLE} WHERE owner = ? AND owner_email = ?"
            " AND (closed_at IS NULL OR closed_at >= ?)",
            (owner, email, since),
        ).fetchall()
    found = [_promise(r) for r in rows]
    live = sorted((p for p in found if p.live), key=lambda p: (p.state != "missed", p.by, p.id))
    closed = sorted((p for p in found if not p.live), key=lambda p: (p.closed_at or "", p.id), reverse=True)
    return live + closed


def flag(seq: int, *, doctype: str, name: str | None = None, company: str | None = None,
         db_path: Path | None = None) -> int:
    """Raise ``flag_seq`` to ``seq`` on the open promises a change notice
    names: those on ``doctype`` ``name``, or every one on ``doctype`` in
    ``company`` (a payment or a receipt doesn't say which documents it
    settles). Also on a promise this code closed as kept in the last
    ``REOPEN_WITHIN``, so a canceled payment reopens it. A notice whose
    ``seq`` isn't larger changes nothing, so a late or replayed one does
    nothing. Never reads ERPNext. The number flagged."""
    if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0 or (name is None) == (company is None):
        return 0
    since = _iso(_utcnow() - REOPEN_WITHIN)
    where = "name = ?" if name is not None else "company = ?"
    with _conn(db_path, immediate=True) as conn:
        cursor = conn.execute(
            f"UPDATE {PROMISES_TABLE} SET flag_seq = ? WHERE doctype = ? AND {where} AND flag_seq < ?"
            " AND (closed_at IS NULL OR (closed_by = 'code' AND state IN ('kept', 'kept_late')"
            " AND closed_at >= ?))",
            (seq, doctype, name if name is not None else company, seq, since),
        )
        return cursor.rowcount


# What a change notice flags, by its DocType and event: the promises on the
# document it names ("document"), or every one in its company ("company").
# A credit note (a Sales Invoice's submit) names itself, not the invoice it
# credits; a payment or a journal doesn't say which invoices it settles; a
# receipt, or a purchase invoice that receives stock, doesn't say which
# order it fills. Each pair is one the ERP sends (the change notices'
# EVENTS_BY_DOCTYPE, a test keeps them in step).
NOTICE_FLAGS: dict[tuple[str, str], tuple[str, Literal["document", "company"]]] = {
    ("Sales Invoice", "cancel"): (INVOICE, "document"),
    ("Sales Invoice", "status"): (INVOICE, "document"),
    ("Sales Invoice", "submit"): (INVOICE, "company"),
    ("Payment Entry", "submit"): (INVOICE, "company"),
    ("Payment Entry", "cancel"): (INVOICE, "company"),
    ("Journal Entry", "submit"): (INVOICE, "company"),
    ("Journal Entry", "cancel"): (INVOICE, "company"),
    ("Purchase Order", "cancel"): (ORDER, "document"),
    ("Purchase Order", "update_after_submit"): (ORDER, "document"),
    ("Purchase Order", "status"): (ORDER, "document"),
    ("Purchase Receipt", "submit"): (ORDER, "company"),
    ("Purchase Receipt", "cancel"): (ORDER, "company"),
    ("Purchase Invoice", "submit"): (ORDER, "company"),
}


def notice_pairs() -> frozenset[tuple[str, str]]:
    """The ``(DocType, event)`` pairs the subscriber takes: none while the
    switch is off, so nothing is flagged."""
    return frozenset(NOTICE_FLAGS) if flags_on() else frozenset()


def flag_notices(notices: Sequence[Any], *, db_path: Path | None = None) -> dict[str, int]:
    """Flag the promises a batch of change notices may have moved, each at
    the largest ``seq`` that names it (``flag``). Takes only what a notice
    says (its DocType, events, name, company and ``seq``), and never reads
    ERPNext, calls a model or sends anything. Counts only."""
    targets: dict[tuple[str, str, str], int] = {}
    for notice in notices:
        for event in notice.events:
            rule = NOTICE_FLAGS.get((notice.doctype, event))
            if rule is None:
                continue
            doctype, by = rule
            key = (doctype, by, notice.name if by == "document" else notice.company)
            targets[key] = max(targets.get(key, 0), int(notice.seq))
    flagged = 0
    for (doctype, kind, value), seq in sorted(targets.items()):
        if kind == "document":
            flagged += flag(seq, doctype=doctype, name=value, db_path=db_path)
        else:
            flagged += flag(seq, doctype=doctype, company=value, db_path=db_path)
    return {"flagged": flagged}


# ---------------------------------------------------------------------------
# Read only: what GETs read
# ---------------------------------------------------------------------------


@contextmanager
def _reader(db_path: Path | None = None) -> Iterator[sqlite3.Connection | None]:
    """A read-only connection, or None when there is no promises table yet:
    what a GET reads never creates, migrates or changes anything."""
    path = db_path or _db_path()
    if not path.exists():
        yield None
        return
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        found = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (PROMISES_TABLE,)
        ).fetchone()
        yield conn if found is not None else None
    finally:
        conn.close()


def open_promises(owner: int, email: str, *, db_path: Path | None = None) -> list[Promise]:
    """``owner``'s open and missed promises recorded under ``email`` (their
    current People email), read only: the cards' promise line and the
    Record a promise offers (GET /erpnext/drafts, GET /promises/recordable).
    [] when there is no table yet."""
    if not email:
        return []
    with _reader(db_path) as conn:
        if conn is None:
            return []
        rows = conn.execute(
            f"SELECT * FROM {PROMISES_TABLE} WHERE owner = ? AND owner_email = ? AND closed_at IS NULL",
            (owner, email),
        ).fetchall()
    return [_promise(r) for r in rows]


# ---------------------------------------------------------------------------
# Home: the owner's own rows, read only
# ---------------------------------------------------------------------------

HOME_MAX = 10
HomeState = Literal["open", "due", "missed"]
_HOME_ORDER: dict[str, int] = {"missed": 0, "due": 1, "open": 2}


def _local_day(moment: str | None) -> date | None:
    from openexecutive.memory.workspace_settings import get_user_timezone

    if not moment:
        return None
    try:
        parsed = datetime.fromisoformat(moment)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(get_user_timezone()).date()


def home_state(promise: Promise, today: date, grace: int) -> HomeState | None:
    """How Home shows an open promise: ``missed`` (a check found it unkept
    past its grace); ``due`` (its date has passed and no check has read it
    since the day that could change what a check would find: the day after
    its date, or the day its grace ends once that has come); else ``open``.
    None for a closed one."""
    if not promise.live:
        return None
    if promise.state == "missed":
        return "missed"
    by = date.fromisoformat(promise.by)
    if today <= by:
        return "open"
    since = by + timedelta(days=1)
    if past_grace(promise.by, today, grace):
        since = max(since, add_working_days(by, grace))
    checked = _local_day(promise.checked_at)
    return "due" if checked is None or checked < since else "open"


@dataclass(frozen=True)
class HomeView:
    # (promise, how Home shows it), missed first, then due, then open by
    # date; at most ``HOME_MAX``.
    shown: tuple[tuple[Promise, HomeState], ...]
    # Every open, due and missed one, those beyond the shown included.
    total: int
    # The missed and due ones: they count in Needs you.
    needs_you: int


def home(owner: int, email: str, *, today: date | None = None, db_path: Path | None = None) -> HomeView:
    """``owner``'s own open promises recorded under ``email`` (their current
    People email), as Home shows them. Reads this app's own rows only, read
    only: never ERPNext, never a write."""
    empty = HomeView((), 0, 0)
    if not email:
        return empty
    day, grace = today or _today(), grace_days()
    with _reader(db_path) as conn:
        if conn is None:
            return empty
        rows = conn.execute(
            f"SELECT * FROM {PROMISES_TABLE} WHERE owner = ? AND owner_email = ? AND closed_at IS NULL",
            (owner, email),
        ).fetchall()
    found: list[tuple[Promise, HomeState]] = []
    for row in rows:
        promise = _promise(row)
        state = home_state(promise, day, grace)
        if state is not None:
            found.append((promise, state))
    found.sort(key=lambda pair: (_HOME_ORDER[pair[1]], pair[0].by, pair[0].id))
    return HomeView(
        shown=tuple(found[:HOME_MAX]),
        total=len(found),
        needs_you=sum(1 for _, state in found if state != "open"),
    )


def closed_since(owner: int, email: str, since: datetime, *, db_path: Path | None = None) -> list[Promise]:
    """``owner``'s own promises that a check or their expiry closed since
    ``since`` (never their own hand's, nor the demo reset's), newest first.
    Read only."""
    if not email:
        return []
    with _reader(db_path) as conn:
        if conn is None:
            return []
        rows = conn.execute(
            f"SELECT * FROM {PROMISES_TABLE} WHERE owner = ? AND owner_email = ? AND closed_at IS NOT NULL"
            " AND closed_at >= ? AND closed_by IN ('code', 'expiry') ORDER BY closed_at DESC, id DESC",
            (owner, email, _iso(since)),
        ).fetchall()
    return [_promise(r) for r in rows]


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def short_day(day: str | None) -> str:
    """A YYYY-MM-DD day as "Dec 4"; "" for none."""
    if not day or not _DAY_RE.fullmatch(day):
        return ""
    parsed = date.fromisoformat(day)
    return f"{_MONTHS[parsed.month - 1]} {parsed.day}"


def closed_title(promise: Promise) -> str:
    """What became of a closed promise, in this code's words and naming no
    party: "Kept: paid Dec 4", "Not kept by Dec 5"."""
    pay = promise.doctype == INVOICE
    did = "paid" if pay else "received"
    day = short_day(promise.outcome_day)
    on = f" on {day}" if day else ""
    by = short_day(promise.by)
    if promise.state == "kept":
        return f"Kept: {did} {day}".strip()
    if promise.state == "kept_late":
        return f"Kept late: {did} {day}, after {by}" if day else f"Kept late: {did} after {by}"
    if promise.state == "credited":
        return f"Credited{on}"
    if promise.state == "canceled":
        if promise.reason == "order_closed":
            return f"Order closed{on}"
        return f"{'Invoice' if pay else 'Order'} canceled{on}"
    if promise.state == "gone":
        return {
            "not_found": "No longer in the ERP",
            "no_access": "You can no longer see it in the ERP",
        }.get(promise.reason, "Changed in the ERP")
    if promise.state == "missed":
        return f"Not kept by {by}"
    if promise.state == "expired":
        return f"Ended without a check, {EXPIRE_AFTER} days after {by}"
    return "Closed"


# ---------------------------------------------------------------------------
# Reading ERPNext as the owner
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Read:
    """One ERPNext read: ``ok`` with ``data``; ``not_found`` or
    ``no_access`` when ERPNext said so; ``refused`` when the marker or the
    gateway refused it (``reason``); ``failed`` when it couldn't be asked
    or answered in a shape we know."""

    kind: Literal["ok", "not_found", "no_access", "refused", "failed"]
    data: dict[str, Any] = field(default_factory=dict)
    reason: str = ""


# What a tool error may start with before oe_connector's own words.
_ERROR_PREFIX = r"(?:Error(?: executing tool [\w-]{1,80})?: )?"


def _answer_for(doctype: str, name: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """oe_connector's not-found and permission answers for exactly this
    document (its records.get_record), the second as the gateway words it
    for the person asking (``erpnext_caller.in_askers_words``) or not."""
    doc = f"{re.escape(doctype)} '{re.escape(name)}'"
    return (
        re.compile(f"{_ERROR_PREFIX}{doc} was not found\\.?"),
        re.compile(
            f"{_ERROR_PREFIX}Permission denied: (?:this ERPNext user cannot read|"
            f"the asker's own access doesn't include) {doc}\\.?"
        ),
    )


def _classify(raw: Any, doctype: str | None = None, name: str | None = None) -> Read:
    """The read's answer. ``not_found`` and ``no_access`` only for ERPNext's
    own answer naming exactly ``doctype`` ``name``, as the whole error;
    anything else that isn't the record is ``failed`` (no change, read again
    later)."""
    text = raw if isinstance(raw, str) else ""
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        parsed = None
    if isinstance(parsed, dict) and "error" not in parsed:
        return Read("ok", parsed)
    said = (str(parsed.get("error")) if isinstance(parsed, dict) else text).strip()
    if " is not available here: " in said:
        # The gateway's own refusal (mcp_gateway._refuse_erpnext_call).
        return Read("refused", reason="gateway")
    if doctype and name:
        missing, unreadable = _answer_for(doctype, name)
        if missing.fullmatch(said):
            return Read("not_found")
        if unreadable.fullmatch(said):
            return Read("no_access")
    return Read("failed")


async def _read(person: Any, caller: Any, tool: str, arguments: dict[str, Any]) -> Read:
    """One read as ``person`` under ``promise_check_as``."""
    from openexecutive.orchestrator import erpnext_caller
    from openexecutive.orchestrator.mcp_gateway import gateway_server_names, get_active_gateway
    from openexecutive.prompts.connected_systems import ERPNEXT_SERVER

    gateway = get_active_gateway()
    if gateway is None or ERPNEXT_SERVER not in gateway_server_names(gateway):
        return Read("failed", reason="not-connected")
    try:
        with erpnext_caller.promise_check_as(arguments, person, tool=tool, caller=caller):
            raw = await asyncio.wait_for(
                gateway.call_tool({"name": tool, "arguments": arguments}), timeout=CALL_TIMEOUT_S
            )
    except erpnext_caller.PromiseReadRefused as refused:
        return Read("refused", reason=refused.reason)
    except Exception:
        logger.warning("erpnext_promises: a read couldn't be made")
        return Read("failed")
    if tool == GET_RECORD:
        return _classify(raw, str(arguments.get("doctype") or ""), str(arguments.get("name") or ""))
    return _classify(raw)


def _invoice_args(name: str) -> dict[str, Any]:
    return {"doctype": INVOICE, "name": name, "child_rows": False}


def _order_args(name: str) -> dict[str, Any]:
    return {"doctype": ORDER, "name": name, "child_rows": 200}


def _receipts_args(order: str) -> dict[str, Any]:
    return {
        "doctype": RECEIPT,
        "fields": ["name", "posting_date", "items.purchase_order", "items.item_code"],
        "filters": [["items.purchase_order", "=", order]],
        "order_by": "posting_date desc",
        "limit": 100,
    }


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if number == number and abs(number) < 1e15 else None


def _text(value: Any) -> str:
    return value if isinstance(value, str) and _NAME_RE.fullmatch(value) and value == value.strip() else ""


def _day(value: Any) -> str:
    return value[:10] if isinstance(value, str) and _DAY_RE.fullmatch(value[:10]) else ""


@dataclass(frozen=True)
class Doc:
    """What we keep of one read document: the fields the rules use, and
    nothing else of ERPNext's answer."""

    doctype: str
    name: str
    docstatus: str
    party: str
    company: str
    currency: str
    status: str
    is_return: bool = False
    outstanding: float | None = None
    per_received: float | None = None
    # (posting day, voucher type, voucher name, amount in company currency)
    settlements: tuple[tuple[str, str, str, float], ...] = ()
    settlements_read: bool = False
    company_currency: str = ""
    # item -> (ordered, received)
    items: dict[str, tuple[float, float]] = field(default_factory=dict)
    changed_on: str = ""


def _doc(doctype: str, name: str, data: dict[str, Any]) -> Doc | None:
    """The document in ``get_record``'s answer, or None for any other shape."""
    record = data.get("record")
    if not isinstance(record, dict) or data.get("doctype") != doctype or data.get("name") != name:
        return None
    docstatus = data.get("status")
    if docstatus not in ("Draft", "Submitted", "Cancelled"):
        raw = record.get("docstatus")
        docstatus = {0: "Draft", 1: "Submitted", 2: "Cancelled"}.get(raw, "") if isinstance(raw, int) else ""
    company = _text(data.get("company")) or _text(record.get("company"))
    currency = _text(data.get("document_currency")) or _text(record.get("currency"))
    party = _text(record.get(PARTY_FIELD[doctype]))
    status = _text(record.get("status"))
    changed_on = _day(record.get("modified"))
    if doctype == INVOICE:
        history = data.get("history")
        payments = history.get("payments") if isinstance(history, dict) else None
        settled = []
        for entry in payments if isinstance(payments, list) else []:
            if not isinstance(entry, dict):
                continue
            day, kind, voucher = _day(entry.get("posting_date")), _text(entry.get("voucher_type")), _text(
                entry.get("voucher_no"))
            amount = _number(entry.get("amount"))
            if day and kind and voucher and amount is not None:
                settled.append((day, kind, voucher, amount))
        settled.sort(key=lambda s: s[0])
        return Doc(
            doctype, name, docstatus, party, company, currency, status,
            is_return=bool(record.get("is_return")), outstanding=_number(record.get("outstanding_amount")),
            settlements=tuple(settled), settlements_read=isinstance(payments, list),
            company_currency=_text(data.get("company_currency")), changed_on=changed_on,
        )
    items: dict[str, tuple[float, float]] = {}
    rows = record.get("items")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        item = _text(row.get("item_code"))
        qty, received = _number(row.get("qty")), _number(row.get("received_qty")) or 0.0
        if item and qty is not None:
            ordered, got = items.get(item, (0.0, 0.0))
            items[item] = (ordered + qty, got + received)
    return Doc(
        doctype, name, docstatus, party, company, currency, status,
        per_received=_number(record.get("per_received")), items=items, changed_on=changed_on,
    )


def _receipts(data: dict[str, Any], order: str) -> list[tuple[str, str, str]]:
    """(posting day, receipt name, item) for each receipt line on ``order``."""
    rows = data.get("rows")
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        on = row.get("purchase_order", row.get("items.purchase_order"))
        item = _text(row.get("item_code", row.get("items.item_code")))
        day, receipt = _day(row.get("posting_date")), _text(row.get("name"))
        if on == order and item and day and receipt:
            out.append((day, receipt, item))
    return out


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    """What a check found: a new ``state`` (``open`` or ``missed`` leave
    the promise open), a short ``reason`` code, the ``day`` and ``doc`` that
    moved it, and a note in plain words. ``needs_receipts``: kept by its
    order's lines, and the receipts must be read for the day."""

    state: str
    reason: str
    day: str | None = None
    doc: str | None = None
    # The moving document's type: the audit names it, never its name.
    doc_type: str | None = None
    note: str = ""
    needs_receipts: bool = False
    # To pay: the invoice's outstanding as this read found it.
    outstanding: float | None = None


def add_working_days(start: date, days: int) -> date:
    """``start`` plus ``days`` working days (Monday to Friday)."""
    current = start
    left = days
    while left > 0:
        current += timedelta(days=1)
        if current.weekday() < 5:
            left -= 1
    return current


def past_grace(by: str, today: date, grace: int) -> bool:
    """Whether a promise dated ``by`` is missed on ``today`` if unkept: its
    date has passed, and ``grace`` working days after it have come."""
    due = date.fromisoformat(by)
    return today > due and today >= add_working_days(due, grace)


def _money(amount: float, currency: str) -> str:
    return f"{amount:,.2f} {currency}".strip()


def _late_by(day: str, by: str) -> int:
    return (date.fromisoformat(day) - date.fromisoformat(by)).days


def _matches(promise: Promise, doc: Doc) -> bool:
    return doc.party == promise.party and doc.company == promise.company


def _gone(read: Read) -> Outcome | None:
    if read.kind == "not_found":
        return Outcome("gone", "not_found", note="The document is no longer in the ERP.")
    if read.kind == "no_access":
        return Outcome("gone", "no_access", note="You can no longer see it in the ERP.")
    return None


def _unkept(promise: Promise, today: date, grace: int, note: str) -> Outcome:
    if past_grace(promise.by, today, grace):
        return Outcome("missed", "missed", note=note or f"Not kept by {promise.by}.")
    return Outcome("open", "not_yet", note=note)


def outcome_to_pay(promise: Promise, read: Read, today: date, grace: int) -> Outcome | None:
    """A promise to pay, against its invoice as read now; None when the read
    tells nothing (it failed). Carries the outstanding it read, when it read
    one."""
    outcome = _pay_outcome(promise, read, today, grace)
    if outcome is None or read.kind != "ok":
        return outcome
    doc = _doc(INVOICE, promise.name, read.data)
    if doc is None or doc.outstanding is None:
        return outcome
    return replace(outcome, outstanding=doc.outstanding)


def _pay_outcome(promise: Promise, read: Read, today: date, grace: int) -> Outcome | None:
    gone = _gone(read)
    if gone is not None:
        return gone
    if read.kind != "ok":
        return None
    doc = _doc(INVOICE, promise.name, read.data)
    if doc is None:
        return None
    if doc.docstatus == "Cancelled":
        return Outcome("canceled", "canceled", day=doc.changed_on or None, doc=promise.name, doc_type=INVOICE,
                       note="The invoice was canceled.")
    if doc.docstatus != "Submitted" or not _matches(promise, doc):
        return Outcome("gone", "changed", note="The invoice's customer or company no longer match the promise.")
    if doc.outstanding is None:
        return None
    made = promise.outstanding_when_made or 0.0
    target = max(made - (promise.amount or 0.0), 0.0)
    now = doc.outstanding
    came_in = made - now
    if now <= target + _CENT:
        # The entry that got it there: walk back from the latest, adding
        # each back, until the outstanding would be above the target. For an
        # invoice in another currency the ledger's amounts are in company
        # currency, so the latest settling entry is the one.
        decisive: tuple[str, str, str, float] | None = None
        foreign = bool(doc.company_currency) and doc.currency != doc.company_currency
        if doc.settlements:
            if foreign:
                decisive = doc.settlements[-1]
            else:
                level = now
                for entry in reversed(doc.settlements):
                    level += entry[3]
                    decisive = entry
                    if level > target + _CENT:
                        break
        day = decisive[0] if decisive else today.isoformat()
        voucher = decisive[2] if decisive else None
        kind = decisive[1] if decisive else None
        if decisive is not None and decisive[1] == INVOICE:
            return Outcome("credited", "credited", day=day, doc=voucher, doc_type=kind,
                           note=f"Credited on {day} ({voucher}).")
        where = f" ({voucher})" if voucher else ""
        if day <= promise.by:
            return Outcome("kept", "paid", day=day, doc=voucher, doc_type=kind, note=f"Kept: paid {day}{where}.")
        return Outcome("kept_late", "paid_late", day=day, doc=voucher, doc_type=kind,
                       note=f"Kept late: paid {day}{where}, {_late_by(day, promise.by)} days after {promise.by}.")
    note = ""
    if came_in > _CENT:
        last = doc.settlements[-1][0] if doc.settlements else today.isoformat()
        note = (f"Part paid: {_money(came_in, promise.currency)} of "
                f"{_money(promise.amount or 0.0, promise.currency)} ({last}).")
    return _unkept(promise, today, grace, note)


_RECEIVED_STATUSES = ("To Bill", "Completed")


def outcome_to_deliver(promise: Promise, read: Read, today: date, grace: int,
                       receipts: Read | None = None) -> Outcome | None:
    """A promise to deliver, against its order as read now (and, once its
    lines are in, the receipts on it); None when the read tells nothing."""
    gone = _gone(read)
    if gone is not None:
        return gone
    if read.kind != "ok":
        return None
    doc = _doc(ORDER, promise.name, read.data)
    if doc is None:
        return None
    if doc.docstatus == "Cancelled":
        return Outcome("canceled", "canceled", day=doc.changed_on or None, doc=promise.name, doc_type=ORDER,
                       note="The order was canceled.")
    if doc.docstatus != "Submitted" or not _matches(promise, doc):
        return Outcome("gone", "changed", note="The order's supplier or company no longer match the promise.")
    if doc.status == "Closed":
        return Outcome("canceled", "order_closed", day=doc.changed_on or None, doc=promise.name, doc_type=ORDER,
                       note="The order was closed.")
    remaining: dict[str, float] = {}
    for line in promise.lines:
        if line.item not in doc.items:
            return Outcome("gone", "changed", note=f"{line.item} is no longer on the order.")
        ordered, received = doc.items[line.item]
        remaining[line.item] = max(ordered - received, 0.0)
    complete = doc.status in _RECEIVED_STATUSES or all(left <= 1e-9 for left in remaining.values())
    if complete:
        if receipts is None:
            return Outcome("open", "needs_receipts", needs_receipts=True)
        if receipts.kind != "ok":
            return None
        found = [r for r in _receipts(receipts.data, promise.name) if r[2] in remaining]
        found.sort(key=lambda r: r[0])
        day, receipt = (found[-1][0], found[-1][1]) if found else (today.isoformat(), None)
        where = f" ({receipt})" if receipt else ""
        kind = RECEIPT if receipt else None
        if day <= promise.by:
            return Outcome("kept", "received", day=day, doc=receipt, doc_type=kind, note=f"Kept: received {day}{where}.")
        return Outcome("kept_late", "received_late", day=day, doc=receipt, doc_type=kind,
                       note=f"Kept late: received {day}{where}, {_late_by(day, promise.by)} days after {promise.by}.")
    promised = sum(line.qty for line in promise.lines)
    left = sum(remaining.values())
    note = ""
    if left < promised - 1e-9:
        done = sum(1 for line in promise.lines if remaining[line.item] <= 1e-9)
        note = f"Part received: {done} of {len(promise.lines)} lines in full, {left:g} still to come."
    return _unkept(promise, today, grace, note)


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


def _audit(event: str, summary: str, owner: int, details: dict[str, Any]) -> None:
    """A row private to ``owner``: codes, ids and document names only."""
    from openexecutive.audit import log_event

    try:
        log_event(event, summary, actor="executive", details=details, private=True, private_to_person=owner)
    except Exception:
        logger.warning("erpnext_promises: couldn't write the audit row")


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Terms:
    """The promise its owner wants recorded."""

    doctype: str
    name: str
    maker: str
    by: str
    source: str
    amount: float | None = None
    items: tuple[str, ...] = ()
    party: str = ""
    quote: str | None = None
    message_id: str | None = None


def _refusal_for_read(read: Read, name: str) -> PromiseRefused:
    if read.kind in ("not_found", "no_access"):
        # The same answer for both, so it never tells whether a document
        # someone can't read exists.
        return PromiseRefused(
            404, "not_found", f"{name} wasn't found in the ERP, or your access doesn't include it.")
    if read.kind == "refused":
        if read.reason == "promise-read-no-email":
            return PromiseRefused(
                409, "no_email", "Your People entry has no email, so the ERP can't tell who you are "
                "and a promise can't be checked.")
        if read.reason in ("promise-read-needs-keys", "key-malformed"):
            return PromiseRefused(
                409, "needs_keys", "Promises need per-person access to the ERP, which isn't set up here.")
        if read.reason in ("promise-read-unsigned", "promise-read-unverified"):
            return PromiseRefused(
                409, "caller_signing_required", "Promises aren't available to you on this server yet; ask whoever runs it.")
        return PromiseRefused(409, "refused", "A promise can't be checked for you here.")
    return PromiseRefused(502, "check_failed", "The ERP didn't answer. Try again in a moment.")


def _window_refusal(by: str, today: date) -> PromiseRefused | None:
    try:
        day = date.fromisoformat(by)
    except (TypeError, ValueError):
        return PromiseRefused(422, "bad_date", "The promised date isn't a date.")
    if not today - timedelta(days=PAST_DAYS) <= day <= today + timedelta(days=AHEAD_DAYS):
        return PromiseRefused(
            422, "date_window", f"The promised date has to be within the last {PAST_DAYS} days or the next "
            f"{AHEAD_DAYS}.")
    return None


def _room(conn: sqlite3.Connection, owner: int, today: date, *, adding: int = 1) -> PromiseRefused | None:
    open_now = conn.execute(
        f"SELECT COUNT(*) FROM {PROMISES_TABLE} WHERE owner = ? AND closed_at IS NULL", (owner,)
    ).fetchone()[0]
    if open_now + adding > OPEN_CAP:
        return PromiseRefused(429, "open_cap", f"You have {OPEN_CAP} open promises already. Close one first.")
    made_today = conn.execute(
        f"SELECT COUNT(*) FROM {PROMISES_TABLE} WHERE owner = ? AND made_on = ?", (owner, today.isoformat())
    ).fetchone()[0]
    if made_today + adding > DAY_CAP:
        return PromiseRefused(429, "day_cap", f"You've recorded {DAY_CAP} promises today, the most for a day.")
    return None


def _owner_of(person: Any) -> int:
    pid = getattr(person, "id", None)
    if not isinstance(pid, int) or isinstance(pid, bool):
        raise PromiseRefused(404, "not_found", "That isn't there.")
    return pid


def _check_terms(terms: Terms) -> None:
    if terms.maker not in DOCTYPE_FOR or DOCTYPE_FOR[terms.maker] != terms.doctype:
        raise PromiseRefused(
            422, "maker", "A customer's promise is kept to a Sales Invoice, a supplier's to a Purchase Order.")
    if not _text(terms.name):
        raise PromiseRefused(422, "name", "Name the document the promise is kept to.")
    if terms.source not in SOURCES:
        raise PromiseRefused(422, "source", "That isn't a source a promise can come from.")
    if terms.quote is not None and len(terms.quote) > QUOTE_MAX:
        raise PromiseRefused(422, "quote", f"A quote is at most {QUOTE_MAX} characters.")
    if terms.doctype == INVOICE:
        # No amount: everything outstanding when it is recorded.
        if (terms.amount is not None and not terms.amount > 0) or terms.items:
            raise PromiseRefused(422, "amount", "A promise to pay names an amount above zero, or none, and no lines.")
    else:
        # No items: every line still to receive when it is recorded.
        items = terms.items
        if terms.amount is not None or len(items) > MAX_LINES or len(set(items)) != len(items):
            raise PromiseRefused(
                422, "lines", f"A promise to deliver names up to {MAX_LINES} of the order's items, each once.")


def _match_refusal(terms: Terms, doc: Doc) -> PromiseRefused | None:
    name = terms.name
    if doc.docstatus != "Submitted":
        return PromiseRefused(409, "not_submitted", f"{name} isn't submitted, so a promise can't be kept to it.")
    if terms.party and doc.party != terms.party:
        return PromiseRefused(409, "party", f"{name} isn't {terms.party}'s.")
    if not doc.party or not doc.company:
        return PromiseRefused(502, "check_failed", f"The ERP didn't say whose {name} is.")
    if terms.doctype == INVOICE:
        if doc.is_return:
            return PromiseRefused(409, "return", f"{name} is a return, so nothing is owed on it.")
        if doc.outstanding is None:
            return PromiseRefused(502, "check_failed", f"The ERP didn't say what is outstanding on {name}.")
        if doc.outstanding <= _CENT:
            return PromiseRefused(409, "nothing_outstanding", f"Nothing is outstanding on {name}.")
        if (terms.amount or 0.0) > doc.outstanding + _CENT:
            return PromiseRefused(
                409, "more_than_outstanding", f"Less than that is outstanding on {name}.")
        return None
    if doc.status in _RECEIVED_STATUSES or (doc.per_received is not None and doc.per_received >= 100):
        return PromiseRefused(409, "received", f"{name} is already received in full.")
    if doc.status == "Closed":
        return PromiseRefused(409, "closed", f"{name} is closed.")
    if doc.status == "On Hold":
        return PromiseRefused(409, "on_hold", f"{name} is on hold.")
    for item in terms.items:
        ordered, received = doc.items.get(item, (0.0, 0.0))
        if item not in doc.items:
            return PromiseRefused(409, "item", f"{item} isn't on {name}.")
        if ordered - received <= 1e-9:
            return PromiseRefused(409, "item_received", f"{item} is already received in full on {name}.")
    return None


def _take_attempt(owner: int, today: date) -> int:
    """Count one record attempt for ``owner`` today and return today's
    count (past ``ATTEMPT_CAP`` is refused). In the database, so a restart or
    Forget never resets it."""
    with _conn(immediate=True) as conn:
        conn.execute(
            f"INSERT INTO {ATTEMPTS_TABLE} (owner, day, count) VALUES (?, ?, 1)"
            " ON CONFLICT (owner, day) DO UPDATE SET count = count + 1",
            (owner, today.isoformat()),
        )
        count = conn.execute(
            f"SELECT count FROM {ATTEMPTS_TABLE} WHERE owner = ? AND day = ?", (owner, today.isoformat())
        ).fetchone()[0]
        # Yesterday's and older counts are of no more use.
        conn.execute(f"DELETE FROM {ATTEMPTS_TABLE} WHERE day < ?", ((today - timedelta(days=2)).isoformat(),))
    return int(count)


async def record(person: Any, caller: Any, terms: Terms) -> Promise:
    """Record ``terms`` for ``person`` (verified as themselves by the route)
    after reading the document as them. Raises ``PromiseRefused``. Every
    attempt counts against ``ATTEMPT_CAP`` a day, refused or not, and a
    refusal leaves the owner a private audit row with its reason code."""
    owner = _owner_of(person)
    if getattr(person, "demo", False) is not False:
        raise PromiseRefused(403, "demo", "Promises can't be recorded on a demo account.")
    if not covers(person):
        raise PromiseRefused(404, "promises_off", "Promises aren't turned on here.")
    count = _take_attempt(owner, _today())
    if count > ATTEMPT_CAP:
        # One row for the first try past the cap, none after: a loop of
        # refused tries can't grow the audit log.
        if count == ATTEMPT_CAP + 1:
            _audit("promise_refused", "A promise wasn't recorded", owner, {"reason": "attempts"})
        raise PromiseRefused(429, "attempts", "That's enough tries for today. Try again tomorrow.")
    try:
        return await _record(person, owner, caller, terms)
    except PromiseRefused as refused:
        _audit("promise_refused", "A promise wasn't recorded", owner, {"reason": refused.code})
        raise


async def _record(person: Any, owner: int, caller: Any, terms: Terms) -> Promise:
    email = email_of(person)
    if not email:
        raise PromiseRefused(
            409, "no_email", "Your People entry has no email, so the ERP can't tell who you are "
            "and a promise can't be checked.")
    _check_terms(terms)
    today = _today()
    window = _window_refusal(terms.by, today)
    if window is not None:
        raise window
    with _conn() as conn:
        room = _room(conn, owner, today)
        already = conn.execute(
            f"SELECT 1 FROM {PROMISES_TABLE} WHERE owner = ? AND owner_email = ? AND doctype = ? AND name = ?"
            " AND closed_at IS NULL",
            (owner, email, terms.doctype, terms.name),
        ).fetchone()
    if room is not None:
        raise room
    if already is not None:
        raise PromiseRefused(409, "already_open", f"You already have an open promise on {terms.name}.")
    started = _iso(_utcnow())
    args = _invoice_args(terms.name) if terms.doctype == INVOICE else _order_args(terms.name)
    read = await _read(person, caller, GET_RECORD, args)
    if read.kind != "ok":
        raise _refusal_for_read(read, terms.name)
    doc = _doc(terms.doctype, terms.name, read.data)
    if doc is None:
        raise PromiseRefused(502, "check_failed", "The ERP's answer couldn't be read. Try again in a moment.")
    refused = _match_refusal(terms, doc)
    if refused is not None:
        raise refused
    lines: list[dict[str, Any]] = []
    if terms.doctype == ORDER:
        wanted = terms.items or tuple(i for i, (o, r) in doc.items.items() if o - r > 1e-9)[:MAX_LINES]
        if not wanted:
            raise PromiseRefused(409, "received", f"{terms.name} is already received in full.")
        for item in wanted:
            ordered, received = doc.items[item]
            lines.append({"item": item, "qty": round(ordered - received, 6)})
    amount = (terms.amount if terms.amount is not None else doc.outstanding) if terms.doctype == INVOICE else None
    now = _iso(_utcnow())
    with _conn(immediate=True) as conn:
        room = _room(conn, owner, today)
        if room is not None:
            raise room
        try:
            cursor = conn.execute(
                f"INSERT INTO {PROMISES_TABLE} (owner, owner_email, maker, party, doctype, name, company, currency,"
                " amount, outstanding_when_made, lines, by_day, made_on, source, quote, message_id, created_at,"
                " read_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    owner, email, terms.maker, doc.party, terms.doctype, terms.name, doc.company, doc.currency,
                    amount,
                    doc.outstanding if terms.doctype == INVOICE else None,
                    json.dumps(lines) if lines else None, terms.by, today.isoformat(), terms.source,
                    (terms.quote or None), (terms.message_id or None), now, started,
                ),
            )
        except sqlite3.IntegrityError:
            raise PromiseRefused(409, "already_open", f"You already have an open promise on {terms.name}.") from None
        new_id = int(cursor.lastrowid or 0)
    _audit("promise_recorded", f"Promise {new_id} recorded", owner, {
        "promise": new_id, "maker": terms.maker, "doctype": terms.doctype, "source": terms.source,
    })
    promise = get(new_id, owner, email)
    assert promise is not None
    if date.fromisoformat(terms.by) < today:
        # A date already past is checked at once, from the same read.
        outcome = (outcome_to_pay if terms.doctype == INVOICE else outcome_to_deliver)(
            promise, read, today, grace_days())
        if outcome is not None and not outcome.needs_receipts:
            _apply(promise.id, outcome, started, promise.flag_seq)
            promise = get(new_id, owner, email) or promise
    return promise


# ---------------------------------------------------------------------------
# Checking
# ---------------------------------------------------------------------------


def _candidates(owner: int, email: str, promise_id: int | None, now: datetime, today: date) -> list[Promise]:
    """What one check request may read, in order: flagged first (the one
    checked longest ago first, so a stream of company-wide flags still
    reaches every promise in turn), then past
    their date and not checked in ``RECHECK_AFTER``. Each read at most once
    every ``READ_EVERY``. With ``promise_id``, that one alone (open, or this
    code's own kept close within ``REOPEN_WITHIN``)."""
    reopen_since = _iso(now - REOPEN_WITHIN)
    with _conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM {PROMISES_TABLE} WHERE owner = ? AND owner_email = ? AND (closed_at IS NULL"
            " OR (closed_by = 'code' AND state IN ('kept', 'kept_late') AND closed_at >= ?))",
            (owner, email, reopen_since),
        ).fetchall()
    found = [_promise(r) for r in rows]
    recent = _iso(now - READ_EVERY)
    fresh = [p for p in found if p.read_at is None or p.read_at < recent]
    if promise_id is not None:
        return [p for p in fresh if p.id == promise_id]
    stale = _iso(now - RECHECK_AFTER)
    flagged = sorted(
        (p for p in fresh if p.flag_seq > p.checked_seq), key=lambda p: (p.checked_at or "", p.by, p.id)
    )
    due = sorted(
        (p for p in fresh if p.live and p.flag_seq <= p.checked_seq and p.by < today.isoformat()
         and (p.checked_at is None or p.checked_at < stale)),
        key=lambda p: (p.by, p.id),
    )
    return flagged + due


def _claim(promise_id: int, now: datetime) -> bool:
    """Take the promise's read for this minute, so two requests never both
    read it."""
    with _conn(immediate=True) as conn:
        cursor = conn.execute(
            f"UPDATE {PROMISES_TABLE} SET read_at = ? WHERE id = ? AND (read_at IS NULL OR read_at < ?)",
            (_iso(now), promise_id, _iso(now - READ_EVERY)),
        )
        return cursor.rowcount == 1


_REOPENED_NOTE = "{doc} was canceled, so the promise is open again."


def _breaker_open(conn: sqlite3.Connection, moment: datetime) -> bool:
    """Whether checks have closed ``BREAKER_CLOSES`` promises in the last
    ``BREAKER_WINDOW``, across the install."""
    (closed,) = conn.execute(
        f"SELECT COUNT(*) FROM {PROMISES_TABLE} WHERE closed_by = 'code' AND closed_at >= ?",
        (_iso(moment - BREAKER_WINDOW),),
    ).fetchone()
    return int(closed) >= BREAKER_CLOSES


def _apply(promise_id: int, outcome: Outcome, read_at: str, flag_seq: int) -> str:
    """Apply what a check that read at ``read_at`` found, in one write
    transaction, only while the promise still takes it. What happened:
    "stale" (a later read applied first), "skipped", "noted" (held: a note
    only), "unchanged", "closed", "missed", "reopened" or "breaker" (the
    hour's closes are used up: left as it was, still flagged)."""
    moment = _utcnow()
    now = _iso(moment)
    with _conn(immediate=True) as conn:
        row = conn.execute(f"SELECT * FROM {PROMISES_TABLE} WHERE id = ?", (promise_id,)).fetchone()
        if row is None:
            return "skipped"
        promise = _promise(row)
        if promise.checked_at is not None and promise.checked_at >= read_at:
            return "stale"
        seen = (
            "checked_seq = ?, checked_at = ?, outstanding_checked = COALESCE(?, outstanding_checked)",
            [max(flag_seq, 0), read_at, outcome.outstanding],
        )

        def update(sets: str, values: list[Any]) -> None:
            conn.execute(
                f"UPDATE {PROMISES_TABLE} SET {sets}, {seen[0]} WHERE id = ?", [*values, *seen[1], promise_id]
            )

        closed_outcome = outcome.state not in LIVE_STATES
        if promise.live and promise.held:
            update("note = ?", [f"ERP: {outcome.note}" if outcome.note else promise.note])
            result = "noted"
        elif promise.live:
            if closed_outcome and _breaker_open(conn, moment):
                logger.warning("erpnext_promises: %d closes in the last hour; leaving the rest open", BREAKER_CLOSES)
                return "breaker"
            if closed_outcome:
                update(
                    "state = ?, reason = ?, outcome_day = ?, outcome_doc = ?, outcome_doc_type = ?, note = ?,"
                    " closed_by = 'code', closed_at = ?",
                    [outcome.state, outcome.reason, outcome.day, outcome.doc, outcome.doc_type, outcome.note, now],
                )
                result = "closed"
            else:
                # A missed promise stays missed until a payment or receipt closes it.
                state = "missed" if promise.state == "missed" or outcome.state == "missed" else "open"
                update("state = ?, reason = ?, note = ?", [state, outcome.reason, outcome.note])
                result = "missed" if state == "missed" and promise.state != "missed" else "unchanged"
        elif promise.closed_by == "code" and promise.state in ("kept", "kept_late"):
            if outcome.state in ("kept", "kept_late"):
                update("note = ?", [promise.note])
                result = "unchanged"
            elif outcome.state in LIVE_STATES:
                # This code's own close, whose payment or receipt went: open again.
                note = _REOPENED_NOTE.format(doc=promise.outcome_doc or "The payment or receipt")
                try:
                    update(
                        "state = ?, reason = 'reopened', outcome_day = NULL, outcome_doc = NULL,"
                        " outcome_doc_type = NULL, note = ?, closed_by = NULL, closed_at = NULL",
                        [outcome.state, note],
                    )
                except sqlite3.IntegrityError:
                    # The owner has recorded another open promise on it since.
                    update("note = ?", [note])
                    result = "noted"
                else:
                    result = "reopened"
            else:
                update("note = ?", [promise.note])
                result = "unchanged"
        else:
            return "skipped"
    owner = promise.owner
    if result == "closed":
        _audit("promise_closed", f"Promise {promise_id} closed: {outcome.state}", owner, {
            "promise": promise_id, "state": outcome.state, "reason": outcome.reason, "day": outcome.day,
            "doc_type": outcome.doc_type, "by": "check",
        })
    elif result == "reopened":
        _audit("promise_reopened", f"Promise {promise_id} reopened", owner, {
            "promise": promise_id, "state": outcome.state, "reason": "reopened",
            "doc_type": promise.outcome_doc_type, "by": "check",
        })
    else:
        _audit("promise_checked", f"Promise {promise_id} checked", owner, {
            "promise": promise_id, "state": outcome.state, "reason": outcome.reason, "applied": result,
        })
    return result


@dataclass(frozen=True)
class CheckResult:
    reads: int
    applied: dict[int, str]


async def check(person: Any, caller: Any, *, promise_id: int | None = None) -> CheckResult:
    """Check ``person``'s own promises against ERPNext, as them, within the
    request's read budget. Raises ``PromiseRefused`` when the switch doesn't
    cover them, or for a ``promise_id`` that isn't theirs."""
    owner = _owner_of(person)
    if getattr(person, "demo", False) is not False or not covers(person):
        raise PromiseRefused(404, "promises_off", "Promises aren't turned on here.")
    email = email_of(person)
    if promise_id is not None and get(promise_id, owner, email) is None:
        raise PromiseRefused(404, "not_found", "That promise isn't there.")
    now, today, grace = _utcnow(), _today(), grace_days()
    reads = 0
    applied: dict[int, str] = {}
    for promise in _candidates(owner, email, promise_id, now, today):
        if reads >= READS_PER_CHECK:
            break
        if not _claim(promise.id, now):
            continue
        read_at = _iso(_utcnow())
        if promise.doctype == INVOICE:
            read = await _read(person, caller, GET_RECORD, _invoice_args(promise.name))
            reads += 1
            if read.kind == "refused":
                break
            outcome = outcome_to_pay(promise, read, today, grace)
        else:
            read = await _read(person, caller, GET_RECORD, _order_args(promise.name))
            reads += 1
            if read.kind == "refused":
                break
            outcome = outcome_to_deliver(promise, read, today, grace)
            if outcome is not None and outcome.needs_receipts:
                if reads >= READS_PER_CHECK:
                    continue
                receipts = await _read(person, caller, LIST_RECORDS, _receipts_args(promise.name))
                reads += 1
                if receipts.kind == "refused":
                    break
                outcome = outcome_to_deliver(promise, read, today, grace, receipts)
        if outcome is None:
            continue
        applied[promise.id] = _apply(promise.id, outcome, read_at, promise.flag_seq)
    return CheckResult(reads, applied)


# ---------------------------------------------------------------------------
# The owner's own close, reopen and forget
# ---------------------------------------------------------------------------

CloseAs = Literal["kept", "not_needed", "error", "new_date"]
_CLOSE_REASON = {"kept": "owner_kept", "not_needed": "not_needed", "error": "recorded_in_error"}


def close(person: Any, promise_id: int, how: str, *, new_by: str | None = None) -> Promise:
    """Close ``person``'s own open promise by hand; it is then held. New date
    records a replacement on the same terms and closes this one as
    replaced. Raises ``PromiseRefused``."""
    owner = _owner_of(person)
    if not covers(person):
        raise PromiseRefused(404, "promises_off", "Promises aren't turned on here.")
    if how not in (*_CLOSE_REASON, "new_date"):
        raise PromiseRefused(422, "outcome", "Close it as kept, not needed, recorded in error, or a new date.")
    today = _today()
    if how == "new_date":
        if new_by is None:
            raise PromiseRefused(422, "bad_date", "Give the new date.")
        window = _window_refusal(new_by, today)
        if window is not None:
            raise window
    now = _iso(_utcnow())
    email = email_of(person)
    new_id: int | None = None
    with _conn(immediate=True) as conn:
        row = conn.execute(
            f"SELECT * FROM {PROMISES_TABLE} WHERE id = ? AND owner = ? AND owner_email = ?",
            (promise_id, owner, email),
        ).fetchone()
        if row is None:
            raise PromiseRefused(404, "not_found", "That promise isn't there.")
        promise = _promise(row)
        if not promise.live:
            raise PromiseRefused(409, "closed", "That promise is already closed.")
        if how == "new_date":
            conn.execute(
                f"UPDATE {PROMISES_TABLE} SET state = 'replaced', reason = 'new_date', closed_by = 'owner',"
                " held = 1, closed_at = ? WHERE id = ?",
                (now, promise_id),
            )
            room = _room(conn, owner, today)
            if room is not None:
                raise room
            cursor = conn.execute(
                f"INSERT INTO {PROMISES_TABLE} (owner, owner_email, maker, party, doctype, name, company, currency,"
                " amount, outstanding_when_made, lines, by_day, made_on, source, quote, message_id, created_at)"
                " SELECT owner, owner_email, maker, party, doctype, name, company, currency, amount,"
                f" outstanding_when_made, lines, ?, ?, source, quote, message_id, ? FROM {PROMISES_TABLE} WHERE id = ?",
                (new_by, today.isoformat(), now, promise_id),
            )
            new_id = int(cursor.lastrowid or 0)
            conn.execute(f"UPDATE {PROMISES_TABLE} SET replaced_by = ? WHERE id = ?", (new_id, promise_id))
            state, reason = "replaced", "new_date"
        else:
            state, reason = "closed_by_owner", _CLOSE_REASON[how]
            conn.execute(
                f"UPDATE {PROMISES_TABLE} SET state = ?, reason = ?, closed_by = 'owner', held = 1, closed_at = ?"
                " WHERE id = ?",
                (state, reason, now, promise_id),
            )
    _audit("promise_closed", f"Promise {promise_id} closed by its owner", owner, {
        "promise": promise_id, "state": state, "reason": reason, "day": today.isoformat(), "doc_type": None,
        "by": "owner",
    })
    if new_id is not None:
        _audit("promise_recorded", f"Promise {new_id} recorded", owner, {
            "promise": new_id, "maker": promise.maker, "doctype": promise.doctype, "source": promise.source,
            "replaces": promise_id,
        })
    closed = get(promise_id, owner, email)
    assert closed is not None
    return closed


def reopen(person: Any, promise_id: int) -> Promise:
    """Reopen ``person``'s own closed promise by hand: open and held, so a
    later check only adds a note. Not one replaced by a new date. Raises
    ``PromiseRefused``."""
    owner = _owner_of(person)
    if not covers(person):
        raise PromiseRefused(404, "promises_off", "Promises aren't turned on here.")
    today = _today()
    email = email_of(person)
    with _conn(immediate=True) as conn:
        row = conn.execute(
            f"SELECT * FROM {PROMISES_TABLE} WHERE id = ? AND owner = ? AND owner_email = ?",
            (promise_id, owner, email),
        ).fetchone()
        if row is None:
            raise PromiseRefused(404, "not_found", "That promise isn't there.")
        promise = _promise(row)
        if promise.live:
            raise PromiseRefused(409, "open", "That promise is open already.")
        if promise.state == "replaced":
            raise PromiseRefused(409, "replaced", "That promise was replaced by one with a new date.")
        room = _room(conn, owner, today, adding=1)
        if room is not None and room.code == "open_cap":
            raise room
        try:
            conn.execute(
                f"UPDATE {PROMISES_TABLE} SET state = 'open', reason = 'reopened_by_owner', held = 1,"
                " closed_by = NULL, closed_at = NULL WHERE id = ?",
                (promise_id,),
            )
        except sqlite3.IntegrityError:
            raise PromiseRefused(
                409, "already_open", f"You already have an open promise on {promise.name}.") from None
    _audit("promise_reopened", f"Promise {promise_id} reopened by its owner", owner, {
        "promise": promise_id, "state": "open", "reason": "reopened_by_owner", "by": "owner",
    })
    reopened = get(promise_id, owner, email)
    assert reopened is not None
    return reopened


def forget(owner: int, db_path: Path | None = None, *, audit: bool = True) -> dict[str, int]:
    """Delete every promise of ``owner``, whatever email they were recorded
    under, and their proposals, each once its card is closed
    (``erpnext_promise_cards.drop_proposals``: a card being approved right
    now is left to finish, and its proposal swept later); the counts. The
    day's record attempts stay counted."""
    from openexecutive.integrations.erpnext_promise_cards import drop_proposals

    proposals = drop_proposals(owner, reason="forgotten", db_path=db_path)
    with _conn(db_path, immediate=True) as conn:
        promises = conn.execute(f"DELETE FROM {PROMISES_TABLE} WHERE owner = ?", (owner,)).rowcount
    counts = {"promises": promises, "proposals": proposals}
    if audit:
        _audit("promise_forgotten", "Promises forgotten", owner, counts)
    return counts


def forget_archived(person_id: int, db_path: Path | None = None) -> None:
    """Delete an archived person's promises, attempts and proposals, closing
    each proposal's card first (``people.store._after_archive``, after the
    archive's own transaction)."""
    from openexecutive.integrations.erpnext_promise_cards import drop_proposals

    drop_proposals(person_id, reason="owner_archived", db_path=db_path)
    with _conn(db_path, immediate=True) as conn:
        for table in (PROMISES_TABLE, ATTEMPTS_TABLE):
            conn.execute(f"DELETE FROM {table} WHERE owner = ?", (person_id,))


def close_for_company(company: str, db_path: Path) -> int:
    """Close (never delete) every open promise in ``company``, as gone: the
    demo reset remade its documents. The number closed."""
    wanted = company.strip()
    if not wanted or not db_path.exists():
        return 0
    with _conn(db_path, immediate=True) as conn:
        cursor = conn.execute(
            f"UPDATE {PROMISES_TABLE} SET state = 'gone', reason = 'demo_reset', closed_by = 'reset',"
            " note = 'The demo company was reset.', closed_at = ? WHERE company = ? AND closed_at IS NULL",
            (_iso(_utcnow()), wanted),
        )
        return cursor.rowcount


# ---------------------------------------------------------------------------
# Expiry and retention
# ---------------------------------------------------------------------------


def sweep(now: datetime | None = None, *, today: date | None = None, db_path: Path | None = None) -> dict[str, int]:
    """End open promises ``EXPIRE_AFTER`` days past their date (missed when
    their last check found them unkept, else expired), and drop what is
    past its keep: quotes, closed promises and closed proposals. Reads no
    ERPNext. Counts only."""
    moment = now or _utcnow()
    day = today or _today()
    cutoff = (day - timedelta(days=EXPIRE_AFTER)).isoformat()
    stamp = _iso(moment)
    counts = {"missed": 0, "expired": 0, "quotes": 0, "promises": 0, "proposals": 0, "archived": 0}
    path = db_path or _db_path()
    if not path.exists():
        return counts
    ended: list[tuple[int, int, str]] = []
    with _conn(path, immediate=True) as conn:
        rows = conn.execute(
            f"SELECT id, owner, checked_at FROM {PROMISES_TABLE} WHERE closed_at IS NULL AND by_day < ?", (cutoff,)
        ).fetchall()
        for row in rows:
            state, reason = ("missed", "expired_unkept") if row["checked_at"] else ("expired", "never_checked")
            conn.execute(
                f"UPDATE {PROMISES_TABLE} SET state = ?, reason = ?, closed_by = 'expiry', closed_at = ? WHERE id = ?",
                (state, reason, stamp, row["id"]),
            )
            counts[state] += 1
            ended.append((int(row["id"]), int(row["owner"]), state))
        counts["quotes"] = conn.execute(
            f"UPDATE {PROMISES_TABLE} SET quote = NULL WHERE quote IS NOT NULL AND closed_at IS NOT NULL"
            " AND closed_at < ?",
            (_iso(moment - QUOTE_KEEP),),
        ).rowcount
        counts["promises"] = conn.execute(
            f"DELETE FROM {PROMISES_TABLE} WHERE closed_at IS NOT NULL AND closed_at < ?",
            (_iso(moment - CLOSED_KEEP),),
        ).rowcount
        counts["proposals"] = conn.execute(
            f"DELETE FROM {PROPOSALS_TABLE} WHERE state != 'waiting' AND closed_at IS NOT NULL AND closed_at < ?",
            (_iso(moment - PROPOSAL_KEEP),),
        ).rowcount
        # A proposal nobody answered, past its keep, whatever became of its card.
        counts["proposals"] += conn.execute(
            f"DELETE FROM {PROPOSALS_TABLE} WHERE state = 'waiting' AND created_at < ?",
            (_iso(moment - WAITING_PROPOSAL_KEEP),),
        ).rowcount
        # Archived people's rows, should archiving have failed to delete them.
        archived_owners: list[int] = []
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='people'").fetchone():
            archived = "SELECT id FROM people WHERE archived = 1"
            counts["archived"] = conn.execute(
                f"DELETE FROM {PROMISES_TABLE} WHERE owner IN ({archived})"
            ).rowcount
            archived_owners = [
                int(r[0]) for r in conn.execute(
                    f"SELECT DISTINCT owner FROM {PROPOSALS_TABLE} WHERE owner IN ({archived})"
                ).fetchall()
            ]
    # Their proposals once each card is closed (never one left open).
    try:
        from openexecutive.integrations.erpnext_promise_cards import drop_proposals

        for owner_id in archived_owners:
            counts["archived"] += drop_proposals(owner_id, reason="owner_archived", db_path=path)
    except Exception:
        logger.warning("erpnext_promises: couldn't drop archived people's proposals")
    try:
        from openexecutive.integrations.erpnext_promise_cards import close_stale_cards

        counts["cards"] = close_stale_cards(moment, db_path=path)
    except Exception:
        logger.warning("erpnext_promises: couldn't close the promise cards past their time")
    for promise_id, owner, state in ended:
        _audit("promise_closed", f"Promise {promise_id} closed: {state}", owner, {
            "promise": promise_id, "state": state, "reason": "expired_unkept" if state == "missed" else "never_checked",
            "day": day.isoformat(), "doc_type": None, "by": "expiry",
        })
    return counts
