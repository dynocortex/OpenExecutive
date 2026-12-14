"""How long the audit log keeps a conversation's words (audit/text_retention.py):
the period, a deleted conversation, a removed person, the legal hold, the
file's bytes, slot copies, and who may set any of it off."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from openexecutive.audit import logger as audit_logger
from openexecutive.audit import text_retention
from openexecutive.audit.logger import TEXT_EVENT_TYPES, AuditLogger, set_audit_logger
from openexecutive.config import Settings, get_settings
from openexecutive.memory import episodic, session_store
from openexecutive.people import store as people_store

NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=91)
NEW = NOW - timedelta(days=10)
MARKER = "zq-marker-7f3a9c-quarterly-margin"


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """One file for the audit log, sessions and people, as in production."""
    path = tmp_path / "episodic_memory.db"
    monkeypatch.setattr(episodic, "DB_PATH", path)
    monkeypatch.setattr(session_store, "DB_PATH", path)
    monkeypatch.setattr(people_store, "DB_PATH", path)
    episodic.initialize_db(path)
    people_store.initialize_db(path)
    set_audit_logger(AuditLogger(path))
    monkeypatch.setattr(text_retention, "_cleared_on", None)
    monkeypatch.setattr(text_retention, "_slot_copies", lambda: [])
    yield path
    set_audit_logger(None)


@pytest.fixture()
def hold(monkeypatch: pytest.MonkeyPatch) -> None:
    # get_settings is keyed on the environment: this takes effect at once.
    monkeypatch.setenv("CHAT_TURN_TEXT_DAYS", "keep")
    assert get_settings().chat_turn_text_days == "keep"


def _row(db: Path, event_type: str, summary: str, *, at: datetime, session: str | None = "s1",
         details: dict[str, Any] | None = None, full: dict[str, Any] | None = None,
         person: int | None = None, actor: str = "user") -> int:
    conn = sqlite3.connect(db)
    try:
        cur = conn.execute(
            "INSERT INTO audit_log (ts, event_type, session_id, turn_id, actor, summary, details_json,"
            " full_json, private_to_person) VALUES (?, ?, ?, 't1', ?, ?, ?, ?, ?)",
            (
                at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), event_type, session, actor, summary,
                json.dumps(details or {}), json.dumps(full) if full is not None else None, person,
            ),
        )
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def _get(db: Path, row_id: int) -> sqlite3.Row:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM audit_log WHERE id = ?", (row_id,)).fetchone()
    finally:
        conn.close()


def _turn(db: Path, *, at: datetime, session: str = "s1", person: int | None = None) -> dict[str, int]:
    """A turn's three kinds of rows, each carrying MARKER in every place text sits."""
    return {
        "chat_turn": _row(
            db, "chat_turn", f"User: {MARKER} what is our margin", at=at, session=session, person=person,
            details={"direction": "inbound", "msg_len": 40, "is_first_turn": True},
            full={"message": MARKER, "memory_text": MARKER},
        ),
        "tool_invocation": _row(
            db, "tool_invocation", f"mcp:erpnext__get_list input={{'q': '{MARKER}'}}", at=at, session=session,
            person=person, actor="executive",
            details={"tool": "erpnext__get_list", "kind": "mcp", "iteration": 1, "result_preview": MARKER,
                     "query": MARKER, "ok": True},
            full={"input": MARKER, "result": MARKER},
        ),
        "specialist_consult": _row(
            db, "specialist_consult", f"Consulted finance: {MARKER}", at=at, session=session, person=person,
            actor="executive",
            details={"specialist": "finance", "duration_ms": 1200, "context_preview": MARKER},
            full={"query": MARKER, "analysis": MARKER},
        ),
    }


def _has_marker(row: sqlite3.Row) -> bool:
    return any(MARKER in str(row[col] or "") for col in ("summary", "details_json", "full_json"))


# --------------------------------------------------------------------------- #
# The period
# --------------------------------------------------------------------------- #


