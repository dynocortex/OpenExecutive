"""Erase a former teammate's chats and notes, on the client's written request.

An operator command (``openexecutive erase-former-teammate``), never a button
in the app: what it deletes can't be brought back. It works on an archived
person only, and in two steps. ``plan`` lists what would go, by id, date and
count only, never a title or a note's words, and gives a code made from that
list. ``erase`` deletes only when given the code of the list as it stands
now, so nothing goes that the operator didn't see listed. Two audit rows name
the client's request reference: one with the planned counts before anything
is deleted, one when it is all done. Never the content.

What goes:

- every conversation the person had (``session_store.delete_session``, with
  what is kept with it and its words in the audit log, unless a legal hold is
  set). A chat they shared goes for everyone it was shared with;
- what peer memory (Honcho) holds of them and of those conversations
  (``honcho_client.forget_people``), first, so a failure there stops the
  erase before anything here is deleted;
- their chat topics, every note kept of what happened to them
  (``memory.history``), pinned ones included, their "How I write" profile
  with its history (``delegation.voice``), the lessons drawn from their chats
  with the words they quote (``memory.lessons``) and the figures worked out
  in them (``memory.worked_out``).

What stays: their messages in chats other people own, and company facts
recorded from their words (``facts.source_quote``), which are the company's.
The approval cards they were the approver of stay too, with their text, and
so do the account owner's Home notices about their leaving, which name them,
the workflows that passed to the account owner, the workflow runs they
started, with their output, and the documents they uploaded. The dry run and
the erase count those (``Plan.stays``), for the answer to the client.
Archiving already cleared their words from the audit log.

Deleted rows leave their bytes in the file's free pages and its write-ahead
log until they are reused, so the erase then rewrites the file (VACUUM) and
empties the log: the words are not readable in the database afterwards.
Backups taken before still hold them until they age out.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openexecutive.delegation.schema import VOICE_HISTORY_TABLE, VOICE_TABLE
from openexecutive.memory.history_schema import NOTES_TABLE

# Their own rows, besides their chats and notes: (table, person column, what
# the dry run calls them).
OWN_ROWS: tuple[tuple[str, str, str], ...] = (
    ("chat_topics", "owner_person_id", "chat topic(s)"),
    (VOICE_TABLE, "person_id", "\"How I write\" profile(s)"),
    (VOICE_HISTORY_TABLE, "person_id", "earlier \"How I write\" version(s)"),
    ("chat_review_lessons", "person_id", "lesson(s) from their chats"),
    ("chat_review_lesson_uses", "person_id", "lesson use(s)"),
    ("worked_out", "person_id", "worked-out figure(s)"),
    ("worked_out_passes", "person_id", "worked-out pass day(s)"),
)

# What the client's written request is called on our side: a ticket or
# letter reference, never anything from the request's text.
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/#-]{0,79}$")


class ErasureRefused(Exception):
    """Why nothing was erased, in a sentence for the operator."""


class Interrupted(Exception):
    """The erase stopped after it began: some of it may already be gone."""


class NotRecorded(Exception):
    """Erased, but the closing audit row couldn't be written."""


class NotScrubbed(Exception):
    """Erased and recorded, but the file couldn't be rewritten."""


# For the answer to the client: what the command can't reach.
BACKUPS_NOTE = (
    "Backups taken before now still hold this data until they age out "
    "(14 days for a hosted install's nightly backups)."
)


@dataclass(frozen=True)
class Chat:
    session_id: str
    created_at: str
    messages: int


