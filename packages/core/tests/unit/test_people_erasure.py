"""Erasing a former teammate's chats and notes (people/erasure.py and the
``erase-former-teammate`` command): archived people only, a dry run first
whose code the erase must match, one audit row naming the request, and
nothing of anyone else's touched."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner

from openexecutive.audit import text_retention
from openexecutive.audit.logger import AuditLogger, set_audit_logger
from openexecutive.memory import episodic, session_store
from openexecutive.memory.history_schema import NOTES_TABLE
from openexecutive.people import erasure
from openexecutive.people import store as people_store

SECRET = "zq-erase-marker-quarterly-margin"


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """One file for the audit log, sessions, notes and people, as in production."""
    path = tmp_path / "episodic_memory.db"
    monkeypatch.setattr(episodic, "DB_PATH", path)
    monkeypatch.setattr(session_store, "DB_PATH", path)
    monkeypatch.setattr(people_store, "DB_PATH", path)
    episodic.initialize_db(path)
    people_store.initialize_db(path)
    set_audit_logger(AuditLogger(path))
    monkeypatch.setattr(text_retention, "_cleared_on", None)
    yield path
    set_audit_logger(None)


def _chat(db: Path, sid: str, person: int, messages: int, created: str = "2026-11-02T09:00:00Z") -> None:
    session_store.create_session(sid, f"Chat {sid}", created, caller_person_id=person, db_path=db)
    for i in range(messages):
        session_store.save_message(sid, "user" if i % 2 == 0 else "assistant", f"{SECRET} {i}", db_path=db)


def _note(db: Path, person: int, *, pinned: bool) -> int:
    with sqlite3.connect(db) as conn:
        cur = conn.execute(
            f"INSERT INTO {NOTES_TABLE} (person_id, source, channel, conversation_key, kind, summary, quote,"  # noqa: S608
            " trust, occurred_at, created_at, pinned) VALUES (?, 'email', 'email', 'k', 'promise', ?, ?,"
            " 'verified', '2026-11-02T09:00:00Z', '2026-11-02T09:00:00Z', ?)",
            (person, SECRET, SECRET, 1 if pinned else 0),
        )
        return int(cur.lastrowid or 0)


def _topic(db: Path, person: int, name: str) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO chat_topics (owner_person_id, name, created_at) VALUES (?, ?, '2026-11-02T09:00:00Z')",
            (person, name),
        )


def _count(db: Path, sql: str, *args: object) -> int:
    with sqlite3.connect(db) as conn:
        return int(conn.execute(sql, args).fetchone()[0])


def _audit_rows(db: Path) -> list[tuple[str, dict[str, object], str]]:
    with sqlite3.connect(db) as conn:
        return [
            (str(e), json.loads(d or "{}"), str(a))
            for e, d, a in conn.execute(
                "SELECT event_type, details_json, actor FROM audit_log WHERE event_type = 'person_data_erased'",
            )
        ]


@pytest.fixture()
def team(db: Path) -> dict[str, int]:
    gone = people_store.upsert_person(full_name="Robin Leaver", email="robin@fernway.example", db_path=db)
    stays = people_store.upsert_person(full_name="Sam Stayer", email="sam@fernway.example", db_path=db)
    _chat(db, "robin-1", gone, 3, "2026-11-01T08:00:00Z")
    _chat(db, "robin-2", gone, 2, "2026-11-03T08:00:00Z")
    _chat(db, "sam-1", stays, 2)
    _note(db, gone, pinned=True)
    _note(db, gone, pinned=False)
    _note(db, stays, pinned=True)
    _topic(db, gone, "Acme renewal")
    _topic(db, stays, "Acme renewal")
    people_store.archive_person(gone, db_path=db)
    return {"gone": gone, "stays": stays}


def test_the_dry_run_lists_what_would_go_by_id_date_and_count_and_deletes_nothing(
    db: Path, team: dict[str, int],
) -> None:
    listed = erasure.plan(team["gone"], db_path=db)
    assert [(c.session_id, c.messages) for c in listed.chats] == [("robin-1", 3), ("robin-2", 2)]
    assert (listed.topics, listed.notes, listed.pinned_notes) == (1, 2, 1)
    text = "\n".join(listed.lines())
    assert "2 chat(s), 5 message(s), 1 chat topic(s), 2 note(s), 1 of them pinned" in text
    assert "robin-1, started 2026-11-01T08:00:00Z" in text
    # Never a title or anything said.
    assert SECRET not in text and "Chat robin" not in text and "Acme" not in text
    assert _count(db, "SELECT COUNT(*) FROM chat_messages") == 7
    assert _audit_rows(db) == []


def test_erase_deletes_their_chats_topics_and_notes_only_and_audits_the_reference(
    db: Path, team: dict[str, int],
) -> None:
    code = erasure.plan(team["gone"], db_path=db).code
    done = erasure.erase(team["gone"], code=code, request_ref="TICKET-4411", db_path=db)
    assert len(done.chats) == 2
    gone, stays = team["gone"], team["stays"]
    assert _count(db, "SELECT COUNT(*) FROM sessions WHERE caller_person_id = ?", gone) == 0
    assert _count(db, "SELECT COUNT(*) FROM chat_messages WHERE session_id LIKE 'robin-%'") == 0
    assert _count(db, "SELECT COUNT(*) FROM chat_topics WHERE owner_person_id = ?", gone) == 0
    assert _count(db, f"SELECT COUNT(*) FROM {NOTES_TABLE} WHERE person_id = ?", gone) == 0  # noqa: S608
    # Everyone else's stays.
    assert _count(db, "SELECT COUNT(*) FROM chat_messages WHERE session_id = 'sam-1'") == 2
    assert _count(db, "SELECT COUNT(*) FROM chat_topics WHERE owner_person_id = ?", stays) == 1
    assert _count(db, f"SELECT COUNT(*) FROM {NOTES_TABLE} WHERE person_id = ?", stays) == 1  # noqa: S608
    # The person stays on the roster, archived.
    person = people_store.get_person(gone, db_path=db)
    assert person is not None and person.archived
    rows = _audit_rows(db)
    assert rows == [("person_data_erased", {
        "person_id": gone, "request_ref": "TICKET-4411", "chats": 2, "messages": 5,
        "topics": 1, "notes": 2, "pinned_notes": 1,
    }, "operator-cli")]
    assert SECRET not in json.dumps(rows)
    # Run again, nothing is left to list.
    again = erasure.plan(gone, db_path=db)
    assert (again.chats, again.topics, again.notes) == ((), 0, 0)


def test_anyone_not_archived_is_refused_and_nothing_goes(db: Path, team: dict[str, int]) -> None:
    for person_id in (team["stays"], 9999):
        with pytest.raises(erasure.ErasureRefused):
            erasure.plan(person_id, db_path=db)
        with pytest.raises(erasure.ErasureRefused):
            erasure.erase(person_id, code="0" * 12, request_ref="TICKET-1", db_path=db)
    assert _count(db, "SELECT COUNT(*) FROM chat_messages WHERE session_id = 'sam-1'") == 2
    assert _audit_rows(db) == []


def test_a_stale_code_or_a_bad_reference_deletes_nothing(db: Path, team: dict[str, int]) -> None:
    code = erasure.plan(team["gone"], db_path=db).code
    # Something new of theirs since the dry run: the code no longer matches.
    _note(db, team["gone"], pinned=False)
    with pytest.raises(erasure.ErasureRefused, match="dry run again"):
        erasure.erase(team["gone"], code=code, request_ref="TICKET-4411", db_path=db)
    fresh = erasure.plan(team["gone"], db_path=db).code
    assert fresh != code
    for ref in ("", "  ", "Please erase everything Robin said about Acme", "x" * 81, "-lead"):
        with pytest.raises(erasure.ErasureRefused, match="reference"):
            erasure.erase(team["gone"], code=fresh, request_ref=ref, db_path=db)
    assert _count(db, "SELECT COUNT(*) FROM chat_messages WHERE session_id LIKE 'robin-%'") == 5
    assert _audit_rows(db) == []


def test_the_command_is_a_dry_run_without_its_code_and_erases_with_it(db: Path, team: dict[str, int]) -> None:
    from openexecutive.cli import cli

    runner = CliRunner()
    dry = runner.invoke(cli, ["erase-former-teammate", "--person-id", str(team["gone"])])
    assert dry.exit_code == 0, dry.output
    assert "Dry run: nothing deleted" in dry.output and SECRET not in dry.output
    code = erasure.plan(team["gone"], db_path=db).code
    assert f"--code {code}" in dry.output
    assert _count(db, "SELECT COUNT(*) FROM chat_messages WHERE session_id LIKE 'robin-%'") == 5
    # A code without the request's reference is refused.
    no_ref = runner.invoke(cli, ["erase-former-teammate", "--person-id", str(team["gone"]), "--code", code])
    assert no_ref.exit_code == 1 and "Nothing erased" in no_ref.output
    done = runner.invoke(cli, [
        "erase-former-teammate", "--person-id", str(team["gone"]), "--code", code, "--request-ref", "TICKET-4411",
    ])
    assert done.exit_code == 0, done.output
    assert "Erased:" in done.output
    assert _count(db, "SELECT COUNT(*) FROM chat_messages WHERE session_id LIKE 'robin-%'") == 0
    refused = runner.invoke(cli, ["erase-former-teammate", "--person-id", str(team["stays"])])
    assert refused.exit_code == 1 and "isn't archived" in refused.output
