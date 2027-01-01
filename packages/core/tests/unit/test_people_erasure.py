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


KEPT = "zq-kept-marker-sam-stays"


def _chat(db: Path, sid: str, person: int, messages: int, created: str = "2026-11-02T09:00:00Z",
          words: str = SECRET) -> None:
    session_store.create_session(sid, f"Chat {sid}", created, caller_person_id=person, db_path=db)
    for i in range(messages):
        session_store.save_message(sid, "user" if i % 2 == 0 else "assistant", f"{words} {i}", db_path=db)


def _note(db: Path, person: int, *, pinned: bool, words: str = SECRET) -> int:
    with sqlite3.connect(db) as conn:
        cur = conn.execute(
            f"INSERT INTO {NOTES_TABLE} (person_id, source, channel, conversation_key, kind, summary, quote,"  # noqa: S608
            " trust, occurred_at, created_at, pinned) VALUES (?, 'email', 'email', 'k', 'promise', ?, ?,"
            " 'verified', '2026-11-02T09:00:00Z', '2026-11-02T09:00:00Z', ?)",
            (person, words, words, 1 if pinned else 0),
        )
        return int(cur.lastrowid or 0)


def _voice(db: Path, person: int, words: str) -> None:
    from openexecutive.delegation.schema import VOICE_HISTORY_TABLE, VOICE_TABLE, ensure_schema

    profile = json.dumps({"style": words})
    with sqlite3.connect(db) as conn:
        ensure_schema(conn)
        conn.execute(f"INSERT INTO {VOICE_TABLE} (person_id, profile) VALUES (?, ?)", (person, profile))  # noqa: S608
        for _ in range(2):
            conn.execute(
                f"INSERT INTO {VOICE_HISTORY_TABLE} (person_id, created_at, profile, updated_by)"  # noqa: S608
                " VALUES (?, '2026-11-02T09:00:00Z', ?, 'learned')",
                (person, profile),
            )


def _lesson_and_figure(db: Path, person: int, sid: str, words: str) -> None:
    from openexecutive.memory import lessons, worked_out

    lessons._connect(db).close()
    worked_out._connect(db).close()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO chat_review_lessons (person_id, text, quote, session_id, created_at)"
            " VALUES (?, 'Lead with the number', ?, ?, '2026-11-02T09:00:00Z')",
            (person, words, sid),
        )
        conn.execute(
            "INSERT INTO worked_out (person_id, subject, subject_key, figure, source, session_id, created_at)"
            " VALUES (?, ?, 'k', '12%', 'chat', ?, '2026-11-02T09:00:00Z')",
            (person, words, sid),
        )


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
                "SELECT event_type, details_json, actor FROM audit_log WHERE event_type LIKE 'person_data_eras%'"
                " ORDER BY id",
            )
        ]


@pytest.fixture()
def team(db: Path) -> dict[str, int]:
    gone = people_store.upsert_person(full_name="Robin Leaver", email="robin@fernway.example", db_path=db)
    stays = people_store.upsert_person(full_name="Sam Stayer", email="sam@fernway.example", db_path=db)
    _chat(db, "robin-1", gone, 3, "2026-11-01T08:00:00Z")
    _chat(db, "robin-2", gone, 2, "2026-11-03T08:00:00Z")
    _chat(db, "sam-1", stays, 2, words=KEPT)
    _note(db, gone, pinned=True)
    _note(db, gone, pinned=False)
    _note(db, stays, pinned=True, words=KEPT)
    _voice(db, gone, SECRET)
    _voice(db, stays, KEPT)
    _lesson_and_figure(db, gone, "robin-1", SECRET)
    _lesson_and_figure(db, stays, "sam-1", KEPT)
    _topic(db, gone, "Acme renewal")
    _topic(db, stays, "Acme renewal")
    people_store.archive_person(gone, db_path=db)
    return {"gone": gone, "stays": stays}