@dataclass(frozen=True)
class Plan:
    person_id: int
    chats: tuple[Chat, ...]
    notes: int
    pinned_notes: int
    note_ids: tuple[int, ...] = field(repr=False)
    # Counts of OWN_ROWS, by table.
    own: tuple[tuple[str, int], ...] = ()
    # What stays and can hold their words or name: (what it is, how many).
    # Never part of the code, which is made from what would go.
    stays: tuple[tuple[str, int], ...] = ()

    @property
    def code(self) -> str:
        """Twelve characters that change whenever what would go changes."""
        listed = {
            "person": self.person_id,
            "chats": [[c.session_id, c.messages] for c in self.chats],
            "notes": list(self.note_ids),
            "own": [list(row) for row in self.own],
        }
        return hashlib.sha256(json.dumps(listed, sort_keys=True).encode()).hexdigest()[:12]

    def counts(self) -> dict[str, int]:
        return {
            "chats": len(self.chats), "messages": sum(c.messages for c in self.chats),
            "notes": self.notes, "pinned_notes": self.pinned_notes, **dict(self.own),
        }

    def stays_line(self) -> str:
        """What the erase leaves that can hold their words or name."""
        counted = ", ".join(f"{n} {label}" for label, n in self.stays)
        return (
            f"Stays, and can hold their words or name: {counted}. Also their messages in chats other people own, "
            "and company facts recorded from their words. Other rows that name them are not counted."
        )

    def lines(self) -> list[str]:
        labels = {table: label for table, _col, label in OWN_ROWS}
        own = "".join(f", {n} {labels[t]}" for t, n in self.own if n)
        out = [
            f"Person {self.person_id}: {len(self.chats)} chat(s), "
            f"{sum(c.messages for c in self.chats)} message(s), "
            f"{self.notes} note(s), {self.pinned_notes} of them pinned{own}.",
        ]
        out += [f"- chat {c.session_id}, started {c.created_at}, {c.messages} message(s)" for c in self.chats]
        return out


def _db(db_path: Path | None) -> Path:
    if db_path is not None:
        return db_path
    from openexecutive.memory import episodic

    return Path(episodic.DB_PATH)


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _former_teammate(person_id: int, db_path: Path | None) -> None:
    from openexecutive.people import store as people_store

    person = people_store.get_person(person_id, db_path=db_path)
    if person is None:
        raise ErasureRefused(f"Nobody on the roster has id {person_id}.")
    if not person.archived:
        raise ErasureRefused(
            f"Person {person_id} isn't archived. Only a former teammate's data is erased: archive them first.",
        )
    if person.is_principal:
        raise ErasureRefused(f"Person {person_id} is the principal.")


def _stays(conn: sqlite3.Connection, tables: set[str], person_id: int) -> tuple[tuple[str, int], ...]:
    """Counts of what the erase leaves: their cards, the Home notices of
    their leaving, the workflows the archive's audit row says it passed, the
    runs they started and the documents recorded as their uploads."""
    from openexecutive.people.leaver_cards import SOURCE as CARDS_SOURCE
    from openexecutive.workflows.leaver import SOURCE as WORKFLOWS_SOURCE

    def theirs(table: str, column: str) -> int:
        if table not in tables or column not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            return 0
        return int(conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {column} = ?", (person_id,),  # noqa: S608 — names from this file
        ).fetchone()[0])

    notices = workflows = 0
    if "alerts" in tables:
        notices = int(conn.execute(
            "SELECT COUNT(*) FROM alerts WHERE external_id = ? AND source IN (?, ?)",
            (f"person:{person_id}", CARDS_SOURCE, WORKFLOWS_SOURCE),
        ).fetchone()[0])
    if "audit_log" in tables:
        for (text,) in conn.execute(
            "SELECT details_json FROM audit_log WHERE event_type = 'workflows_passed_to_principal'",
        ):
            try:
                details = json.loads(text)
            except (TypeError, ValueError):
                continue
            if isinstance(details, dict) and details.get("person_id") == person_id:
                owned = details.get("owned")
                workflows += len(owned) if isinstance(owned, list) else 0
    return (
        ("approval card(s) they were the approver of", theirs("decision_instances", "approver_person_id")),
        ("Home notice(s) about their leaving", notices),
        ("workflow(s) passed to the account owner", workflows),
        ("workflow run(s) they started, with their output", theirs("workflow_runs", "owner_person_id")),
        ("document(s) they uploaded", theirs("document_records", "uploaded_by")),
    )


