from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from openexecutive.alerts.models import (
    Alert,
    MuteTopic,
)
from openexecutive.utils.text_search import words_clause

logger = logging.getLogger(__name__)

DB_PATH = Path(os.environ.get("EPISODIC_DB_PATH", "./episodic_memory.db"))


def _resolve_db_path(db_path: Path | None) -> Path:
    """Return the caller's path or the current module-level DB_PATH.

    Dynamic resolution lets tests monkeypatch DB_PATH without being foiled
    by default-argument binding (same pattern as people/store.py).
    """
    return db_path if db_path is not None else DB_PATH


@contextmanager
def _get_conn(db_path: Path | None = None) -> Generator[sqlite3.Connection, None, None]:
    conn = sqlite3.connect(str(_resolve_db_path(db_path)))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def initialize_db(db_path: Path | None = None) -> None:
    with _get_conn(db_path) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                external_id TEXT,
                source TEXT NOT NULL,
                severity TEXT NOT NULL,
                headline TEXT NOT NULL,
                body TEXT NOT NULL,
                suggested_action TEXT DEFAULT '',
                topic_tags TEXT DEFAULT '[]',
                channels_attempted TEXT DEFAULT '[]',
                channels_delivered TEXT DEFAULT '[]',
                dedup_key TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'unread',
                created_at TEXT NOT NULL,
                UNIQUE(source, external_id)
            );
            CREATE INDEX IF NOT EXISTS idx_alerts_status_created
                ON alerts(status, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_alerts_dedup
                ON alerts(dedup_key, created_at DESC);
            -- One message a day per key and named person
            -- (AlertEvent.push_once_a_day): the alert that told them.
            CREATE TABLE IF NOT EXISTS named_message_claims (
                key TEXT NOT NULL,
                person_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                alert_id INTEGER NOT NULL,
                PRIMARY KEY (key, person_id, day)
            );
        """)
        # Additive migrations: idempotent via PRAGMA + try/except pattern.
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(alerts)")}
        for col, ddl in (
            # Phase 4: authority-gate routing column.
            ("routed_to_person_id", "INTEGER"),
            # Artifacts gallery soft-delete: NULL = active, ISO ts = archived.
            ("archived_at", "TEXT"),
            # Lifecycle (alerts/lifecycle.py, alerts/review.py). NOT NULL
            # columns carry a DEFAULT — SQLite requires it on ADD COLUMN.
            ("last_seen_at", "TEXT"),
            ("occurrence_count", "INTEGER NOT NULL DEFAULT 1"),
            ("last_reviewed_at", "TEXT"),
            ("review_verdict", "TEXT NOT NULL DEFAULT ''"),
            ("review_note", "TEXT NOT NULL DEFAULT ''"),
            ("recommended_move", "TEXT NOT NULL DEFAULT ''"),
            ("why_now", "TEXT NOT NULL DEFAULT ''"),
            ("due_at", "TEXT"),
            ("superseded_by_alert_id", "INTEGER"),
            ("snoozed_until", "TEXT"),
            ("suggested_workflow", "TEXT NOT NULL DEFAULT ''"),
            # Artifact formats (orchestrator/artifact_formats.py). Only
            # meaningful for source='artifact' rows; `body` holds the stored
            # text for the format, the link url/label live beside it, and
            # `supersedes_id` is the composite id of the version this row
            # revised ('alert:<n>' / 'run:<hex>').
            ("artifact_format", "TEXT NOT NULL DEFAULT 'markdown'"),
            ("artifact_url", "TEXT"),
            ("artifact_link_label", "TEXT"),
            ("supersedes_id", "TEXT"),
            # Whose document a drafted artifact is: the person whose
            # conversation published it (orchestrator/artifact_records.py).
            # NULL on a draft = the principal's.
            ("owner_person_id", "INTEGER"),
            # What the card needs from its reader (Alert.needs).
            ("needs", "TEXT NOT NULL DEFAULT ''"),
            ("question", "TEXT NOT NULL DEFAULT ''"),
            ("choices", "TEXT NOT NULL DEFAULT '[]'"),
        ):
            if col not in existing:
                try:
                    conn.execute(f"ALTER TABLE alerts ADD COLUMN {col} {ddl}")
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise
        _ensure_closing_time(conn, existing)
        if "owner_person_id" not in existing:
            # Drafts written before ownership went to the principal's queue:
            # whoever they were routed to keeps them.
            conn.execute(
                "UPDATE alerts SET owner_person_id = routed_to_person_id "
                "WHERE source = 'artifact' AND owner_person_id IS NULL"
            )
        conn.executescript("""

            CREATE TABLE IF NOT EXISTS mute_topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pattern TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_preferences (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                severity_threshold TEXT NOT NULL DEFAULT 'medium',
                quiet_hours_start TEXT DEFAULT '',
                quiet_hours_end TEXT DEFAULT '',
                quiet_hours_tz TEXT DEFAULT 'UTC',
                channels_enabled TEXT NOT NULL DEFAULT 'web,slack_dm,email,persisted',
                updated_at TEXT NOT NULL
            );

        """)
        # Who approved which card, and what came of it (alerts/approvals.py).
        from openexecutive.alerts.approvals import ensure_schema as ensure_approvals_schema

        ensure_approvals_schema(conn)


# Marks on ``channels_attempted`` (``alerts.dispatcher`` reads them).
# HELD_WHILE_PAUSED: raised while the Executive was paused, it would have been
# pushed and wasn't; Home's card says so (``dispatcher.held_note``).
HELD_WHILE_PAUSED = "held_while_paused"
# CAME_IN_WHILE_PAUSED: filed while the Executive was paused, pushed or not.
# Nobody is messaged about it later either, until it is raised again and
# pushed after Resume (``dispatcher.came_in_while_paused``).
CAME_IN_WHILE_PAUSED = "came_in_while_paused"
PAUSE_MARKS = (HELD_WHILE_PAUSED, CAME_IN_WHILE_PAUSED)


def _paused_now() -> bool:
    """``scheduler.pause.is_paused``: a pause that can't be read counts as one."""
    from openexecutive.scheduler.pause import is_paused

    return is_paused()


def _now() -> str:
    return datetime.now(UTC).isoformat()


# A card that was decided, dismissed, done or let lapse: a record of that
# decision, whose words go 183 days after it closed
# (audit.decision_retention). Unread and read cards, snoozed or not, are open.
CLOSED_STATUSES: tuple[str, ...] = ("ack", "dismissed", "expired", "resolved")
_CLOSED_SQL = "(" + ", ".join(f"'{s}'" for s in CLOSED_STATUSES) + ")"
# SQLite's own clock, in the audit log's format (UTC, milliseconds, "Z").
_SQL_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"


def _ensure_closing_time(conn: sqlite3.Connection, existing: set[str]) -> None:
    """``closed_at``, when a card last closed (NULL while open), kept by
    triggers on every status change wherever it is made, and
    ``text_cleared_at``, when its words were cleared. A card already closed
    when the column is added gets, if it was approved (``ack``), its
    approval's finishing time, and otherwise now: never earlier than it
    really closed (an approval that failed can leave a card open, to be
    dismissed much later), so its words are never cleared early."""
    for col in ("closed_at", "text_cleared_at"):
        if col not in existing:
            try:
                conn.execute(f"ALTER TABLE alerts ADD COLUMN {col} TEXT")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
    if "closed_at" not in existing:
        approvals = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'alert_approvals'"
        ).fetchone()
        finished = (
            "(SELECT MAX(finished_at) FROM alert_approvals a WHERE a.alert_id = alerts.id"
            " AND julianday(a.finished_at) IS NOT NULL)"
            if approvals else "NULL"
        )
        conn.execute(
            f"UPDATE alerts SET closed_at = CASE WHEN status = 'ack' THEN COALESCE({finished}, {_SQL_NOW})"  # noqa: S608
            f" ELSE {_SQL_NOW} END WHERE status IN {_CLOSED_SQL} AND closed_at IS NULL"
        )
    conn.executescript(f"""
        DROP TRIGGER IF EXISTS alerts_closed_on_update;
        CREATE TRIGGER alerts_closed_on_update AFTER UPDATE OF status ON alerts
        WHEN (NEW.status IN {_CLOSED_SQL}) != (OLD.status IN {_CLOSED_SQL})
        BEGIN
            UPDATE alerts SET closed_at = CASE WHEN NEW.status IN {_CLOSED_SQL} THEN {_SQL_NOW} END,
                text_cleared_at = CASE WHEN NEW.status IN {_CLOSED_SQL} THEN text_cleared_at END
            WHERE id = NEW.id;
        END;
        CREATE TRIGGER IF NOT EXISTS alerts_closed_on_insert AFTER INSERT ON alerts
        WHEN NEW.status IN {_CLOSED_SQL} AND NEW.closed_at IS NULL
        BEGIN
            UPDATE alerts SET closed_at = {_SQL_NOW} WHERE id = NEW.id;
        END;
    """)