def test_the_dry_run_lists_what_would_go_by_id_date_and_count_and_deletes_nothing(
    db: Path, team: dict[str, int],
) -> None:
    listed = erasure.plan(team["gone"], db_path=db)
    assert [(c.session_id, c.messages) for c in listed.chats] == [("robin-1", 3), ("robin-2", 2)]
    assert (listed.notes, listed.pinned_notes) == (2, 1)
    assert {t: n for t, n in listed.own if n} == {
        "chat_topics": 1, "delegation_voice": 1, "delegation_voice_history": 2,
        "chat_review_lessons": 1, "worked_out": 1,
    }
    text = "\n".join(listed.lines())
    assert (
        "2 chat(s), 5 message(s), 2 note(s), 1 of them pinned, 1 chat topic(s), 1 \"How I write\" profile(s), "
        "2 earlier \"How I write\" version(s), 1 lesson(s) from their chats, 1 worked-out figure(s)."
    ) in text
    assert "robin-1, started 2026-11-01T08:00:00Z" in text
    # Never a title or anything said.
    assert SECRET not in text and "Chat robin" not in text and "Acme" not in text
    assert _count(db, "SELECT COUNT(*) FROM chat_messages") == 7
    assert _audit_rows(db) == []


def test_erase_deletes_their_chats_topics_and_notes_only_and_audits_the_reference(
    db: Path, team: dict[str, int],
) -> None:
    code = erasure.plan(team["gone"], db_path=db).code
    done, peer = erasure.erase(team["gone"], code=code, request_ref="TICKET-4411", db_path=db)
    assert len(done.chats) == 2 and peer == "disabled"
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
    counts = {
        "person_id": gone, "request_ref": "TICKET-4411", "chats": 2, "messages": 5, "notes": 2, "pinned_notes": 1,
        "chat_topics": 1, "delegation_voice": 1, "delegation_voice_history": 2, "chat_review_lessons": 1,
        "chat_review_lesson_uses": 0, "worked_out": 1, "worked_out_passes": 0,
    }
    assert rows == [
        ("person_data_erasure_started", counts, "operator-cli"),
        ("person_data_erased", {**counts, "peer_memory": "disabled"}, "operator-cli"),
    ]
    assert SECRET not in json.dumps(rows)
    assert _count(db, "SELECT COUNT(*) FROM delegation_voice WHERE person_id = ?", gone) == 0
    assert _count(db, "SELECT COUNT(*) FROM delegation_voice_history WHERE person_id = ?", gone) == 0
    assert _count(db, "SELECT COUNT(*) FROM delegation_voice_history WHERE person_id = ?", stays) == 2
    for table in ("chat_review_lessons", "worked_out"):
        assert _count(db, f"SELECT COUNT(*) FROM {table} WHERE person_id = ?", gone) == 0  # noqa: S608
        assert _count(db, f"SELECT COUNT(*) FROM {table} WHERE person_id = ?", stays) == 1  # noqa: S608
    # Not readable anywhere in the file or its log: not in a free page either.
    raw = b"".join(p.read_bytes() for p in db.parent.glob(db.name + "*"))
    assert SECRET.encode() not in raw
    assert KEPT.encode() in raw
    # Run again, nothing is left to list.
    again = erasure.plan(gone, db_path=db)
    assert (again.chats, again.notes, sum(n for _t, n in again.own)) == ((), 0, 0)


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
    assert "Backups taken before now still hold this data until they age out (14 days" in done.output
    assert _count(db, "SELECT COUNT(*) FROM chat_messages WHERE session_id LIKE 'robin-%'") == 0
    refused = runner.invoke(cli, ["erase-former-teammate", "--person-id", str(team["stays"])])
    assert refused.exit_code == 1 and "isn't archived" in refused.output


def _run(db: Path, person: int, ref: str = "TICKET-9") -> object:
    from openexecutive.cli import cli

    code = erasure.plan(person, db_path=db).code
    return CliRunner().invoke(cli, [
        "erase-former-teammate", "--person-id", str(person), "--code", code, "--request-ref", ref,
    ])