def plan(person_id: int, *, db_path: Path | None = None) -> Plan:
    """What erasing ``person_id``'s chats and notes would delete. Changes
    nothing. Raises ErasureRefused for anyone not archived."""
    _former_teammate(person_id, db_path)
    path = _db(db_path)
    with sqlite3.connect(str(path), timeout=30.0) as conn:
        tables = _tables(conn)
        chats: list[Chat] = []
        if "sessions" in tables:
            count = (
                "(SELECT COUNT(*) FROM chat_messages m WHERE m.session_id = s.session_id)"
                if "chat_messages" in tables else "0"
            )
            chats = [
                Chat(str(sid), str(created), int(n))
                for sid, created, n in conn.execute(
                    f"SELECT s.session_id, s.created_at, {count} FROM sessions s "  # noqa: S608 — constant SQL
                    "WHERE s.caller_person_id = ? ORDER BY s.created_at, s.session_id",
                    (person_id,),
                )
            ]
        notes: list[tuple[int, int]] = (
            [(int(i), int(p)) for i, p in conn.execute(
                f"SELECT id, pinned FROM {NOTES_TABLE} WHERE person_id = ? ORDER BY id",  # noqa: S608 — constant table name
                (person_id,),
            )]
            if NOTES_TABLE in tables else []
        )
        own = tuple(
            (table, int(conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {column} = ?", (person_id,),  # noqa: S608 — constant names
            ).fetchone()[0]) if table in tables else 0)
            for table, column, _label in OWN_ROWS
        )
        stays = _stays(conn, tables, person_id)
    return Plan(
        person_id=person_id, chats=tuple(chats), notes=len(notes),
        pinned_notes=sum(1 for _i, p in notes if p), note_ids=tuple(i for i, _p in notes), own=own,
        stays=stays,
    )


def valid_ref(request_ref: str) -> str:
    ref = (request_ref or "").strip()
    if not _REF.match(ref):
        raise ErasureRefused(
            "Give the client's request reference: up to 80 letters, digits and . _ : / # -, "
            "e.g. a ticket number. Never the request's text.",
        )
    return ref


def erase(person_id: int, *, code: str, request_ref: str, db_path: Path | None = None) -> tuple[Plan, str]:
    """Delete what ``plan(person_id)`` lists, only when ``code`` is that
    list's code now, recording ``request_ref``. Returns what was deleted and
    peer memory's status (ok, or disabled when it isn't used).

    Raises ErasureRefused, having deleted nothing, for anyone not archived,
    a bad reference, a stale code or a first audit row that can't be
    written; Interrupted when it stopped after it began (peer memory
    unreachable, before anything here; any other failure, partway);
    NotRecorded (saying whether the file was still rewritten) or
    NotScrubbed, having deleted it all, when the closing row or the file's
    rewrite failed."""
    ref = valid_ref(request_ref)
    listed = plan(person_id, db_path=db_path)
    if code.strip().lower() != listed.code:
        raise ErasureRefused(
            "That code isn't the list's as it stands now: run the dry run again, check it, and use its code.",
        )
    path = _db(db_path)
    try:
        _audit("person_data_erasure_started", "Began erasing a former teammate's chats and notes", listed, ref, {})
    except Exception as error:
        raise ErasureRefused(f"the audit row couldn't be written ({type(error).__name__}), so nothing was erased") from error
    try:
        peer = _forget_peer_memory(person_id, path)
        if peer == "error":
            raise Interrupted("peer memory (Honcho) couldn't be reached or didn't delete everything; nothing here was deleted yet")
        _delete_local(listed, path)
    except Interrupted:
        raise
    except Exception as error:
        raise Interrupted(type(error).__name__) from error
    not_recorded: str | None = None
    try:
        _audit("person_data_erased", "Erased a former teammate's chats and notes on the client's request",
               listed, ref, {"peer_memory": peer})
    except Exception as error:
        not_recorded = type(error).__name__
    # The file is rewritten whether or not the closing row was written.
    try:
        _scrub(path)
    except sqlite3.Error as error:
        if not_recorded is not None:
            raise NotRecorded(f"{not_recorded}; and the file wasn't rewritten: {error}") from error
        raise NotScrubbed(str(error)) from error
    if not_recorded is not None:
        raise NotRecorded(f"{not_recorded}; the file was rewritten")
    return listed, peer