def _row_to_alert(row: sqlite3.Row) -> Alert:
    d = dict(row)
    d["topic_tags"] = json.loads(d.get("topic_tags") or "[]")
    d["channels_attempted"] = json.loads(d.get("channels_attempted") or "[]")
    d["channels_delivered"] = json.loads(d.get("channels_delivered") or "[]")
    d["choices"] = json.loads(d.get("choices") or "[]")
    return Alert(**d)


def insert_alert(
    *,
    source: str,
    external_id: str,
    severity: str,
    headline: str,
    body: str,
    suggested_action: str = "",
    topic_tags: list[str] | None = None,
    dedup_key: str = "",
    routed_to_person_id: int | None = None,
    artifact_format: str = "markdown",
    artifact_url: str | None = None,
    artifact_link_label: str | None = None,
    supersedes_id: str | None = None,
    owner_person_id: int | None = None,
    needs: str = "",
    question: str = "",
    choices: list[str] | None = None,
    db_path: Path | None = None,
) -> int | None:
    """Insert a new alert. Returns alert id, or None if a duplicate was skipped.
    One filed while the Executive is paused carries ``CAME_IN_WHILE_PAUSED``."""
    tags = json.dumps(topic_tags or [])
    attempted = json.dumps([CAME_IN_WHILE_PAUSED] if _paused_now() else [])
    with _get_conn(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO alerts
                (external_id, source, severity, headline, body, suggested_action,
                 topic_tags, dedup_key, status, created_at, routed_to_person_id,
                 artifact_format, artifact_url, artifact_link_label, supersedes_id,
                 owner_person_id, needs, question, choices, channels_attempted)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unread', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                external_id,
                source,
                severity,
                headline,
                body,
                suggested_action,
                tags,
                dedup_key,
                _now(),
                routed_to_person_id,
                artifact_format,
                artifact_url,
                artifact_link_label,
                supersedes_id,
                owner_person_id,
                needs,
                question,
                json.dumps(choices or []),
                attempted,
            ),
        )
        if cursor.rowcount == 0:
            return None
        return cursor.lastrowid