def test_the_period_clears_every_kind_of_rows_words_and_keeps_the_row(db: Path) -> None:
    ids = _turn(db, at=OLD)
    assert text_retention.clear_old_text(NOW, force=True) == 3
    turn, tool, consult = (_get(db, ids[t]) for t in TEXT_EVENT_TYPES)
    for row in (turn, tool, consult):
        assert not _has_marker(row)
        assert row["full_json"] is None
        assert (row["session_id"], row["turn_id"]) == ("s1", "t1")
        assert json.loads(row["details_json"])["text_cleared"] == "period"
    assert turn["summary"] == "User (text cleared after 90 days)"
    assert json.loads(turn["details_json"]) == {
        "direction": "inbound", "msg_len": 40, "is_first_turn": True, "text_cleared": "period",
    }
    # The tool's name stays first, so a search for it still finds the row.
    assert tool["summary"] == "mcp:erpnext__get_list (text cleared after 90 days)"
    assert json.loads(tool["details_json"]) == {
        "tool": "erpnext__get_list", "kind": "mcp", "iteration": 1, "ok": True, "text_cleared": "period",
    }
    assert consult["summary"] == "Consulted finance (text cleared after 90 days)"
    assert json.loads(consult["details_json"])["specialist"] == "finance"


def test_the_period_leaves_newer_rows_and_other_kinds(db: Path) -> None:
    newer = _turn(db, at=NEW)
    cache = _row(db, "cache_event", "tokens", at=OLD, details={"input_tokens": 10}, full={"raw": MARKER})
    text_retention.clear_old_text(NOW, force=True)
    for row_id in newer.values():
        assert _has_marker(_get(db, row_id))
    assert _has_marker(_get(db, cache))


def test_clearing_twice_changes_nothing_more(db: Path) -> None:
    ids = _turn(db, at=OLD)
    text_retention.clear_old_text(NOW, force=True)
    first = [dict(_get(db, i)) for i in ids.values()]
    assert get_audit_logger_redact(NOW) == 0
    assert [dict(_get(db, i)) for i in ids.values()] == first


def get_audit_logger_redact(now: datetime) -> int:
    return audit_logger.get_audit_logger().redact_text(now - timedelta(days=90), days=90)


def test_a_search_for_an_erpnext_read_still_finds_a_cleared_row(db: Path) -> None:
    from openexecutive.audit.erpnext_reads import session_read_erpnext

    _turn(db, at=OLD)
    text_retention.clear_old_text(NOW, force=True)
    assert session_read_erpnext("s1")


def test_a_cleared_row_text_search_finds_nothing(db: Path) -> None:
    _turn(db, at=OLD)
    text_retention.clear_old_text(NOW, force=True)
    assert audit_logger.get_audit_logger().query(q=MARKER, all_owners=True) == []
    assert audit_logger.get_audit_logger().get(_turn(db, at=NEW)["chat_turn"]).full  # a new one keeps its words


def test_a_run_leaves_a_private_marker_with_counts_only(db: Path) -> None:
    _turn(db, at=OLD)
    text_retention.clear_old_text(NOW, force=True)
    [mark] = audit_logger.get_audit_logger().query(event_type="audit_text_cleared", all_owners=True)
    assert mark.private
    assert mark.details["count"] == 3
    assert mark.details["days"] == 90
    assert mark.details["first_run"] is True
    assert MARKER not in json.dumps(mark.details) + mark.summary


