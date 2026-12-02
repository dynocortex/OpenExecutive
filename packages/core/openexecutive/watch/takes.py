"""Approvals a reader took on themselves (table ``watch_cover_takes``).

When a reader's "I'll take it" ToDo is made in ERPNext
(``integrations.erpnext_cover``), the approval's row (the digest of its
Workflow Action's name) is recorded here with who took it. The job's next
run tells the others who had that row "<name> took it." once
(``watch.jobs.stalled_approvals``), then marks it told; from then on ERPNext
itself names the taker as assigned, and the approval waits on them from the
ToDo's time. A record goes once told, after ``KEEP_DAYS`` either way, and
with the person when they are archived; a blank client slot starts without
the table (``clients.slots``).
"""
from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

TABLE = "watch_cover_takes"
KEEP_DAYS = 30
_ROW_RE = re.compile(r"[0-9a-f]{64}")

_DDL = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    job TEXT NOT NULL,
    row TEXT NOT NULL,
    person_id INTEGER NOT NULL,
    taken_at TEXT NOT NULL,
    told INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (job, row, person_id)
)"""


def _connect(path: Path | None) -> sqlite3.Connection:
    if path is None:
        from openexecutive.memory import episodic

        path = Path(episodic.DB_PATH)
    conn = sqlite3.connect(str(path), timeout=10, isolation_level=None)
    conn.execute(_DDL)
    return conn


def record(job_id: str, row: str, person_id: int, *, now: datetime | None = None, path: Path | None = None) -> None:
    """``person_id`` took ``row``: their ToDo for it was made."""
    if not _ROW_RE.fullmatch(row) or not isinstance(person_id, int) or isinstance(person_id, bool):
        raise ValueError("a take is a row's digest and a person")
    conn = _connect(path)
    try:
        conn.execute(
            f"INSERT OR IGNORE INTO {TABLE} (job, row, person_id, taken_at) VALUES (?, ?, ?, ?)",  # noqa: S608
            (job_id, row, person_id, (now or datetime.now(UTC)).isoformat()),
        )
    finally:
        conn.close()


def untold(job_id: str, *, now: datetime | None = None, path: Path | None = None) -> list[tuple[str, int]]:
    """The rows taken and not yet told to the others, each (row, taker),
    oldest first; records past ``KEEP_DAYS`` go first."""
    oldest = ((now or datetime.now(UTC)) - timedelta(days=KEEP_DAYS)).isoformat()
    conn = _connect(path)
    try:
        conn.execute(f"DELETE FROM {TABLE} WHERE job = ? AND taken_at < ?", (job_id, oldest))  # noqa: S608
        rows = conn.execute(
            f"SELECT row, person_id FROM {TABLE} WHERE job = ? AND told = 0 ORDER BY taken_at",  # noqa: S608
            (job_id,),
        ).fetchall()
    finally:
        conn.close()
    return [(str(r), int(p)) for r, p in rows]


def mark_told(job_id: str, taken: list[tuple[str, int]], *, path: Path | None = None) -> None:
    """These takes were told (or there was nobody to tell): they go."""
    if not taken:
        return
    conn = _connect(path)
    try:
        conn.executemany(
            f"DELETE FROM {TABLE} WHERE job = ? AND row = ? AND person_id = ?",  # noqa: S608
            [(job_id, row, person_id) for row, person_id in taken],
        )
    finally:
        conn.close()