def update_delivery(
    alert_id: int,
    attempted: list[str],
    delivered: list[str],
    db_path: Path | None = None,
) -> None:
    with _get_conn(db_path) as conn:
        conn.execute(
            "UPDATE alerts SET channels_attempted = ?, channels_delivered = ? WHERE id = ?",
            (json.dumps(attempted), json.dumps(delivered), alert_id),
        )


def mark_held(alert_id: int, why: str, db_path: Path | None = None) -> None:
    """Add ``why`` to the alert's attempted channels, once."""
    with _get_conn(db_path) as conn:
        row = conn.execute("SELECT channels_attempted FROM alerts WHERE id = ?", (alert_id,)).fetchone()
        if row is None:
            return
        attempted = json.loads(row["channels_attempted"] or "[]")
        if why not in attempted:
            conn.execute(
                "UPDATE alerts SET channels_attempted = ? WHERE id = ?",
                (json.dumps([*attempted, why]), alert_id),
            )


def paused_alert_ids(alert_ids: Iterable[int], db_path: Path | None = None) -> set[int]:
    """Of ``alert_ids``, those that carry a pause mark (``PAUSE_MARKS``)."""
    ids = sorted({int(i) for i in alert_ids})
    if not ids or not _resolve_db_path(db_path).exists():
        return set()
    marked: set[int] = set()
    with _get_conn(db_path) as conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            rows = conn.execute(
                f"SELECT id, channels_attempted FROM alerts WHERE id IN ({','.join('?' * len(chunk))})",  # noqa: S608 — placeholders only
                chunk,
            ).fetchall()
            for row in rows:
                try:
                    attempted = json.loads(row["channels_attempted"] or "[]")
                except (TypeError, ValueError):
                    continue
                if any(m in attempted for m in PAUSE_MARKS):
                    marked.add(int(row["id"]))
    return marked


# A named reader's own state on an alert they share with its owner (a watch
# job's notice and its reviewer, watch.cards.reviewer_notices): their dismiss
# and snooze, which change only their own copy, never the row the principal
# and the job's runner read (by design).
_READER_STATE_DDL = """
    CREATE TABLE IF NOT EXISTS alert_reader_state (
        alert_id INTEGER NOT NULL REFERENCES alerts(id) ON DELETE CASCADE,
        person_id INTEGER NOT NULL,
        dismissed_at TEXT,
        snoozed_until TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (alert_id, person_id)
    )
"""


def reader_states(person_id: int, alert_ids: Iterable[int], db_path: Path | None = None) -> dict[int, dict[str, str | None]]:
    """``person_id``'s own state on each of ``alert_ids`` that has one:
    ``{alert_id: {"dismissed_at", "snoozed_until"}}``."""
    ids = sorted({int(i) for i in alert_ids})
    if not ids or not _resolve_db_path(db_path).exists():
        return {}
    with _get_conn(db_path) as conn:
        conn.execute(_READER_STATE_DDL)
        rows = conn.execute(
            f"SELECT alert_id, dismissed_at, snoozed_until FROM alert_reader_state "  # noqa: S608
            f"WHERE person_id = ? AND alert_id IN ({','.join('?' * len(ids))})",
            (person_id, *ids),
        ).fetchall()
    return {int(r["alert_id"]): {"dismissed_at": r["dismissed_at"], "snoozed_until": r["snoozed_until"]} for r in rows}


def set_reader_state(
    alert_id: int, person_id: int, *, dismissed: bool | None = None, snoozed_until: str | None | bool = False,
    db_path: Path | None = None,
) -> None:
    """Set ``person_id``'s own dismiss (``dismissed``) and/or snooze
    (``snoozed_until``: a time, None to clear, False to leave as it is) on
    ``alert_id``. The alert's own row is not touched."""
    now = datetime.now(UTC).isoformat()
    with _get_conn(db_path) as conn:
        conn.execute(_READER_STATE_DDL)
        conn.execute(
            "INSERT INTO alert_reader_state (alert_id, person_id, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(alert_id, person_id) DO NOTHING",
            (alert_id, person_id, now),
        )
        if dismissed is not None:
            conn.execute(
                "UPDATE alert_reader_state SET dismissed_at = ?, updated_at = ? WHERE alert_id = ? AND person_id = ?",
                (now if dismissed else None, now, alert_id, person_id),
            )
        if snoozed_until is not False:
            conn.execute(
                "UPDATE alert_reader_state SET snoozed_until = ?, updated_at = ? WHERE alert_id = ? AND person_id = ?",
                (snoozed_until, now, alert_id, person_id),
            )


def clear_reader_dismissals(alert_id: int, db_path: Path | None = None) -> None:
    """Every reader's own dismiss of ``alert_id`` undone: what it says
    changed, so it is news again (a reader group's copy folded a repeat)."""
    with _get_conn(db_path) as conn:
        conn.execute(_READER_STATE_DDL)
        conn.execute(
            "UPDATE alert_reader_state SET dismissed_at = NULL, updated_at = ? WHERE alert_id = ?",
            (datetime.now(UTC).isoformat(), alert_id),
        )


def get_alert(alert_id: int, db_path: Path | None = None) -> Alert | None:
    if not _resolve_db_path(db_path).exists():
        return None
    with _get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
    return _row_to_alert(row) if row else None