def test_the_first_run_is_found_past_any_number_of_other_markers(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text_retention.clear_old_text(NOW, force=True)
    for _ in range(250):
        text_retention._mark("conversation_deleted", 1)
    vacuums: list[int] = []
    monkeypatch.setattr(AuditLogger, "vacuum", lambda self: vacuums.append(1))
    text_retention.clear_old_text(NOW + timedelta(days=1))
    assert vacuums == []


def test_a_slot_copy_that_fails_is_tried_again_the_next_day(db: Path, tmp_path: Path,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    copy = tmp_path / "state.db"
    copy.write_bytes(b"")
    monkeypatch.setattr(text_retention, "_slot_copies", lambda: [copy])
    calls: list[Path] = []

    def failing(path: Path, now: datetime) -> int:
        calls.append(path)
        if len(calls) == 1:
            raise sqlite3.DatabaseError("file is not a database")
        return 0

    monkeypatch.setattr(text_retention, "clear_file", failing)
    text_retention.clear_old_text(NOW, force=True)
    text_retention.clear_old_text(NOW + timedelta(days=1))
    text_retention.clear_old_text(NOW + timedelta(days=2))
    assert calls == [copy, copy]  # retried once, then done


def test_once_a_day_unless_forced(db: Path) -> None:
    _turn(db, at=OLD)
    assert text_retention.clear_old_text(NOW) == 3
    _turn(db, at=OLD)
    assert text_retention.clear_old_text(NOW + timedelta(hours=2)) == 0
    assert text_retention.clear_old_text(NOW + timedelta(days=1)) == 3


# --------------------------------------------------------------------------- #
# The words leave the file
# --------------------------------------------------------------------------- #


def _file_bytes(db: Path) -> bytes:
    data = db.read_bytes()
    wal = db.with_name(db.name + "-wal")
    return data + (wal.read_bytes() if wal.exists() else b"")


def test_cleared_words_are_gone_from_the_files_bytes(db: Path) -> None:
    _turn(db, at=OLD)
    # A long payload too, so the text sits on overflow pages as well.
    _row(db, "tool_invocation", "skill:x input=1", at=OLD, full={"result": MARKER * 2000})
    assert MARKER.encode() in _file_bytes(db)
    text_retention.clear_old_text(NOW, force=True)
    assert MARKER.encode() not in _file_bytes(db)


def test_a_deleted_conversations_words_are_gone_from_the_files_bytes(db: Path) -> None:
    session_store.create_session("gone", "t", "2026-12-01T00:00:00", db_path=db)
    _turn(db, at=NEW, session="gone")
    audit_logger.get_audit_logger().vacuum()  # nothing left over from writing it
    session_store.delete_session("gone", db_path=db, clear_audit_text=True)
    assert MARKER.encode() not in _file_bytes(db)


def test_text_freed_before_the_upgrade_leaves_the_file_on_the_first_run(db: Path) -> None:
    row_id = _row(db, "answer_check_changes", "changes", at=OLD, full={"changed": MARKER * 50})
    # Cleared the old way, without secure_delete: the bytes stay in free space.
    conn = sqlite3.connect(db)
    conn.execute("UPDATE audit_log SET full_json = NULL WHERE id = ?", (row_id,))
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    assert MARKER.encode() in _file_bytes(db)
    text_retention.clear_old_text(NOW, force=True)
    assert MARKER.encode() not in _file_bytes(db)


# --------------------------------------------------------------------------- #
# A deleted conversation, a removed person
# --------------------------------------------------------------------------- #


def test_deleting_a_conversation_clears_its_words_at_once_and_no_other(db: Path) -> None:
    session_store.create_session("s1", "t", "2026-12-01T00:00:00", db_path=db)
    session_store.create_session("s2", "t", "2026-12-01T00:00:00", db_path=db)
    mine = _turn(db, at=NEW, session="s1")
    other = _turn(db, at=NEW, session="s2")
    session_store.delete_session("s1", db_path=db, clear_audit_text=True)
    for row_id in mine.values():
        row = _get(db, row_id)
        assert not _has_marker(row)
        assert row["summary"].endswith("(text cleared: conversation deleted)")
    for row_id in other.values():
        assert _has_marker(_get(db, row_id))


def test_a_failed_clear_stops_the_delete(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session_store.create_session("s1", "t", "2026-12-01T00:00:00", db_path=db)

    def broken(self: AuditLogger, session_id: str, *, since: datetime) -> int:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(AuditLogger, "redact_session_text", broken)
    with pytest.raises(sqlite3.OperationalError):
        session_store.delete_session("s1", db_path=db, clear_audit_text=True)
    assert session_store.get_session_metadata("s1", db_path=db) is not None


def test_a_clean_up_delete_never_clears(db: Path) -> None:
    # The chat route's clean-up of an id a caller named, and a brief's
    # rollback, delete without an access check: they never clear.
    session_store.create_session("s1", "t", "2026-12-01T00:00:00", db_path=db)
    ids = _turn(db, at=NEW, session="s1")
    session_store.delete_session("s1", db_path=db)
    for row_id in ids.values():
        assert _has_marker(_get(db, row_id))


def test_a_delete_clears_only_what_the_conversation_itself_wrote(db: Path) -> None:
    # The id was used before, by something else, then claimed again.
    earlier = _turn(db, at=datetime(2026, 11, 20, tzinfo=UTC), session="reused")
    session_store.create_session("reused", "t", "2026-12-01T00:00:00+00:00", db_path=db)
    own = _turn(db, at=NEW, session="reused")
    session_store.delete_session("reused", db_path=db, clear_audit_text=True)
    for row_id in earlier.values():
        assert _has_marker(_get(db, row_id))
    for row_id in own.values():
        assert not _has_marker(_get(db, row_id))


def test_a_delete_with_no_row_clears_nothing(db: Path) -> None:
    ids = _turn(db, at=NEW, session="never-stored")
    session_store.delete_session("never-stored", db_path=db, clear_audit_text=True)
    for row_id in ids.values():
        assert _has_marker(_get(db, row_id))


def test_archiving_a_person_clears_their_rows_and_conversations(db: Path) -> None:
    gone = people_store.upsert_person(full_name="Robin Leaver", email="robin@fernway.example")
    stays = people_store.upsert_person(full_name="Sam Stayer", email="sam@fernway.example")
    session_store.create_session("robin-chat", "t", "2026-12-01T00:00:00", caller_person_id=gone, db_path=db)
    in_their_chat = _turn(db, at=NEW, session="robin-chat")
    their_own_elsewhere = _turn(db, at=NEW, session="shared", person=gone)
    someone_else = _turn(db, at=NEW, session="sam-chat", person=stays)
    assert people_store.archive_person(gone)
    for row_id in [*in_their_chat.values(), *their_own_elsewhere.values()]:
        row = _get(db, row_id)
        assert not _has_marker(row)
        assert row["summary"].endswith("(text cleared: person removed)")
    for row_id in someone_else.values():
        assert _has_marker(_get(db, row_id))


def test_suspending_a_person_keeps_their_words_and_restoring_finds_them(db: Path) -> None:
    person = people_store.upsert_person(full_name="Robin Leaver", email="robin@fernway.example")
    ids = _turn(db, at=NEW, person=person)
    people_store.suspend_person(person, by="principal")
    text_retention.clear_old_text(NOW, force=True)
    people_store.restore_person(person)
    for row_id in ids.values():
        assert _has_marker(_get(db, row_id))


def test_the_daily_run_clears_people_archived_before_the_change(db: Path) -> None:
    person = people_store.upsert_person(full_name="Robin Leaver", email="robin@fernway.example")
    ids = _turn(db, at=NEW, person=person)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE people SET archived = 1 WHERE id = ?", (person,))
    conn.commit()
    conn.close()
    text_retention.clear_old_text(NOW, force=True)
    for row_id in ids.values():
        assert not _has_marker(_get(db, row_id))


# --------------------------------------------------------------------------- #
# The legal hold
# --------------------------------------------------------------------------- #


def test_keep_stops_the_period_a_delete_and_an_archive(db: Path, hold: None) -> None:
    person = people_store.upsert_person(full_name="Robin Leaver", email="robin@fernway.example")
    session_store.create_session("s1", "t", "2026-12-01T00:00:00", db_path=db)
    old = _turn(db, at=OLD, session="kept")
    deleted = _turn(db, at=NEW, session="s1")
    archived = _turn(db, at=NEW, session="x", person=person)
    assert text_retention.clear_old_text(NOW, force=True) == 0
    assert session_store.delete_session("s1", db_path=db, clear_audit_text=True)
    people_store.archive_person(person)
    for row_id in [*old.values(), *deleted.values(), *archived.values()]:
        assert _has_marker(_get(db, row_id))
    assert audit_logger.get_audit_logger().query(event_type="audit_text_cleared", all_owners=True) == []


@pytest.mark.parametrize("value", ["keep", "KEEP", " Keep "])
def test_keep_is_a_hold(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAT_TURN_TEXT_DAYS", value)
    assert Settings().chat_turn_text_days == "keep"


@pytest.mark.parametrize("value", ["7", "90", "3650"])
def test_a_number_of_days_is_the_period(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAT_TURN_TEXT_DAYS", value)
    assert Settings().chat_turn_text_days == int(value)


@pytest.mark.parametrize("value", ["0", "6", "3651", "-1", "30d", "forever", "9.5", "true"])
def test_anything_else_stops_the_api_at_boot(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAT_TURN_TEXT_DAYS", value)
    with pytest.raises(ValidationError, match="CHAT_TURN_TEXT_DAYS"):
        Settings()


def test_unset_or_blank_is_90_days_never_keep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CHAT_TURN_TEXT_DAYS", raising=False)
    assert Settings().chat_turn_text_days == 90
    monkeypatch.setenv("CHAT_TURN_TEXT_DAYS", "")
    assert Settings().chat_turn_text_days == 90


def test_the_hold_is_logged_once_at_boot_as_a_boolean(hold: None) -> None:
    # A handler on the logger itself: an earlier test's logging setup may
    # stop it propagating to caplog's root handler.
    records: list[logging.LogRecord] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    state_logger = logging.getLogger(text_retention.STATE_LOGGER)
    handler = _Keep(level=logging.INFO)
    state_logger.addHandler(handler)
    try:
        text_retention.log_hold_at_startup()
    finally:
        state_logger.removeHandler(handler)
    assert [r.getMessage() for r in records] == ["chat_text_hold=true"]


def test_nothing_but_the_environment_sets_the_hold() -> None:
    # Env only: no route, tool or MCP function names the setting, and no code
    # assigns it.
    root = Path(text_retention.__file__).resolve().parents[1]
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(root).as_posix()
        if rel.startswith(("api/routes/", "mcp_server/")) or rel.endswith("_tools.py"):
            assert "chat_turn_text_days" not in text and "CHAT_TURN_TEXT_DAYS" not in text, rel
        assert not re.search(r"chat_turn_text_days\s*=[^=]", text) or rel == "config.py", rel
        assert not re.search(r"environ\[[\"']CHAT_TURN_TEXT_DAYS", text), rel


# --------------------------------------------------------------------------- #
# Client slot copies
# --------------------------------------------------------------------------- #


def _copy_with_old_text(tmp: Path, db: Path) -> Path:
    _turn(db, at=OLD)
    copy = tmp / "slot" / "state.db"
    copy.parent.mkdir()
    conn = sqlite3.connect(db)
    conn.execute("VACUUM INTO ?", (str(copy),))
    conn.close()
    return copy


def test_a_slot_copy_on_disk_is_cleared_on_the_first_run(db: Path, tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    copy = _copy_with_old_text(tmp_path, db)
    assert MARKER.encode() in copy.read_bytes()
    monkeypatch.setattr(text_retention, "_slot_copies", lambda: [copy])
    text_retention.clear_old_text(NOW, force=True)
    assert MARKER.encode() not in copy.read_bytes()


def test_clear_file_honours_keep(db: Path, tmp_path: Path, hold: None) -> None:
    copy = _copy_with_old_text(tmp_path, db)
    assert text_retention.clear_file(copy, NOW) == 0
    assert MARKER.encode() in copy.read_bytes()


def test_a_saved_slot_holds_no_old_words(db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from openexecutive.clients import slots

    _turn(db, at=OLD)
    fresh = _turn(db, at=datetime.now(UTC) - timedelta(days=1), session="fresh")
    company = tmp_path / "company"
    company.mkdir()
    settings = SimpleNamespace(
        company_profile_path=company / "profile.yaml", mcp_servers_config_path=company / "mcp_servers.json",
    )
    slot = tmp_path / "slot-a"
    slot.mkdir()
    slots._save_slot_state(settings, slot)
    saved = sqlite3.connect(slot / "state.db")
    try:
        summaries = [r[0] for r in saved.execute("SELECT summary FROM audit_log WHERE session_id = 's1'")]
        assert summaries and all("text cleared" in s for s in summaries)
        assert saved.execute(
            "SELECT COUNT(*) FROM audit_log WHERE session_id = 'fresh' AND full_json IS NOT NULL"
        ).fetchone()[0] == len(fresh)
    finally:
        saved.close()


# --------------------------------------------------------------------------- #
# Who can set clearing off
# --------------------------------------------------------------------------- #

ALLOWED_CALLERS = {
    "redact_text(": {"audit/text_retention.py"},
    "redact_archived_text(": {"audit/text_retention.py"},
    "redact_session_text(": {"audit/text_retention.py"},
    "redact_person_text(": {"audit/text_retention.py"},
    "clear_old_text(": {"scheduler/runner.py"},
    "clear_session(": {"memory/session_store.py"},
    "clear_person(": {"people/store.py"},
    "clear_file(": {"clients/slots.py", "audit/text_retention.py"},
}


def test_only_the_delete_route_asks_a_delete_to_clear() -> None:
    root = Path(text_retention.__file__).resolve().parents[1]
    callers: dict[str, list[str]] = {}
    for path in root.rglob("*.py"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if "delete_session(" in line and "def delete_session" not in line and "drive_memory" not in line:
                callers.setdefault(path.relative_to(root).as_posix(), []).append(line.strip())
    assert sorted(callers) == ["api/routes/chat.py", "api/routes/sessions.py", "briefing/meeting_press.py"]
    assert all("clear_audit_text=True" in line for line in callers["api/routes/sessions.py"])
    for rel in ("api/routes/chat.py", "briefing/meeting_press.py"):
        assert not any("clear_audit_text" in line for line in callers[rel])


@pytest.mark.parametrize("call", sorted(ALLOWED_CALLERS))
def test_only_these_places_clear_conversation_text(call: str) -> None:
    root = Path(text_retention.__file__).resolve().parents[1]
    callers = set()
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            stripped = line.strip()
            if call in stripped and not stripped.startswith(("def ", "#")) and f"def {call}" not in stripped:
                callers.add(path.relative_to(root).as_posix())
    assert callers == ALLOWED_CALLERS[call]


def test_a_teammate_cant_clear_someone_elses_conversation(db: Path) -> None:
    from openexecutive.api.routes import sessions as sessions_route

    alex = people_store.upsert_person(full_name="Alex", is_principal=True, email="alex@fernway.example")
    sam = people_store.upsert_person(full_name="Sam", email="sam@fernway.example")
    assert sam
    session_store.create_session("alex-chat", "t", "2026-12-01T00:00:00", caller_person_id=alex, db_path=db)
    ids = _turn(db, at=NEW, session="alex-chat")
    app = FastAPI()
    app.include_router(sessions_route.router)
    client = TestClient(app)
    resp = client.delete("/sessions/alex-chat", headers={"x-caller-email": "sam@fernway.example"})
    assert resp.status_code in (403, 404)
    for row_id in ids.values():
        assert _has_marker(_get(db, row_id))
