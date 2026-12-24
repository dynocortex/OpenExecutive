"""Erase a former teammate's chats and notes, on the client's written request.

An operator command (``openexecutive erase-former-teammate``), never a button
in the app: what it deletes can't be brought back. It works on an archived
person only, and in two steps. ``plan`` lists what would go, by id, date and
count only, never a title or a note's words, and gives a code made from that
list. ``erase`` deletes only when given the code of the list as it stands
now, so nothing goes that the operator didn't see listed. It writes one audit
row naming the client's request reference and the counts, never the content.

What goes: every conversation the person had (``session_store.delete_session``,
with what is kept with it and its words in the audit log, unless a legal hold
is set), their chat topics, and every note kept of what happened to them
(``memory.history``), pinned ones included. Archiving already cleared their
words from the audit log and freed the rest of what was theirs
(``people.store._after_archive``).
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from openexecutive.memory.history_schema import NOTES_TABLE

# What the client's written request is called on our side: a ticket or
# letter reference, never anything from the request's text.
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/#-]{0,79}$")


class ErasureRefused(Exception):
    """Why nothing was erased, in a sentence for the operator."""


@dataclass(frozen=True)
class Chat:
    session_id: str
    created_at: str
    messages: int


@dataclass(frozen=True)
class Plan:
    person_id: int
    chats: tuple[Chat, ...]
    topics: int
    notes: int
    pinned_notes: int
    note_ids: tuple[int, ...] = field(repr=False)

    @property
    def code(self) -> str:
        """Twelve characters that change whenever what would go changes."""
        listed = {
            "person": self.person_id,
            "chats": [[c.session_id, c.messages] for c in self.chats],
            "topics": self.topics,
            "notes": list(self.note_ids),
        }
        return hashlib.sha256(json.dumps(listed, sort_keys=True).encode()).hexdigest()[:12]

    def lines(self) -> list[str]:
        out = [
            f"Person {self.person_id}: {len(self.chats)} chat(s), "
            f"{sum(c.messages for c in self.chats)} message(s), {self.topics} chat topic(s), "
            f"{self.notes} note(s), {self.pinned_notes} of them pinned.",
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
        topics = (
            int(conn.execute("SELECT COUNT(*) FROM chat_topics WHERE owner_person_id = ?", (person_id,)).fetchone()[0])
            if "chat_topics" in tables else 0
        )
        notes: list[tuple[int, int]] = (
            [(int(i), int(p)) for i, p in conn.execute(
                f"SELECT id, pinned FROM {NOTES_TABLE} WHERE person_id = ? ORDER BY id",  # noqa: S608 — constant table name
                (person_id,),
            )]
            if NOTES_TABLE in tables else []
        )
    return Plan(
        person_id=person_id, chats=tuple(chats), topics=topics, notes=len(notes),
        pinned_notes=sum(1 for _i, p in notes if p), note_ids=tuple(i for i, _p in notes),
    )


def valid_ref(request_ref: str) -> str:
    ref = (request_ref or "").strip()
    if not _REF.match(ref):
        raise ErasureRefused(
            "Give the client's request reference: up to 80 letters, digits and . _ : / # -, "
            "e.g. a ticket number. Never the request's text.",
        )
    return ref


def erase(person_id: int, *, code: str, request_ref: str, db_path: Path | None = None) -> Plan:
    """Delete what ``plan(person_id)`` lists, only when ``code`` is that
    list's code now, and write one audit row naming ``request_ref``.
    Returns what was deleted. Raises ErasureRefused, having deleted
    nothing, for anyone not archived, a bad reference or a stale code."""
    ref = valid_ref(request_ref)
    listed = plan(person_id, db_path=db_path)
    if code.strip().lower() != listed.code:
        raise ErasureRefused(
            "That code isn't the list's as it stands now: run the dry run again, check it, and use its code.",
        )
    from openexecutive.memory import session_store

    path = _db(db_path)
    for chat in listed.chats:
        # With its words in the audit log (unless a hold is set) and what is
        # kept with it: its files, shares, Drive reads, review rows.
        session_store.delete_session(chat.session_id, path, clear_audit_text=True)
    with sqlite3.connect(str(path), timeout=30.0) as conn:
        tables = _tables(conn)
        if "chat_topics" in tables:
            conn.execute("DELETE FROM chat_topics WHERE owner_person_id = ?", (person_id,))
        if NOTES_TABLE in tables:
            conn.execute(f"DELETE FROM {NOTES_TABLE} WHERE person_id = ?", (person_id,))  # noqa: S608 — constant table name
    _audit(listed, ref)
    return listed


def _audit(done: Plan, ref: str) -> None:
    """The one row: who, the request's reference and the counts. Written
    through the logger itself, not ``log_event``, which swallows a failure:
    this one raises, so the operator knows the erasure has no record."""
    from openexecutive.audit.logger import get_audit_logger

    get_audit_logger().log(
        "person_data_erased",
        "Erased a former teammate's chats and notes on the client's request",
        actor="operator-cli",
        details={
            "person_id": done.person_id,
            "request_ref": ref,
            "chats": len(done.chats),
            "messages": sum(c.messages for c in done.chats),
            "topics": done.topics,
            "notes": done.notes,
            "pinned_notes": done.pinned_notes,
        },
        principal_only=True,
    )