def _not_a_reader_copy() -> tuple[str, str]:
    """A WHERE clause, and its parameter, that leaves out every reader
    group's copy of an ERPNext alert (``models.READERS_ONLY_TAG``): only
    ``alerts.readers`` and a read by id reach one."""
    from openexecutive.alerts.models import READERS_ONLY_TAG

    return "COALESCE(topic_tags, '[]') NOT LIKE ? ESCAPE '\\'", f'%"{_like_escape(READERS_ONLY_TAG)}"%'


def list_alerts(
    status: str | None = None,
    limit: int = 200,
    db_path: Path | None = None,
    exclude_source: str | None = None,
    *,
    exclude_reader_copies: bool = False,
) -> list[Alert]:
    """Recent alerts, newest first. `status` and `exclude_source` are optional
    SQL filters — pushing `exclude_source` into the query (rather than letting
    callers drop rows from the returned page) ensures a caller that hides a
    source isn't starved when the most-recent `limit` rows are dominated by
    that source."""
    if not _resolve_db_path(db_path).exists():
        return []
    clauses: list[str] = []
    params: list[object] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if exclude_source:
        clauses.append("source != ?")
        params.append(exclude_source)
    if exclude_reader_copies:
        clause, param = _not_a_reader_copy()
        clauses.append(clause)
        params.append(param)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    params.append(limit)
    with _get_conn(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM alerts {where}ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
    return [_row_to_alert(r) for r in rows]


def _like_escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_alerts(
    query: str,
    limit: int = 10,
    db_path: Path | None = None,
    exclude_source: str | None = None,
) -> list[Alert]:
    """Alerts of any status whose headline or body contains every word of
    ``query`` (case-insensitive, any order), newest first.

    The match runs in SQL so an old row is as findable as a new one; the
    words are LIKE-escaped, so ``%`` and ``_`` in a query match literally.
    An empty query returns nothing rather than the whole store. A reader
    group's copy is never found: it is its readers' alone.
    """
    words = query.split()
    if not words or not _resolve_db_path(db_path).exists():
        return []
    clauses: list[str] = []
    params: list[object] = []
    for word in words:
        pattern = f"%{_like_escape(word.lower())}%"
        clauses.append(
            "(LOWER(headline) LIKE ? ESCAPE '\\' OR LOWER(body) LIKE ? ESCAPE '\\')"
        )
        params.extend([pattern, pattern])
    if exclude_source:
        clauses.append("source != ?")
        params.append(exclude_source)
    clause, param = _not_a_reader_copy()
    clauses.append(clause)
    params.append(param)
    params.append(limit)
    with _get_conn(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM alerts WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
    return [_row_to_alert(r) for r in rows]


def recent_alerts(
    limit: int = 20,
    db_path: Path | None = None,
    exclude_source: str | None = None,
) -> list[Alert]:
    # Never a reader group's copy: triage and the today feed read this.
    return list_alerts(
        status=None, limit=limit, db_path=db_path, exclude_source=exclude_source,
        exclude_reader_copies=True,
    )


def list_artifact_alerts(
    limit: int = 200,
    db_path: Path | None = None,
    archived: bool = False,
    *,
    owner_person_id: int | None,
    include_unowned: bool = False,
    search: str = "",
) -> list[Alert]:
    """Alerts authored via `draft_artifact` (source='artifact'), newest first.

    Powers the Executive Artifacts section. Deliberately NOT filtered by
    status: a drafted artifact stays browsable after it's acked/dismissed
    out of the `/today` queue — surfacing it is the whole point of the
    Artifacts section (the row persists; `set_status` never deletes it).

    Only one person's drafts: those `owner_person_id` owns, plus the ones
    with no owner when `include_unowned` (the principal's, see
    `orchestrator/artifact_records.py`). No owner and no unowned is nothing.

    `archived` selects which slice to return: the default (False) lists only
    active artifacts (`archived_at IS NULL`); True lists only archived ones,
    so the gallery's Active / Archived views are clean swaps, not supersets.

    `search`, when set, keeps only those whose title, text or link name
    contains every word of it (any case, any order; `utils.text_search`).
    """
    if not _resolve_db_path(db_path).exists():
        return []
    owners: list[str] = []
    params: list[Any] = []
    if owner_person_id is not None:
        owners.append("owner_person_id = ?")
        params.append(owner_person_id)
    if include_unowned:
        owners.append("owner_person_id IS NULL")
    if not owners:
        return []
    archived_clause = (
        "AND archived_at IS NOT NULL" if archived else "AND archived_at IS NULL"
    )
    search_clause, search_params = words_clause(
        ("headline", "body", "COALESCE(artifact_link_label, '')"), search
    )
    params.extend(search_params)
    params.append(limit)
    with _get_conn(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM alerts WHERE source = 'artifact' {archived_clause} "
            f"AND ({' OR '.join(owners)}) {search_clause}"
            "ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
    return [_row_to_alert(r) for r in rows]


def set_status(alert_id: int, status: str, db_path: Path | None = None) -> bool:
    with _get_conn(db_path) as conn:
        cursor = conn.execute(
            "UPDATE alerts SET status = ? WHERE id = ?", (status, alert_id)
        )
        return cursor.rowcount > 0


def set_snoozed_until(
    alert_id: int, until: str | None, db_path: Path | None = None
) -> bool:
    """Hide an ``unread`` alert from the live queue until ``until`` (ISO), or
    clear the snooze with ``None``. Returns False when the row is missing or
    no longer ``unread`` (a closed card has nothing to snooze)."""
    with _get_conn(db_path) as conn:
        cursor = conn.execute(
            "UPDATE alerts SET snoozed_until = ? WHERE id = ? AND status = 'unread'",
            (until, alert_id),
        )
        return cursor.rowcount > 0


# --- Lifecycle helpers (alerts/lifecycle.py, alerts/review.py, routes) ---

# Cap on ids per bulk UPDATE (SQLite's default variable limit is 32,766); the
# HTTP route caps its own `alert_ids` at 500, the sweep may need more.
_BULK_MAX_IDS = 5000
# Statuses `reopen_alert` may bring back: the closes the lifecycle / review
# / dismiss paths produce. `ack` (user approved and the Executive executed)
# is not an Undo target.
_REOPENABLE_STATUSES = ("resolved", "expired", "dismissed")


_FOLLOW_UP_MAX = 4000
_THEN = "\n\nThen: "
_FOLLOW_UP_KEEP = 500


def _with_follow_up(existing: str, follow_up: str) -> str:
    """The card's text with ``follow_up`` added last. Past ``_FOLLOW_UP_MAX``
    the oldest follow-ups go first; the first ask and the newest always stay."""
    first, *later = (existing or "").split(_THEN)
    later.append(follow_up)
    while len(later) > 1 and len(first) + sum(len(_THEN) + len(t) for t in later) > _FOLLOW_UP_MAX:
        later.pop(0)
    # The newest follow-up always shows: past the cap it is cut to the room
    # left, and the first ask gives up its end only to leave it some room.
    room = _FOLLOW_UP_MAX - len(first) - len(_THEN)
    if room < _FOLLOW_UP_KEEP:
        first = first[: _FOLLOW_UP_MAX - len(_THEN) - _FOLLOW_UP_KEEP]
        room = _FOLLOW_UP_KEEP
    later[-1] = later[-1][:room]
    return "".join([first, *(_THEN + t for t in later)]).strip()


def coalesce_alert(
    *,
    source: str,
    dedup_key: str,
    severity: str,
    body: str,
    append: bool = False,
    needs: str = "",
    question: str = "",
    choices: list[str] | None = None,
    add_tags: list[str] | None = None,
    db_path: Path | None = None,
) -> tuple[int, bool] | None:
    """Fold a repeat of an open alert into the existing row.

    A repeat that says what it needs (``needs``) replaces the
    card's ask with its own, so the card asks the newest question.

    When an ``unread`` alert with the same ``(source, dedup_key)`` exists,
    bump ``occurrence_count`` and ``last_seen_at``, refresh ``body`` (the
    newest wording of the same situation), and raise ``severity`` if the
    repeat is graver — never lower it. Returns ``(alert_id, severity_raised)``
    on a hit, ``None`` when there is nothing to coalesce into (empty key, or no
    open row) so the caller inserts a fresh alert.

    Uses the ``idx_alerts_dedup`` index; the newest open match wins if a key
    was somehow reused.

    ``add_tags`` are appended to the row's topic tags when missing (a research
    run stamps the alerts it raised or raised again, ``research/carry.py``).
    """
    from openexecutive.alerts.models import SEVERITY_RANK

    if not dedup_key or not _resolve_db_path(db_path).exists():
        return None
    with _get_conn(db_path) as conn:
        # Take the write lock up front so two concurrent repeats cannot both
        # miss the row (read-then-update race) or overwrite each other's body.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, severity, body, needs, topic_tags FROM alerts "
            "WHERE source = ? AND dedup_key = ? AND status = 'unread' "
            "ORDER BY created_at DESC LIMIT 1",
            (source, dedup_key),
        ).fetchone()
        if row is None:
            return None
        current_rank = SEVERITY_RANK.get(str(row["severity"]), 0)
        new_rank = SEVERITY_RANK.get(severity, 0)
        raised = new_rank > current_rank
        effective = severity if raised else str(row["severity"])
        if append:
            # A follow-up adds to what was asked first (``AlertEvent.follow_up``),
            # newest last.
            body = _with_follow_up(str(row["body"] or ""), body)
        if add_tags:
            try:
                tags = list(json.loads(row["topic_tags"] or "[]"))
            except (TypeError, ValueError):
                tags = []
            missing = [t for t in add_tags if t not in tags]
            if missing:
                conn.execute(
                    "UPDATE alerts SET topic_tags = ? WHERE id = ?",
                    (json.dumps([*tags, *missing]), int(row["id"])),
                )
        conn.execute(
            "UPDATE alerts SET last_seen_at = ?, "
            "occurrence_count = COALESCE(occurrence_count, 1) + 1, "
            "body = ?, severity = ? WHERE id = ?",
            (_now(), body, effective, int(row["id"])),
        )
        if needs in ("answer", "choice") and str(row["needs"] or "") in ("answer", "choice"):
            # Only a card that already asks takes a newer question: a repeat
            # never turns a held action, an OK, an FYI or a plain card into
            # a question box, nor drops a question that is still open.
            conn.execute(
                "UPDATE alerts SET needs = ?, question = ?, choices = ? WHERE id = ?",
                (needs, question, json.dumps(choices or []), int(row["id"])),
            )
    return int(row["id"]), raised


def bulk_set_status(
    status: str,
    *,
    alert_ids: list[int] | None = None,
    before: str | None = None,
    category: str | None = None,
    only_status: str | None = "unread",
    exclude_sources: tuple[str, ...] = (),
    exclude_private: bool = False,
    include_reader_copies: bool = False,
    db_path: Path | None = None,
) -> list[int]:
    """Set ``status`` on many alerts at once. Returns the ids updated.

    ``exclude_private`` leaves alerts private to the principal
    (``models.PRIVATE_ALERT_TAG``) untouched — for a caller who is not them.
    A reader group's copy (``models.READERS_ONLY_TAG``) is never touched:
    each of its readers clears their own copy only. The expiry sweep alone
    passes ``include_reader_copies``, so a copy ages out like any card.

    Selects candidates by explicit ``alert_ids`` and/or ``created_at <
    before`` (ISO), restricted to ``only_status`` (default ``unread``; pass
    ``None`` for any) and excluding ``exclude_sources``. ``category``
    (``"action"`` / ``"monitoring"``) is applied in Python via
    ``briefing.ranking.categorize`` so the bulk path and ``/today`` agree on
    what counts as monitoring noise. With neither ``alert_ids`` nor ``before``
    nothing is touched (a bulk call must always carry a selector).
    """
    if alert_ids is None and before is None:
        return []
    if not _resolve_db_path(db_path).exists():
        return []
    clauses: list[str] = []
    params: list[object] = []
    if only_status:
        clauses.append("status = ?")
        params.append(only_status)
    if before is not None:
        # Same age anchor as the TTL: a situation that keeps re-firing is
        # not "old" just because its first occurrence was.
        clauses.append("COALESCE(last_seen_at, created_at) < ?")
        params.append(before)
    if alert_ids is not None:
        if not alert_ids:
            return []
        # Bound the IN list well under SQLite's variable limit.
        alert_ids = list(alert_ids)[:_BULK_MAX_IDS]
        clauses.append(f"id IN ({','.join('?' * len(alert_ids))})")
        params.extend(int(i) for i in alert_ids)
    for src in exclude_sources:
        clauses.append("source != ?")
        params.append(src)
    if not include_reader_copies:
        clause, param = _not_a_reader_copy()
        clauses.append(clause)
        params.append(param)
    where = " AND ".join(clauses)
    with _get_conn(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")  # select + update under one write lock
        rows = conn.execute(f"SELECT * FROM alerts WHERE {where}", params).fetchall()
        targets = [_row_to_alert(r) for r in rows]
        if exclude_private:
            from openexecutive.alerts.models import is_private_alert

            targets = [a for a in targets if not is_private_alert(a)]
        if category:
            from openexecutive.briefing.ranking import categorize

            targets = [
                a for a in targets
                if categorize(
                    source=a.source, severity=a.severity,
                    routed_to_person_id=a.routed_to_person_id,
                    topic_tags=a.topic_tags or [],
                ) == category
            ]
        ids = [a.id for a in targets if a.id is not None][:_BULK_MAX_IDS]
        if not ids:
            return []
        status_guard = " AND status = ?" if only_status else ""
        guard_params: list[object] = [only_status] if only_status else []
        conn.execute(
            f"UPDATE alerts SET status = ? WHERE id IN ({','.join('?' * len(ids))}){status_guard}",
            (status, *ids, *guard_params),
        )
        return ids


def update_alert_content(
    alert_id: int,
    *,
    headline: str | None = None,
    body: str | None = None,
    severity: str | None = None,
    suggested_action: str | None = None,
    db_path: Path | None = None,
) -> bool:
    """Rewrite headline / body / severity / suggested_action in place (a
    ``changed`` verdict, or a document's why once it found its use)."""
    sets: list[str] = []
    params: list[object] = []
    if headline is not None:
        sets.append("headline = ?")
        params.append(headline[:200])
    if body is not None:
        sets.append("body = ?")
        params.append(body)
    if severity is not None:
        sets.append("severity = ?")
        params.append(severity)
    if suggested_action is not None:
        sets.append("suggested_action = ?")
        params.append(suggested_action)
    if not sets or not _resolve_db_path(db_path).exists():
        return False
    params.append(alert_id)
    with _get_conn(db_path) as conn:
        cursor = conn.execute(
            f"UPDATE alerts SET {', '.join(sets)} WHERE id = ?", params
        )
        return cursor.rowcount > 0


def rewrite_open_alert(
    alert_id: int,
    *,
    headline: str,
    body: str,
    routed_to_person_id: int | None,
    db_path: Path | None = None,
) -> bool:
    """Rewrite a still-open alert's headline, body and routing and mark it
    unread, as one statement; nothing when it was dealt with since
    (dismissed, archived). True when it was rewritten."""
    if not _resolve_db_path(db_path).exists():
        return False
    with _get_conn(db_path) as conn:
        cursor = conn.execute(
            "UPDATE alerts SET headline = ?, body = ?, routed_to_person_id = ?, status = 'unread' "
            "WHERE id = ? AND status IN ('unread', 'read')",
            (headline[:200], body, routed_to_person_id, alert_id),
        )
        if cursor.rowcount > 0:
            # What it says changed, so it is news again for a reader who
            # dismissed their own copy (a watch notice's reviewer).
            conn.execute(_READER_STATE_DDL)
            conn.execute(
                "UPDATE alert_reader_state SET dismissed_at = NULL, updated_at = ? WHERE alert_id = ?",
                (datetime.now(UTC).isoformat(), alert_id),
            )
        return cursor.rowcount > 0


def set_review(
    alert_id: int,
    *,
    verdict: str,
    note: str = "",
    recommended_move: str = "",
    why_now: str = "",
    due_at: str | None = None,
    reviewed_at: str | None = None,
    suggested_workflow: str = "",
    db_path: Path | None = None,
) -> bool:
    """Stamp the Executive's latest review verdict on an alert."""
    if not _resolve_db_path(db_path).exists():
        return False
    with _get_conn(db_path) as conn:
        cursor = conn.execute(
            "UPDATE alerts SET last_reviewed_at = ?, review_verdict = ?, "
            "review_note = ?, recommended_move = ?, why_now = ?, due_at = ?, "
            "suggested_workflow = ? WHERE id = ?",
            (
                reviewed_at or _now(), verdict[:32], note[:400],
                recommended_move[:32], why_now[:160], due_at,
                suggested_workflow[:64], alert_id,
            ),
        )
        return cursor.rowcount > 0


def update_alert_routing(
    alert_id: int, person_id: int | None, db_path: Path | None = None
) -> bool:
    """Assign (or clear) the person an alert is routed to."""
    if not _resolve_db_path(db_path).exists():
        return False
    with _get_conn(db_path) as conn:
        cursor = conn.execute(
            "UPDATE alerts SET routed_to_person_id = ? WHERE id = ?",
            (person_id, alert_id),
        )
        return cursor.rowcount > 0


def mark_superseded(
    alert_id: int, by_alert_id: int, db_path: Path | None = None
) -> bool:
    """Fold ``alert_id`` into ``by_alert_id``: the merged row is dismissed and
    points at the survivor, whose ``occurrence_count`` absorbs it."""
    if alert_id == by_alert_id or not _resolve_db_path(db_path).exists():
        return False
    with _get_conn(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        survivor = conn.execute(
            "SELECT 1 FROM alerts WHERE id = ?", (by_alert_id,)
        ).fetchone()
        if survivor is None:
            return False
        merged = conn.execute(
            "SELECT occurrence_count FROM alerts WHERE id = ? AND status = 'unread'",
            (alert_id,),
        ).fetchone()
        if merged is None:
            return False
        absorbed = int(merged["occurrence_count"] or 1)
        conn.execute(
            "UPDATE alerts SET superseded_by_alert_id = ?, status = 'dismissed' "
            "WHERE id = ? AND status = 'unread'",
            (by_alert_id, alert_id),
        )
        conn.execute(
            "UPDATE alerts SET occurrence_count = COALESCE(occurrence_count, 1) + ?, "
            "last_seen_at = ? WHERE id = ?",
            (absorbed, _now(), by_alert_id),
        )
        return True


def count_superseded_by(db_path: Path | None = None) -> dict[int, int]:
    """``{survivor_id: number of rows folded into it}`` in one query."""
    if not _resolve_db_path(db_path).exists():
        return {}
    with _get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT superseded_by_alert_id AS sid, COUNT(*) AS n FROM alerts "
            "WHERE superseded_by_alert_id IS NOT NULL GROUP BY superseded_by_alert_id"
        ).fetchall()
    return {int(r["sid"]): int(r["n"]) for r in rows}


def reopen_alert(
    alert_id: int, db_path: Path | None = None, *, exclude_sources: tuple[str, ...] = ()
) -> bool:
    """Bring a ``resolved`` / ``expired`` / ``dismissed`` alert back to ``unread``.

    The Undo for every autonomous close. Clears the review stamps (verdict,
    note, move, why-now, deadline, last_reviewed_at) and any supersede link
    so the row is judged afresh on the very next pass, stamps `last_seen_at`
    = now so a row older than its TTL is live again rather than re-expired
    on the next sweep, and hands back the occurrence count a merge had
    folded into the survivor. Returns
    False when the row is missing, already ``unread``, ``ack``'d (approved
    and executed — not an Undo target), from an excluded source
    (artifacts / decision-backed alerts have their own lifecycle), or its
    words were cleared after 6 months (``audit.decision_retention``): there
    is nothing left to bring back.
    """
    if not _resolve_db_path(db_path).exists():
        return False
    clauses = [f"status IN ({','.join('?' * len(_REOPENABLE_STATUSES))})", "text_cleared_at IS NULL"]
    params: list[object] = [*_REOPENABLE_STATUSES]
    for src in exclude_sources:
        clauses.append("source != ?")
        params.append(src)
    with _get_conn(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            f"SELECT superseded_by_alert_id, occurrence_count FROM alerts "
            f"WHERE id = ? AND {' AND '.join(clauses)}",
            (alert_id, *params),
        ).fetchone()
        if row is None:
            return False
        if row["superseded_by_alert_id"] is not None:
            conn.execute(
                "UPDATE alerts SET occurrence_count = MAX(1, COALESCE(occurrence_count, 1) - ?) "
                "WHERE id = ?",
                (int(row["occurrence_count"] or 1), int(row["superseded_by_alert_id"])),
            )
        conn.execute(
            "UPDATE alerts SET status = 'unread', review_verdict = '', "
            "review_note = '', recommended_move = '', why_now = '', due_at = NULL, "
            "last_reviewed_at = NULL, superseded_by_alert_id = NULL, "
            "snoozed_until = NULL, suggested_workflow = '', last_seen_at = ? WHERE id = ?",
            (_now(), alert_id),
        )
        return True


def get_alert_by_external(
    source: str, external_id: str, db_path: Path | None = None
) -> Alert | None:
    """Look up a single alert by its (source, external_id) pair.

    Used to find the companion briefing alert for a decision_instance
    (source='decision_scheduling', external_id='decision:{id}') — e.g. to
    assert it exists in tests or to inspect it before clearing it.
    """
    if not _resolve_db_path(db_path).exists():
        return None
    with _get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM alerts WHERE source = ? AND external_id = ? LIMIT 1",
            (source, external_id),
        ).fetchone()
    return _row_to_alert(row) if row else None


def claim_named_message(key: str, person_id: int, alert_id: int, db_path: Path | None = None) -> str | None:
    """Claim today's (UTC) one message about ``key`` to ``person_id`` for
    ``alert_id``: the day claimed, or None when it was already taken. Atomic
    (the table's key), so of cards raised at once only one claims it."""
    day = datetime.now(UTC).date().isoformat()
    with _get_conn(db_path) as conn:
        claimed = conn.execute(
            "INSERT OR IGNORE INTO named_message_claims (key, person_id, day, alert_id) VALUES (?, ?, ?, ?)",
            (key, person_id, day, alert_id),
        ).rowcount
    return day if claimed else None


def release_named_message(key: str, person_id: int, day: str, db_path: Path | None = None) -> None:
    """Give back a claim whose message wasn't sent, so a later card that day
    can still tell them."""
    with _get_conn(db_path) as conn:
        conn.execute(
            "DELETE FROM named_message_claims WHERE key = ? AND person_id = ? AND day = ?", (key, person_id, day),
        )


def open_alerts_keyed(source: str, base_key: str, db_path: Path | None = None) -> list[Alert]:
    """The ``unread`` alerts whose dedup key is ``base_key`` or
    ``base_key#<n>``, oldest first: one sender's open cards, one per
    matter (``orchestrator.alert_tools._one_card_per_sender``)."""
    if not base_key or not _resolve_db_path(db_path).exists():
        return []
    with _get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM alerts WHERE source = ? AND status = 'unread' "
            "AND (dedup_key = ? OR substr(dedup_key, 1, ?) = ?) ORDER BY created_at, id",
            (source, base_key, len(base_key) + 1, base_key + "#"),
        ).fetchall()
    return [_row_to_alert(r) for r in rows]


def has_open_alert(source: str, dedup_key: str, db_path: Path | None = None) -> bool:
    """True when an ``unread`` alert with this ``(source, dedup_key)`` exists —
    the row ``coalesce_alert`` would fold a repeat into. Read-only: lets a
    caller that re-evaluates every few minutes leave an open card alone
    instead of bumping its occurrence count each pass."""
    if not dedup_key or not _resolve_db_path(db_path).exists():
        return False
    with _get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM alerts WHERE source = ? AND dedup_key = ? "
            "AND status = 'unread' LIMIT 1",
            (source, dedup_key),
        ).fetchone()
    return row is not None


