"""A reader's dismissals of single rows of their own watch notices
(table ``watch_row_dismissals``).

A job with readers (``WatchJob.readers``) keeps each reader's notice current:
a run rewrites it, and a rewrite clears the reader's dismissal of the whole
notice (``alerts.store.rewrite_open_alert``), so that alone can't hold. A
reader dismisses a row instead (``POST /alerts/{id}/rows/{row}/dismiss``),
and the job leaves that row out of their notice from its next run on, and no
notice at all once none is left. Reopen removes the mark.

A row is one waiting approval: the mark is keyed by the reader's People id
and a sha256 digest of ERPNext's Workflow Action name (``row_digest``), never
the name itself or a document's. A new action (the next level, or the
document sent back) is a new row. A mark goes when its action no longer
waits (``prune``, from a run whose read wasn't cut short) or after
``KEEP_DAYS``, and with the person when they are archived
(``people.store.archive_person``). The table is per company, so a blank
client slot starts without it (``clients.slots``).
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

TABLE = "watch_row_dismissals"
# A mark is forgotten after this many days, whatever its action does.
KEEP_DAYS = 30
ROW_RE = re.compile(r"[0-9a-f]{64}")

_DDL = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    person_id INTEGER NOT NULL,
    row TEXT NOT NULL,
    job TEXT NOT NULL,
    dismissed_at TEXT NOT NULL,
    PRIMARY KEY (person_id, row)
)"""


def row_digest(action: str) -> str:
    """A row's id: the sha256 of its Workflow Action's name, in hex."""
    return hashlib.sha256(action.encode("utf-8")).hexdigest()


def _path(path: Path | None) -> Path:
    if path is not None:
        return path
    from openexecutive.memory import episodic

    return Path(episodic.DB_PATH)


def _connect(path: Path | None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(_path(path)), timeout=10, isolation_level=None)
    conn.execute(_DDL)
    return conn


def _valid(person_id: object, row: object) -> bool:
    return (
        isinstance(person_id, int) and not isinstance(person_id, bool) and person_id > 0
        and isinstance(row, str) and ROW_RE.fullmatch(row) is not None
    )


def dismiss(person_id: int, job_id: str, row: str, *, now: datetime | None = None, path: Path | None = None) -> bool:
    """Mark ``row`` dismissed for ``person_id``; True when it wasn't before."""
    if not _valid(person_id, row):
        raise ValueError("a row is a person and a 64-character digest")
    when = (now or datetime.now(UTC)).isoformat()
    conn = _connect(path)
    try:
        cursor = conn.execute(
            f"INSERT OR IGNORE INTO {TABLE} (person_id, row, job, dismissed_at) VALUES (?, ?, ?, ?)",  # noqa: S608
            (person_id, row, job_id, when),
        )
        return cursor.rowcount > 0
    finally:
        conn.close()


def reopen(person_id: int, job_id: str, row: str, *, path: Path | None = None) -> bool:
    """Remove ``person_id``'s mark on ``row``; True when there was one."""
    if not _valid(person_id, row):
        raise ValueError("a row is a person and a 64-character digest")
    conn = _connect(path)
    try:
        cursor = conn.execute(
            f"DELETE FROM {TABLE} WHERE person_id = ? AND row = ? AND job = ?", (person_id, row, job_id),  # noqa: S608
        )
        return cursor.rowcount > 0
    finally:
        conn.close()


def dismissed(job_id: str, *, path: Path | None = None) -> dict[int, frozenset[str]]:
    """Each person's dismissed rows of ``job_id``'s notices. Raises when they
    can't be read: a run then leaves no reader a notice rather than bring a
    dismissed row back."""
    conn = _connect(path)
    try:
        rows = conn.execute(f"SELECT person_id, row FROM {TABLE} WHERE job = ?", (job_id,)).fetchall()  # noqa: S608
    finally:
        conn.close()
    out: dict[int, set[str]] = {}
    for person_id, row in rows:
        out.setdefault(int(person_id), set()).add(str(row))
    return {k: frozenset(v) for k, v in out.items()}


def dismissed_by(person_id: int, job_id: str, *, path: Path | None = None) -> frozenset[str]:
    """The rows of ``job_id``'s notices ``person_id`` dismissed."""
    conn = _connect(path)
    try:
        rows = conn.execute(
            f"SELECT row FROM {TABLE} WHERE person_id = ? AND job = ?", (person_id, job_id),  # noqa: S608
        ).fetchall()
    finally:
        conn.close()
    return frozenset(str(r[0]) for r in rows)


def prune(
    job_id: str, waiting: Iterable[str] | None, *, now: datetime | None = None, path: Path | None = None,
) -> int:
    """Forget ``job_id``'s marks older than ``KEEP_DAYS``, and, when
    ``waiting`` (the rows still waiting, from a read that wasn't cut short)
    is given, those on any other row. Returns how many went."""
    oldest = ((now or datetime.now(UTC)) - timedelta(days=KEEP_DAYS)).isoformat()
    conn = _connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        gone = conn.execute(
            f"DELETE FROM {TABLE} WHERE job = ? AND dismissed_at < ?", (job_id, oldest),  # noqa: S608
        ).rowcount
        if waiting is not None:
            keep = set(waiting)
            stale = [
                (pid, row) for pid, row in conn.execute(
                    f"SELECT person_id, row FROM {TABLE} WHERE job = ?", (job_id,),  # noqa: S608
                ).fetchall()
                if row not in keep
            ]
            conn.executemany(f"DELETE FROM {TABLE} WHERE person_id = ? AND row = ?", stale)  # noqa: S608
            gone += len(stale)
        conn.execute("COMMIT")
        return gone
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


# The watch tables keyed by a reader too (watch.settings' NOTICE_RUNS_TABLE
# and READER_PUSHES_TABLE), named here so archiving needn't load the jobs.
READER_TABLES = (TABLE, "watch_notice_runs", "watch_reader_pushes", "watch_cover_takes")


def forget_person(conn: sqlite3.Connection, person_id: int) -> None:
    """Drop ``person_id``'s marks, their notices' rows and run stamps and
    their chat-line counts, on the caller's connection (archiving)."""
    for table in READER_TABLES:
        # A table, or a column, not made yet on this database: nothing of theirs there.
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if "person_id" in columns:
            conn.execute(f"DELETE FROM {table} WHERE person_id = ?", (person_id,))  # noqa: S608