def _forget_peer_memory(person_id: int, path: Path) -> str:
    """What Honcho holds of them and their chats: ok, disabled or error.
    The session ids are read before the rows go, leaving out any that is
    also someone else's (``demo_reset.honcho_sessions``)."""
    from openexecutive.cli.demo_reset import honcho_sessions
    from openexecutive.memory import honcho_client

    sessions = honcho_sessions([person_id], path)
    summary: dict[str, Any] = asyncio.run(honcho_client.forget_people([person_id], sessions))
    status = str(summary.get("status") or "error")
    return "error" if status == "ok" and summary.get("failed") else status


def _delete_local(listed: Plan, path: Path) -> None:
    from openexecutive.memory import session_store

    for chat in listed.chats:
        # With its words in the audit log (unless a hold is set) and what is
        # kept with it: its files, shares, Drive reads, review rows.
        session_store.delete_session(chat.session_id, path, clear_audit_text=True)
    with sqlite3.connect(str(path), timeout=30.0) as conn:
        conn.execute("PRAGMA secure_delete = ON")
        tables = _tables(conn)
        if NOTES_TABLE in tables:
            conn.execute(f"DELETE FROM {NOTES_TABLE} WHERE person_id = ?", (listed.person_id,))  # noqa: S608
        for table, column, _label in OWN_ROWS:
            if table in tables:
                conn.execute(f"DELETE FROM {table} WHERE {column} = ?", (listed.person_id,))  # noqa: S608 — constant names


def _scrub(
    path: Path, *, tries: int = 5, wait: float = 1.0, timeout: float = 60.0, checkpoint_timeout: float = 2.0,
) -> None:
    """Leave none of the deleted bytes readable in the file: fold the
    write-ahead log in, rewrite the file without its free pages (VACUUM),
    and empty the log again. A checkpoint doesn't raise while a reader (the
    running API) holds a snapshot: it reports itself busy, and the old pages
    stay. So each is checked, and tried again a few times; still busy, or a
    file too busy to VACUUM, raises sqlite3.OperationalError. The rows are
    gone either way: the operator runs the command again when it's quiet.
    A checkpoint waits ``checkpoint_timeout`` at most, as it holds the
    writer's lock while it waits and the running API's writes give up after
    a few seconds; VACUUM gets ``timeout``."""
    import time

    conn = sqlite3.connect(str(path), timeout=timeout, isolation_level=None)
    try:
        for step in ("checkpoint", "vacuum", "checkpoint"):
            for attempt in range(tries):
                if step == "vacuum":
                    conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
                    conn.execute("VACUUM")
                    break
                conn.execute(f"PRAGMA busy_timeout = {int(checkpoint_timeout * 1000)}")
                # (busy, frames in the log, frames checkpointed): done when not
                # busy and every frame is in the file; -1s outside WAL mode.
                row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if row is None or (not row[0] and row[1] == row[2]):
                    break
                if attempt == tries - 1:
                    raise sqlite3.OperationalError("the write-ahead log is held open by another connection")
                time.sleep(wait)
    finally:
        conn.close()


def _audit(event: str, summary: str, listed: Plan, ref: str, extra: dict[str, Any]) -> None:
    """A row with who, the request's reference and the counts (planned, on
    the first; done, on the closing one). Written through the logger
    itself, not ``log_event``, which swallows a failure: this one raises."""
    from openexecutive.audit.logger import get_audit_logger

    get_audit_logger().log(
        event,
        summary,
        actor="operator-cli",
        details={"person_id": listed.person_id, "request_ref": ref, **listed.counts(), **extra},
        principal_only=True,
    )