def set_status_by_external(
    source: str, external_id: str, status: str, db_path: Path | None = None
) -> bool:
    """Set the status of the alert keyed by (source, external_id).

    The clean primitive for clearing a decision_instance's companion
    briefing alert when the decision is resolved, without first SELECTing.
    Returns True if a row was updated (False — a harmless no-op — when no
    companion alert exists, e.g. a decision created before the bridge).
    """
    # Don't let a cold-system clear materialize a schemaless DB file; mirror
    # the existence guard on get_alert_by_external / list_alerts.
    if not _resolve_db_path(db_path).exists():
        return False
    with _get_conn(db_path) as conn:
        cursor = conn.execute(
            "UPDATE alerts SET status = ? WHERE source = ? AND external_id = ?",
            (status, source, external_id),
        )
        return cursor.rowcount > 0


def set_alert_archived(
    alert_id: int, archived: bool, db_path: Path | None = None
) -> bool:
    """Archive (soft-hide) or restore an alert-backed artifact.

    Sets `archived_at` to the current time when archiving, or NULL when
    restoring. Returns True if a row was updated. The artifact-source guard
    lives in the API layer (the route must not become a general alert mutator).
    """
    if not _resolve_db_path(db_path).exists():
        return False
    with _get_conn(db_path) as conn:
        cursor = conn.execute(
            "UPDATE alerts SET archived_at = ? WHERE id = ?",
            (_now() if archived else None, alert_id),
        )
        return cursor.rowcount > 0