def test_a_failed_closing_row_is_reported_as_erased_but_not_recorded(
    db: Path, team: dict[str, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = erasure._audit

    def closing_fails(event: str, *a: object, **k: object) -> None:
        if event == "person_data_erased":
            raise sqlite3.OperationalError("disk I/O error")
        real(event, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(erasure, "_audit", closing_fails)
    got = _run(db, team["gone"])
    assert got.exit_code == 2  # type: ignore[attr-defined]
    assert "Erased, but the closing audit row failed" in got.output and "TICKET-9" in got.output  # type: ignore[attr-defined]
    assert "the file was rewritten" in got.output  # type: ignore[attr-defined]
    raw = b"".join(p.read_bytes() for p in db.parent.glob(db.name + "*"))
    assert SECRET.encode() not in raw
    assert _count(db, "SELECT COUNT(*) FROM chat_messages WHERE session_id LIKE 'robin-%'") == 0
    # The started row has the request and every planned count.
    assert [(e, d["chats"], d["messages"]) for e, d, _a in _audit_rows(db)] == [("person_data_erasure_started", 2, 5)]


def test_no_first_row_means_nothing_is_erased(db: Path, team: dict[str, int], monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: object, **_k: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(erasure, "_audit", broken)
    got = _run(db, team["gone"])
    assert got.exit_code == 1 and "Nothing erased" in got.output  # type: ignore[attr-defined]
    assert _count(db, "SELECT COUNT(*) FROM chat_messages WHERE session_id LIKE 'robin-%'") == 5


def test_an_erase_stopped_partway_says_so_and_the_started_row_holds_the_whole_plan(
    db: Path, team: dict[str, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = session_store.delete_session
    calls = {"n": 0}

    def second_fails(*a: object, **k: object) -> bool:
        calls["n"] += 1
        if calls["n"] == 2:
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(session_store, "delete_session", second_fails)
    got = _run(db, team["gone"])
    assert got.exit_code == 4  # type: ignore[attr-defined]
    assert "Stopped partway" in got.output and "Run the dry run again" in got.output  # type: ignore[attr-defined]
    assert [(e, d["chats"], d["messages"]) for e, d, _a in _audit_rows(db)] == [("person_data_erasure_started", 2, 5)]
    # The rest is erased by a second run, which records its own pair.
    monkeypatch.setattr(session_store, "delete_session", real)
    again = _run(db, team["gone"], "TICKET-9")
    assert again.exit_code == 0, again.output  # type: ignore[attr-defined]
    assert _count(db, "SELECT COUNT(*) FROM chat_messages WHERE session_id LIKE 'robin-%'") == 0


def test_peer_memory_that_cant_be_reached_stops_the_erase_before_anything_here_goes(
    db: Path, team: dict[str, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.memory import honcho_client

    asked: list[tuple[list[int], list[str]]] = []

    async def unreachable(person_ids: list[int], session_ids: list[str]) -> dict[str, object]:
        asked.append((person_ids, session_ids))
        return {"status": "error", "conclusions": 0, "sessions": 0, "failed": 0}

    monkeypatch.setattr(honcho_client, "forget_people", unreachable)
    got = _run(db, team["gone"])
    assert got.exit_code == 4 and "Honcho" in got.output  # type: ignore[attr-defined]
    # Their chats' sessions and their own, never someone else's.
    assert asked == [([team["gone"]], sorted(["robin-1", "robin-2", f"person-{team['gone']}"]))]
    assert _count(db, "SELECT COUNT(*) FROM chat_messages WHERE session_id LIKE 'robin-%'") == 5

    async def done(person_ids: list[int], session_ids: list[str]) -> dict[str, object]:
        return {"status": "ok", "conclusions": 3, "sessions": 3, "failed": 0}

    monkeypatch.setattr(honcho_client, "forget_people", done)
    ok = _run(db, team["gone"])
    assert ok.exit_code == 0 and "Peer memory: ok" in ok.output  # type: ignore[attr-defined]


def test_a_reader_holding_the_log_open_is_reported_not_scrubbed(
    db: Path, team: dict[str, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A checkpoint under a reader's snapshot returns busy instead of
    raising: the erase must say the file wasn't rewritten, not succeed."""
    real = erasure._scrub
    monkeypatch.setattr(erasure, "_scrub", lambda path: real(path, tries=2, wait=0.01, timeout=0.5))
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    reader = sqlite3.connect(db, isolation_level=None)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM chat_messages").fetchone()
        code = erasure.plan(team["gone"], db_path=db).code
        with pytest.raises(erasure.NotScrubbed):
            erasure.erase(team["gone"], code=code, request_ref="TICKET-7", db_path=db)
    finally:
        reader.close()
    # The rows are gone and recorded; once nobody holds it, a scrub works.
    assert _count(db, "SELECT COUNT(*) FROM chat_messages WHERE session_id LIKE 'robin-%'") == 0
    assert [e for e, _d, _a in _audit_rows(db)] == ["person_data_erasure_started", "person_data_erased"]
    real(db)
    raw = b"".join(p.read_bytes() for p in db.parent.glob(db.name + "*"))
    assert SECRET.encode() not in raw


def test_the_command_says_not_finished_when_the_file_isnt_rewritten(
    db: Path, team: dict[str, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def busy(path: Path) -> None:
        raise sqlite3.OperationalError("the write-ahead log is held open by another connection")

    monkeypatch.setattr(erasure, "_scrub", busy)
    got = _run(db, team["gone"])
    assert got.exit_code == 3  # type: ignore[attr-defined]
    assert got.output.startswith("Not finished") and "run the dry run and the erase again" in got.output.lower()  # type: ignore[attr-defined]
    assert "Erased:" not in got.output  # type: ignore[attr-defined]


def test_a_held_file_never_holds_the_writers_lock_for_long(db: Path, team: dict[str, int]) -> None:
    """Each checkpoint try waits about two seconds at most, not the minute
    VACUUM may take: it holds the writer's lock while it waits, and the
    running API's writes give up after five."""
    import time

    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("INSERT INTO chat_topics (owner_person_id, name, created_at) VALUES (1, 'x', 'now')")
    reader = sqlite3.connect(db, isolation_level=None)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM chat_messages").fetchone()
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError):
            erasure._scrub(db, tries=2, wait=0.01)
        assert time.monotonic() - started < 15
    finally:
        reader.close()


def test_both_runs_say_how_many_cards_notices_and_workflows_stay(db: Path, team: dict[str, int]) -> None:
    from openexecutive.alerts import store as alerts_store
    from openexecutive.cli import cli
    from openexecutive.people import leaver_cards
    from openexecutive.workflows import leaver, persistence

    gone, stays = team["gone"], team["stays"]
    code = erasure.plan(gone, db_path=db).code
    alerts_store.initialize_db(db)
    persistence.initialize_runs_db(db)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS document_records (filename TEXT PRIMARY KEY, uploaded_by INTEGER)")
        for n, person in enumerate((gone, gone, stays)):
            conn.execute("INSERT INTO document_records (filename, uploaded_by) VALUES (?, ?)", (f"{SECRET}-{n}", person))
        for n, person in enumerate((gone, stays, None)):
            conn.execute(
                "INSERT INTO workflow_runs (run_id, workflow_name, title, status, inputs, created_at, updated_at,"
                " owner_person_id) VALUES (?, 'brief', ?, 'done', '{}', '2026-11-02', '2026-11-02', ?)",
                (f"r{n}", SECRET, person),
            )
        for person, cards in ((gone, ("proposed", "rejected")), (stays, ("proposed",))):
            for n, status in enumerate(cards):
                conn.execute(
                    "INSERT INTO decision_instances (decision_class, created_at, proposed_payload_json,"
                    " idempotency_key, gate_mode, approver_person_id, status)"
                    " VALUES ('delegation_reply', '2026-11-02T09:00:00Z', ?, ?, 'approve', ?, ?)",
                    (json.dumps({"draft_body": SECRET}), f"{person}-{n}", person, status),
                )
            for source in (leaver_cards.SOURCE, leaver.SOURCE, "other"):
                conn.execute(
                    "INSERT INTO alerts (external_id, source, severity, headline, body, created_at)"
                    " VALUES (?, ?, 'medium', ?, '', '2026-11-02T09:00:00Z')",
                    (f"person:{person}", source, SECRET),
                )
            conn.execute(
                "INSERT INTO audit_log (ts, event_type, actor, summary, details_json)"
                " VALUES ('2026-11-02T09:00:00Z', 'workflows_passed_to_principal', 'system', 'moved', ?)",
                (json.dumps({"person_id": person, "owned": [SECRET, "b", "c"], "recipient_only": ["d"]}),),
            )
    line = (
        "Stays, and can hold their words or name: 2 approval card(s) they were the approver of, "
        "2 Home notice(s) about their leaving, 3 workflow(s) passed to the account owner, "
        "1 workflow run(s) they started, with their output, 2 document(s) they uploaded."
    )
    runner = CliRunner()
    dry = runner.invoke(cli, ["erase-former-teammate", "--person-id", str(gone)])
    assert dry.exit_code == 0 and line in dry.output and SECRET not in dry.output
    # What stays is no part of the code.
    assert erasure.plan(gone, db_path=db).code == code
    done = runner.invoke(cli, [
        "erase-former-teammate", "--person-id", str(gone), "--code", code, "--request-ref", "TICKET-4412",
    ])
    assert done.exit_code == 0 and line in done.output and SECRET not in done.output
    assert _count(db, "SELECT COUNT(*) FROM decision_instances WHERE approver_person_id = ?", gone) == 2
    assert _count(db, "SELECT COUNT(*) FROM alerts") == 6