def delete_alert(alert_id: int, db_path: Path | None = None) -> bool:
    if not _resolve_db_path(db_path).exists():
        return False
    with _get_conn(db_path) as conn:
        cursor = conn.execute("DELETE FROM alerts WHERE id = ?", (alert_id,))
        return cursor.rowcount > 0


# --- Mute topics ---


def add_mute(pattern: str, db_path: Path | None = None) -> int | None:
    pattern = pattern.strip()
    if not pattern:
        raise ValueError("pattern must be non-empty")
    with _get_conn(db_path) as conn:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO mute_topics (pattern, created_at) VALUES (?, ?)",
            (pattern, _now()),
        )
        if cursor.rowcount == 0:
            existing = conn.execute(
                "SELECT id FROM mute_topics WHERE pattern = ?", (pattern,)
            ).fetchone()
            return int(existing["id"]) if existing else None
        return int(cursor.lastrowid or 0)


def list_mutes(db_path: Path | None = None) -> list[MuteTopic]:
    if not _resolve_db_path(db_path).exists():
        return []
    with _get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM mute_topics ORDER BY created_at DESC"
        ).fetchall()
    return [MuteTopic(**dict(r)) for r in rows]


def delete_mute(mute_id: int, db_path: Path | None = None) -> bool:
    if not _resolve_db_path(db_path).exists():
        return False
    with _get_conn(db_path) as conn:
        cursor = conn.execute("DELETE FROM mute_topics WHERE id = ?", (mute_id,))
        return cursor.rowcount > 0


