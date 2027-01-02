"""scripts/erase-person.py: erasing one demo person, counts only.

- Its copy of the audit clearing (used where the installed code has none) is
  the installed code's, kind for kind and row for row.
- It refuses anyone who isn't on the directory's demo list, and the principal.
- Without --apply it changes nothing; with it, nothing of theirs is left:
  their conversations, rows, alerts, uploads, index entries and audit words
  go, their address leaves the audit log, and their People row is blanked
  with its id kept. Other people's rows and the kept audit kinds stay.
- Every column of the schema that can hold a person's number is in one of its
  lists, and each list does what it says to this person's rows and to nobody
  else's: rows deleted, the number emptied, or the row kept and counted.
- It prints no name and no address.
- A report leaves every file byte for byte (no -wal, -shm or journal made),
  never opens the index's client, and refuses changes left waiting beside the
  database. Both modes refuse while the API runs (it holds the reset lock).
"""
from __future__ import annotations

import ast
import importlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import chromadb
import pytest
from chromadb.config import Settings as ChromaSettings

from openexecutive.audit import kept_text
from openexecutive.audit import logger as audit_logger
from openexecutive.delegation import gmail
from openexecutive.memory import episodic
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store

os.environ.setdefault("ANTHROPIC_API_KEY", "sk-test-not-used")

SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "erase-person.py"
NOW = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
DANA_EMAIL = "dana.erase@demo.example"
DANA_NAME = "Dana Erasewell"


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("erase_person", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Dataclasses look their module up while the class is made.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


erase = _script()


# --------------------------------------------------------------------------- #
# The copy of the clearing is the installed code's
# --------------------------------------------------------------------------- #


def test_the_copy_lists_the_same_kinds() -> None:
    assert erase.KEPT_EVENT_TYPES == kept_text.KEPT_EVENT_TYPES
    assert erase.PERSON_TEXT_EVENT_TYPES == audit_logger.PERSON_TEXT_EVENT_TYPES
    assert erase.SIGN_IN_EVENT_TYPES == audit_logger.SIGN_IN_EVENT_TYPES
    assert erase.person_text_where("?") == audit_logger.person_text_where("?")


SAMPLES: list[tuple[str, str, dict[str, Any]]] = [
    ("chat_turn", "User: please email Dana the offer", {"tokens": 12, "model": "claude-x", "text": "hi"}),
    ("chat_turn", "Executive: done", {"chat_id": 99}),
    ("chat_turn", "Stopped by user after 3s", {}),
    ("tool_invocation", "mcp:erpnext__get_doc: Customer X", {"tool": "mcp:erpnext__get_doc", "args": "X"}),
    ("tool_invocation", "  ", {"tool": "send email!"}),
    ("specialist_consult", "Consulted finance about margins", {"specialist": "finance", "question": "why"}),
    ("integration_inbound", "Inbound from Dana: hello", {"channel": "slack", "choice": "approve", "user_id": 7}),
    ("attunement", "Learned a rule", {"reason": "done", "person_id": 3, "rule": "be brief"}),
    ("chat_review", "Reviewed", {"reason": "a typed word", "outcome": "ok"}),
    ("delegation_inbox_mail", "Mail from x", {"op": "draft", "subject": "Re: offer", "run_id": "r-1"}),
]


@pytest.mark.parametrize(("event_type", "summary", "details"), SAMPLES)
def test_the_copy_clears_a_row_as_the_installed_code_does(
    event_type: str, summary: str, details: dict[str, Any]
) -> None:
    for why in (": person removed", " after 90 days"):
        assert erase.cleared_summary(event_type, summary, details, why) == audit_logger.cleared_summary(
            event_type, summary, details, why
        )
    assert erase.cleared_details(event_type, details, "removed") == audit_logger.cleared_details(
        event_type, details, "removed"
    )


def _audit_db(path: Path) -> sqlite3.Connection:
    audit_logger.AuditLogger(path).initialize_db()
    conn = sqlite3.connect(str(path))
    for i, (event_type, summary, details) in enumerate(SAMPLES * 2):
        conn.execute(
            "INSERT INTO audit_log (ts, event_type, actor, summary, details_json, full_json, session_id,"
            " private_to_person) VALUES (?, ?, 'system', ?, ?, '{\"x\": 1}', ?, ?)",
            (NOW, event_type, summary, json.dumps(details), f"s{i % 3}", 3 if i % 4 == 0 else None),
        )
    conn.execute(
        "INSERT INTO audit_log (ts, event_type, actor, summary, details_json, session_id)"
        " VALUES (?, 'alert_ack', 'system', 'kept words', '{}', 's1')",
        (NOW,),
    )
    conn.commit()
    return conn


def test_the_copy_clears_the_same_rows_the_same_way(tmp_path: Path) -> None:
    results = []
    for clear in (erase.redact_text_rows, audit_logger.redact_text_rows):
        conn = _audit_db(tmp_path / f"{len(results)}.db")
        n = clear(conn, "session_id IN (?, ?)", ("s0", "s1"), why=": person removed", reason="removed")
        n += clear(conn, erase.person_text_where("?"), (3, 3, 3), why=": person removed", reason="removed")
        # A second pass finds nothing left to clear.
        again = clear(conn, "session_id IN (?, ?)", ("s0", "s1"), why=": person removed", reason="removed")
        rows = conn.execute("SELECT summary, details_json, full_json FROM audit_log ORDER BY id").fetchall()
        conn.close()
        results.append((n, again, rows))
    assert results[0] == results[1]
    assert results[0][0] > 0 and results[0][1] == 0


def test_the_installed_clearing_is_used_when_there_is_one() -> None:
    redact, where, whose = erase.clearing()
    assert whose == "installed"
    assert redact is audit_logger.redact_text_rows and where is audit_logger.person_text_where


# --------------------------------------------------------------------------- #
# A run against a database
# --------------------------------------------------------------------------- #


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from openexecutive.knowledge.store import ChromaDBStore

    db = tmp_path / "episodic_memory.db"
    company = tmp_path / "company"
    (company / "docs").mkdir(parents=True)
    chroma = tmp_path / "chroma_db"
    monkeypatch.setattr(people_store, "DB_PATH", db)
    monkeypatch.setattr(episodic, "DB_PATH", db)
    episodic.initialize_db(db)
    people_store.initialize_db(db)
    audit_logger.AuditLogger(db).initialize_db()
    from openexecutive.workflows import persistence

    persistence.initialize_runs_db(db)
    creds = tmp_path / "delegation_google"
    creds.mkdir()
    monkeypatch.setattr(gmail, "credentials_dir", lambda: creds)
    people_registry.invalidate()
    marks: list[dict[str, Any]] = []
    monkeypatch.setattr("openexecutive.audit.log_event", lambda *a, **k: marks.append(k.get("details", {})))
    try:  # Archive's own clearing, where the installed code has it (it would open the default DB).
        from openexecutive.audit import text_retention

        monkeypatch.setattr(text_retention, "clear_person", lambda *a, **k: 0)
    except ImportError:
        pass

    async def no_honcho(person_ids: list[int], session_ids: list[str]) -> dict[str, Any]:
        return {"status": "off"}

    monkeypatch.setattr("openexecutive.memory.honcho_client.forget_people", no_honcho)

    principal = people_store.upsert_person(full_name="Pat Principal", is_principal=True, email="pat@co.example")
    other = people_store.upsert_person(full_name="Priya Shah", email="priya@co.example")
    dana = people_store.upsert_person(full_name=DANA_NAME, email=DANA_EMAIL, role="Demo user")
    people_store.link_directory(dana, "kc-dana")
    assert people_store.set_directory_demo(dana, True)

    conn = sqlite3.connect(str(db))
    for sid, who in (("dana-1", dana), ("dana-2", dana), ("priya-1", other)):
        conn.execute(
            "INSERT INTO sessions (session_id, title, created_at, updated_at, caller_person_id)"
            " VALUES (?, 'chat', ?, ?, ?)", (sid, NOW, NOW, who),
        )
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, content, created_at) VALUES (?, 'user', ?, ?)",
            (sid, f"hello from {sid}" + (f" {DANA_EMAIL}" if who == dana else ""), NOW),
        )
    rows = [
        ("chat_turn", DANA_EMAIL, "User: tell Priya about the offer", "dana-1", None),
        ("tool_invocation", "system", "mcp:erpnext__get_doc: offer", "dana-2", None),
        ("attunement", "system", "Learned how Dana writes", None, None),
        ("auth_login", DANA_EMAIL, f"Signed in: {DANA_EMAIL}", None, None),
        ("alert_ack", "system", "Acknowledged", "dana-1", None),
        ("chat_turn", "priya@co.example", "User: Priya's own words", "priya-1", None),
    ]
    for event_type, actor, summary, sid, private in rows:
        details = {"person_id": dana} if event_type == "attunement" else {"tokens": 3}
        conn.execute(
            "INSERT INTO audit_log (ts, event_type, actor, summary, details_json, full_json, session_id,"
            " private_to_person) VALUES (?, ?, ?, ?, ?, '{\"w\": \"words\"}', ?, ?)",
            (NOW, event_type, actor, summary, json.dumps(details), sid, private),
        )
    conn.execute("CREATE TABLE IF NOT EXISTS person_insights (person_id INTEGER PRIMARY KEY, input_hash TEXT,"
                 " insight_text TEXT, generated_at TEXT)")
    conn.execute("INSERT INTO person_insights VALUES (?, 'h', 'Dana likes short replies', ?)", (dana, NOW))
    conn.execute("CREATE TABLE IF NOT EXISTS alerts (id INTEGER PRIMARY KEY, owner_person_id INTEGER, body TEXT)")
    conn.execute("INSERT INTO alerts (id, owner_person_id, body) VALUES (41, ?, 'Dana draft')", (dana,))
    conn.execute("INSERT INTO alerts (id, owner_person_id, body) VALUES (42, ?, 'Priya draft')", (other,))
    conn.execute("CREATE TABLE IF NOT EXISTS artifact_shares (artifact_id TEXT PRIMARY KEY, share_key TEXT,"
                 " shared_by INTEGER, created_at TEXT)")
    conn.execute("INSERT INTO artifact_shares VALUES ('alert:41', 'k1', ?, ?)", (dana, NOW))
    conn.execute(
        "INSERT INTO workflow_runs (run_id, workflow_name, title, status, inputs, artifact, created_at, updated_at,"
        " owner_person_id) VALUES ('wr-dana', 'w', 'Dana report', 'done', '{}', 'Dana words', ?, ?, ?)",
        (NOW, NOW, dana),
    )
    conn.execute("INSERT INTO artifact_shares VALUES ('run:wr-dana', 'k2', ?, ?)", (dana, NOW))
    conn.execute("CREATE TABLE IF NOT EXISTS document_records (filename TEXT PRIMARY KEY, uploaded_by INTEGER)")
    conn.execute("INSERT INTO document_records VALUES ('dana-notes.md', ?)", (dana,))
    conn.execute("INSERT INTO document_records VALUES ('company-plan.md', ?)", (principal,))
    conn.commit()
    conn.close()
    (company / "docs" / "dana-notes.md").write_text("Dana's notes")
    (company / "docs" / "company-plan.md").write_text("the plan")
    folder = company / "conversation_files" / __import__("hashlib").sha256(b"dana-1").hexdigest()[:32]
    folder.mkdir(parents=True)
    (folder / "a.txt").write_text("attached")
    # An open loop Priya owns, opened in Dana's chat: it holds Dana's words.
    from datetime import timedelta

    from openexecutive.attunement import open_loops

    assert open_loops.open_loop(
        owner_person_id=other, description="Dana asked Priya for the offer",
        due_at=datetime.now(UTC) + timedelta(days=3), originating_session_id="dana-1",
    ) is not None

    # A real index on disk: the report reads its SQLite file, --apply deletes through the client.
    client = chromadb.PersistentClient(path=str(chroma), settings=ChromaSettings(anonymized_telemetry=False))
    for name, entries in {
        ChromaDBStore.RESEARCH_COLLECTION: {
            "r1": {"owner_person_id": dana, "artifact_id": "alert:41"},
            "r2": {"owner_person_id": other, "artifact_id": "alert:42"},
            # Keyed by the run only: found through the run's row.
            "r3": {"artifact_id": "run:wr-dana"},
            # Another person whose id is Dana's written as text: not Dana's.
            "r4": {"owner_person_id": str(dana)},
        },
        ChromaDBStore.COMPANY_COLLECTION: {"c1": {"filename": "dana-notes.md"}, "c2": {"filename": "company-plan.md"}},
    }.items():
        client.get_or_create_collection(name, embedding_function=None).add(
            ids=list(entries), embeddings=[[0.1, 0.2, 0.3]] * len(entries),
            documents=["words"] * len(entries), metadatas=list(entries.values()),
        )
    # The reset lock's file, as a running API leaves it.
    (company / erase.LOCK_NAME).touch()
    paths = erase.Paths(db=db, company=company, chroma=chroma)
    monkeypatch.setattr(erase.Paths, "from_settings", classmethod(lambda cls: paths))
    monkeypatch.setattr(erase, "_store", lambda p: SimpleNamespace(_client=client))
    yield SimpleNamespace(
        db=db, company=company, client=client, dana=dana, other=other, principal=principal,
        marks=marks, tmp=tmp_path,
    )
    people_registry.invalidate()


def _ids(world: SimpleNamespace, collection: str) -> set[str]:
    return set(world.client.get_collection(collection).get(include=[])["ids"])


def _rows(db: Path, sql: str, *params: Any) -> list[Any]:
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_it_refuses_anyone_but_a_demo_person(world: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    for pid in (world.principal, world.other, 999):
        assert erase.main(["--person-id", str(pid)]) == 2
        assert "Refused" in capsys.readouterr().out


def test_a_report_changes_nothing_and_names_no_one(world: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    before = world.db.read_bytes()
    assert erase.main(["--person-id", str(world.dana)]) == 0
    out = capsys.readouterr().out
    assert world.db.read_bytes() == before
    for secret in (DANA_EMAIL, DANA_NAME, "Dana"):
        assert secret not in out
    report = json.loads(out[: out.rindex("}") + 1])["before"]
    assert report["tables"]["sessions"] == 2
    assert report["tables"]["alerts"] == 1 and report["tables"]["person_insights"] == 1
    assert report["index"] == {"company_docs": 1, "recent_research": 2}
    assert report["audit"]["audit_rows_with_words"] >= 3
    # --apply without its two flags changes nothing either.
    assert erase.main(["--person-id", str(world.dana), "--apply"]) == 2
    assert world.db.read_bytes() == before


def test_an_erasure_leaves_nothing_of_theirs(world: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    backup = world.tmp / "backup"
    code = erase.main(["--person-id", str(world.dana), "--apply", "--identity-user-removed", "--backup-dir", str(backup)])
    out = capsys.readouterr().out
    for secret in (DANA_EMAIL, DANA_NAME, "Dana"):
        assert secret not in out
    assert code == 0, out
    assert (backup / "episodic_memory.db").exists()
    db, dana = world.db, world.dana

    # Their conversations and rows are gone; Priya's stay.
    assert _rows(db, "SELECT session_id FROM sessions") == [("priya-1",)]
    assert _rows(db, "SELECT session_id FROM chat_messages") == [("priya-1",)]
    assert _rows(db, "SELECT id FROM alerts") == [(42,)]
    assert _rows(db, "SELECT COUNT(*) FROM artifact_shares") == [(0,)]
    assert _rows(db, "SELECT COUNT(*) FROM person_insights") == [(0,)]
    assert _rows(db, "SELECT filename FROM document_records") == [("company-plan.md",)]
    assert _rows(db, "SELECT COUNT(*) FROM scheduled_actions WHERE kind = 'open_loop'") == [(0,)]
    assert sorted(p.name for p in (world.company / "docs").iterdir()) == ["company-plan.md"]
    assert not any((world.company / "conversation_files").iterdir())
    assert _ids(world, "recent_research") == {"r2", "r4"}
    assert _rows(db, "SELECT COUNT(*) FROM workflow_runs") == [(0,)]
    assert _ids(world, "company_docs") == {"c2"}

    # Their People row: archived and blank, its id kept.
    assert _rows(db, "SELECT full_name, email, archived, directory_subject FROM people WHERE id = ?", dana) == [
        (f"Deleted person {dana}", None, 1, None)
    ]

    # The audit log: their words cleared with the daily clearing's marker,
    # their address replaced; the kept kind and Priya's row as they were.
    audit = _rows(db, "SELECT event_type, actor, summary, details_json, full_json, session_id FROM audit_log")
    for event_type, actor, summary, details, full, sid in audit:
        assert DANA_EMAIL not in f"{actor} {summary} {details}"
        if sid == "priya-1":
            assert summary == "User: Priya's own words" and full is not None
        elif event_type == "alert_ack":
            assert summary == "Acknowledged"
        elif event_type != "auth_login":
            assert json.loads(details)["text_cleared"] == "removed" and full is None
    assert ("auth_login", f"person:{dana}") in {(r[0], r[1]) for r in audit}
    assert world.marks and world.marks[-1]["reason"] == "person_removed"

    # Nothing in the database holds their address or name any more.
    assert erase.text_hits(db, [DANA_EMAIL, DANA_NAME]) == {}


def test_a_run_stopped_part_way_is_picked_up_by_the_next(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Stopped after the index and files went, before any row did.
    real = erase.clear_and_delete_rows

    def stop(*a: Any, **k: Any) -> Any:
        raise OSError("killed")

    monkeypatch.setattr(erase, "clear_and_delete_rows", stop)
    args = ["--person-id", str(world.dana), "--apply", "--identity-user-removed", "--backup-dir"]
    assert erase.main([*args, str(world.tmp / "b1")]) == 3
    assert "Stopped part-way (OSError)" in capsys.readouterr().out
    assert _ids(world, "recent_research") == {"r2", "r4"}
    assert _rows(world.db, "SELECT COUNT(*) FROM sessions WHERE caller_person_id = ?", world.dana) == [(2,)]
    monkeypatch.setattr(erase, "clear_and_delete_rows", real)
    assert erase.main([*args, str(world.tmp / "b2")]) == 0, capsys.readouterr().out
    assert _rows(world.db, "SELECT session_id FROM sessions") == [("priya-1",)]
    assert erase.text_hits(world.db, [DANA_EMAIL, DANA_NAME]) == {}


def test_a_shared_address_keeps_the_other_accounts_rows(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    # Dana's address, re-registered by a new account made after her rows.
    later = "2999-01-01T00:00:00.000000Z"
    conn = sqlite3.connect(str(world.db))
    conn.execute(
        "INSERT INTO people (full_name, email, created_at, updated_at) VALUES ('New Account', ?, ?, ?)",
        (DANA_EMAIL, "2998-01-01T00:00:00+00:00", "2998-01-01T00:00:00+00:00"),
    )
    conn.execute(
        "INSERT INTO audit_log (ts, event_type, actor, summary, details_json) VALUES (?, 'auth_login', ?, ?, '{}')",
        (later, DANA_EMAIL, f"Signed in: {DANA_EMAIL}"),
    )
    conn.commit()
    theirs = conn.execute("SELECT * FROM audit_log WHERE ts = ?", (later,)).fetchall()
    conn.close()
    code = erase.main([
        "--person-id", str(world.dana), "--apply", "--identity-user-removed", "--backup-dir", str(world.tmp / "b"),
    ])
    out = capsys.readouterr().out
    assert DANA_EMAIL not in out
    assert code == 0, out
    assert '"shared_address_rows_kept": 1' in out
    # The new account's sign-in is byte for byte as it was; Dana's own was replaced.
    assert _rows(world.db, "SELECT * FROM audit_log WHERE ts = ?", later) == theirs
    assert _rows(world.db, "SELECT actor FROM audit_log WHERE event_type = 'auth_login' AND ts != ?", later) == [
        (f"person:{world.dana}",)
    ]


# --------------------------------------------------------------------------- #
# Their Act as me credential files
# --------------------------------------------------------------------------- #


def _credentials(*addresses: str) -> list[Path]:
    paths = [gmail.credential_path(a) for a in addresses]
    for path in paths:
        path.write_text("{}", encoding="utf-8")
    return paths


def _apply(world: SimpleNamespace, folder: str = "b") -> int:
    return erase.main([
        "--person-id", str(world.dana), "--apply", "--identity-user-removed", "--backup-dir", str(world.tmp / folder),
    ])


def test_their_credential_files_go_and_no_one_elses(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    people_store.set_person_emails(world.dana, ["d.erase@demo.example"])
    own, alias, priyas = _credentials(DANA_EMAIL, "d.erase@demo.example", "priya@co.example")
    assert erase.main(["--person-id", str(world.dana)]) == 0
    assert '"credential_files": 2' in capsys.readouterr().out
    assert own.exists() and alias.exists()

    code = _apply(world)
    out = capsys.readouterr().out
    assert code == 0, out
    assert '"credential_files_deleted": 2' in out and '"credential_files": 0' in out
    assert not own.exists() and not alias.exists()
    assert priyas.exists()


def test_someone_archived_already_has_their_credential_file_deleted(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    assert people_store.archive_person(world.dana, db_path=world.db)
    (own,) = _credentials(DANA_EMAIL)
    assert people_store.archive_person(world.dana) is False  # Nothing left for an archive to do.
    assert own.exists()
    code = _apply(world)
    assert code == 0, capsys.readouterr().out
    assert not own.exists()


def test_a_file_under_an_address_an_archive_dropped_is_counted_and_kept(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    people_store.set_person_emails(world.dana, ["d.erase@demo.example"])
    own, alias, _priyas = _credentials(DANA_EMAIL, "d.erase@demo.example", "priya@co.example")
    assert people_store.archive_person(world.dana, db_path=world.db)
    code = _apply(world)
    out = capsys.readouterr().out
    assert code == 0, out
    assert "1 Act as me credential file(s) are under no address on the People list" in out
    assert "d.erase@demo.example" not in out
    assert not own.exists() and alias.exists()


def test_a_credential_file_that_cant_be_deleted_stops_the_run_and_is_picked_up(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (own,) = _credentials(DANA_EMAIL)
    real = Path.unlink

    def refuse(self: Path, missing_ok: bool = False) -> None:
        if self == own:
            raise PermissionError("busy")
        real(self, missing_ok=missing_ok)

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", refuse)
        assert _apply(world, "b1") == 3
    assert "Stopped part-way (PermissionError)" in capsys.readouterr().out
    # Their address is still on the row, so the next run finds the file.
    assert _rows(world.db, "SELECT email FROM people WHERE id = ?", world.dana) == [(DANA_EMAIL,)]
    assert _apply(world, "b2") == 0, capsys.readouterr().out
    assert not own.exists()


def test_a_credential_file_under_a_shared_address_is_kept_and_counted(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = sqlite3.connect(str(world.db))
    conn.execute(
        "INSERT INTO people (full_name, email, created_at, updated_at) VALUES ('New Account', ?, ?, ?)",
        (DANA_EMAIL, "2998-01-01T00:00:00+00:00", "2998-01-01T00:00:00+00:00"),
    )
    conn.commit()
    conn.close()
    (shared,) = _credentials(DANA_EMAIL)
    code = _apply(world)
    out = capsys.readouterr().out
    assert code == 0, out
    assert DANA_EMAIL not in out
    assert "1 Act as me credential file(s) are under an address someone else" in out
    assert shared.exists()


# --------------------------------------------------------------------------- #
# A report reads at rest; both modes refuse while the API runs
# --------------------------------------------------------------------------- #


def _files(root: Path) -> dict[str, str]:
    """Every file under ``root``, by path, with a digest of its bytes."""
    import hashlib

    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*")) if p.is_file()
    }


def _no_client(paths: Any) -> Any:
    raise AssertionError("a report opened the index's client")


def test_the_lock_is_the_demo_resets() -> None:
    from openexecutive.cli import demo_reset

    assert erase.LOCK_NAME == demo_reset.LOCK_NAME


def test_a_report_leaves_every_file_byte_for_byte(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(erase, "_store", _no_client)
    assert not Path(f"{world.db}-wal").exists() and not Path(f"{world.db}-shm").exists()
    before = _files(world.tmp)
    assert erase.main(["--person-id", str(world.dana)]) == 0
    out = capsys.readouterr().out
    report = json.loads(out[: out.rindex("}") + 1])["before"]
    assert report["index"] == {"company_docs": 1, "recent_research": 2}
    assert report["text_hits_db"]
    # The database, the index's files and the company folder: the same files
    # (no -wal, -shm or journal made), each byte for byte.
    assert _files(world.tmp) == before


def test_a_report_refuses_changes_waiting_beside_the_database(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # As a process killed mid-run leaves it: -wal and -shm holding changes.
    writer = sqlite3.connect(str(world.db))
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("UPDATE people SET role = 'changed' WHERE id = ?", (world.dana,))
    writer.commit()
    kept = world.tmp / "kept"
    kept.mkdir()
    for suffix in ("-wal", "-shm"):
        shutil.copy(f"{world.db}{suffix}", kept / suffix)
    writer.close()
    for suffix in ("-wal", "-shm"):
        shutil.copy(kept / suffix, f"{world.db}{suffix}")
    shutil.rmtree(kept)
    assert Path(f"{world.db}-wal").stat().st_size > 0

    monkeypatch.setattr(erase, "_store", _no_client)
    before = _files(world.tmp)
    assert erase.main(["--person-id", str(world.dana)]) == 2
    out = capsys.readouterr().out
    assert "Refused: episodic_memory.db has changes not yet written into it (episodic_memory.db-wal)" in out
    assert DANA_EMAIL not in out
    assert _files(world.tmp) == before


def test_both_modes_refuse_while_the_api_runs(world: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    fcntl = pytest.importorskip("fcntl")
    # As a running API holds it: shared, from its start to its stop.
    api = (world.company / erase.LOCK_NAME).open("a")
    fcntl.flock(api, fcntl.LOCK_SH)
    try:
        before = _files(world.tmp)
        assert erase.main(["--person-id", str(world.dana)]) == 2
        assert "Refused: the API (or a demo reset) is running: stop it first" in capsys.readouterr().out
        args = ["--person-id", str(world.dana), "--apply", "--identity-user-removed", "--backup-dir"]
        assert erase.main([*args, str(world.tmp / "b")]) == 2
        assert "running" in capsys.readouterr().out
        assert not (world.tmp / "b").exists()
        assert _files(world.tmp) == before
    finally:
        api.close()
    # Stopped: the report runs.
    assert erase.main(["--person-id", str(world.dana)]) == 0


def test_a_missing_lock_file_is_refused_and_nothing_made(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("fcntl")
    # The API never ran with this folder, or the path is wrong.
    (world.company / erase.LOCK_NAME).unlink()
    before = _files(world.tmp)
    assert erase.main(["--person-id", str(world.dana)]) == 2
    assert f"Refused: {erase.LOCK_NAME} isn't in the company folder" in capsys.readouterr().out
    args = ["--person-id", str(world.dana), "--apply", "--identity-user-removed", "--backup-dir"]
    assert erase.main([*args, str(world.tmp / "b")]) == 2
    assert _files(world.tmp) == before and not (world.tmp / "b").exists()


def test_without_a_file_lock_it_refuses_unless_told(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "fcntl", None)  # as where there is none: the import fails
    assert erase.main(["--person-id", str(world.dana)]) == 2
    assert "add --no-lock" in capsys.readouterr().out
    assert erase.main(["--person-id", str(world.dana), "--no-lock"]) == 0


def test_a_report_refuses_index_writes_not_yet_applied(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A write queued for the research collection that its segment never
    # applied, as an API stopped between the two leaves it.
    conn = sqlite3.connect(str(world.tmp / "chroma_db" / "chroma.sqlite3"))
    (collection,) = conn.execute("SELECT id FROM collections WHERE name = 'recent_research'").fetchone()
    (last,) = conn.execute("SELECT MAX(seq_id) FROM embeddings_queue").fetchone()
    conn.execute(
        "INSERT INTO embeddings_queue (seq_id, operation, topic, id, vector, encoding, metadata)"
        " VALUES (?, 0, ?, 'r9', NULL, NULL, ?)",
        (last + 1, f"persistent://default/default/{collection}", json.dumps({"owner_person_id": world.dana})),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(erase, "_store", _no_client)
    before = _files(world.tmp)
    assert erase.main(["--person-id", str(world.dana)]) == 2
    assert "Refused: the search index has writes not yet applied" in capsys.readouterr().out
    assert _files(world.tmp) == before


# --------------------------------------------------------------------------- #
# Every column that can hold a person's number
# --------------------------------------------------------------------------- #

CORE = Path(__file__).resolve().parents[2] / "openexecutive"
_DDL = re.compile(r"CREATE\s+TABLE|ADD\s+COLUMN", re.IGNORECASE)
# What a column holding a person is called here. A new name for one goes in.
_PERSON_COLUMN = re.compile(
    r"^(person|owner|approver|assignee|reviewer|recipient|sender|speaker|requester|creator|author|user|reader)(_id)?$"
    r"|_person(_id)?$|_(by|by_id|user_id|reader_id)$|^assigned_to(_id)?$"
)
_CHAT_COLUMN = re.compile(r"(session|conversation|chat)(_id|_key)?$")
# Modules whose tables take their shape from code a scan can't read (a loop of
# ALTERs, a template): each one's tables are made by running it instead.
_RUN_TO_MAKE: dict[str, str] = {
    "memory.episodic": "initialize_db",
    "people.store": "initialize_db",
    "departments.store": "initialize_db",
    "alerts.store": "initialize_db",
    "monitoring.store": "initialize_db",
    "agents.overrides": "initialize_overrides_db",
    "integrations.erpnext_promises": "initialize_db",
    "memory.chat_review": "_connect",
    "memory.facts": "ensure_ready",
    "memory.workspace_settings": "init_workspace_settings_db",
    "people.contact_changes": "_conn",
    "orchestrator.take_the_lead": "_connect",
    "watch.settings": "connect",
    "workflows.persistence": "initialize_runs_db",
}

# How many statements the scan can't read in each of those: one more may be a
# table or a column its function doesn't make.
_UNREAD: dict[str, int] = {
    "agents.overrides": 1, "alerts.store": 2, "departments.store": 2, "integrations.erpnext_promises": 1,
    "memory.chat_review": 1, "memory.episodic": 5, "memory.facts": 1, "memory.workspace_settings": 1,
    "monitoring.store": 1, "orchestrator.take_the_lead": 2, "people.contact_changes": 1, "people.store": 1,
    "watch.settings": 5, "workflows.persistence": 1,
}

# Columns that hold a conversation and are in no list: why.
NOT_BY_CHAT: dict[tuple[str, str], str] = {
    ("alert_approvals", "session_id"): "the chat of whoever approved, found by approved_by_person_id",
    ("audit_log", "session_id"): "cleared, not deleted (_audit_where)",
    ("decision_instances", "originating_session_id"): "theirs by approver; others' under KEPT_FROM_CHATS",
    ("departments", "telegram_chat_id"): "the department's group",
    ("history_excluded", "conversation_key"): "found by person_id",
    ("history_notes", "conversation_key"): "found by person_id",
    ("people", "telegram_chat_id"): "emptied with the People row",
    ("scheduled_actions", "originating_session_id"): "_from_their_chats",
    ("sessions", "session_id"): "found by caller_person_id",
    ("telegram_chats", "chat_id"): "_by_handle",
}

# Columns named like a person that hold none: why.
NOT_A_PERSON: dict[tuple[str, str], str] = {
    ("delegation_drafts", "replaced_by"): "the id of another draft",
    ("delegation_mail_read", "sender"): "the address a mail came from, on a row found by person_id",
    ("delegation_mail_watches", "sender"): "the address to watch for, on a row found by person_id",
    ("erpnext_promises", "closed_by"): "a word for what closed it",
    ("erpnext_promises", "replaced_by"): "the id of another promise",
    ("executive_control", "paused_by"): "an address, which text_hits looks for",
    ("facts", "superseded_by"): "the id of another fact",
    ("people", "discord_user_id"): "a chat handle, emptied with the People row",
    ("people", "slack_user_id"): "a chat handle, emptied with the People row",
    ("people", "suspended_by"): "a word, emptied with the People row",
    ("session_drive_files", "found_by"): "a word for how the file was found",
    ("take_the_lead_log", "prompted_by"): "a sentence, emptied with to_person_id",
}


def _ddl() -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Every CREATE TABLE and ADD COLUMN in the package, its f-string names
    filled in from the module: (module, statement), and those that can't be."""
    found: list[tuple[str, str]] = []
    unread: list[tuple[str, str]] = []
    for path in sorted(CORE.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if not _DDL.search(source):
            continue
        name = ".".join(path.relative_to(CORE).with_suffix("").parts)
        space = vars(importlib.import_module(f"openexecutive.{name}"))
        tree = ast.parse(source)
        parts = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in ast.walk(n) if v is not n}
        docs = {
            id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and n.body and isinstance(n.body[0], ast.Expr)
        }
        for node in ast.walk(tree):
            if id(node) in parts or id(node) in docs:
                continue
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                text = node.value
            elif isinstance(node, ast.JoinedStr):
                text = ""
                for part in node.values:
                    if isinstance(part, ast.Constant):
                        text += str(part.value)
                        continue
                    assert isinstance(part, ast.FormattedValue)
                    try:
                        text += str(eval(compile(ast.Expression(part.value), name, "eval"), dict(space)))
                    except Exception:
                        text += "{" + ast.unparse(part.value) + "}"
            else:
                continue
            for statement in re.sub(r"--[^\n]*", "", text).split(";"):
                statement = statement.strip()
                if _DDL.search(statement):
                    (unread if re.search(r"\{[A-Za-z_]", statement) else found).append((name, statement))
    return found, unread


def _make_schema(db: Path) -> Counter[str]:
    """Every table the package can make, in ``db``. Returns how many
    statements the scan couldn't read or run, by module."""
    for name, function in _RUN_TO_MAKE.items():
        made = getattr(importlib.import_module(f"openexecutive.{name}"), function)(db)
        if isinstance(made, sqlite3.Connection):
            made.commit()
            made.close()
        elif hasattr(made, "__enter__"):
            with made:
                pass
    found, unread = _ddl()
    odd = Counter(name for name, _ in unread)
    conn = sqlite3.connect(str(db))
    try:
        def columns(table: str) -> dict[str, str]:
            return {r[1]: r[2] for r in conn.execute(f'PRAGMA table_info("{table}")')}

        for name, statement in sorted(found, key=lambda f: "CREATE" not in f[1].upper()):
            try:
                alone = sqlite3.connect(":memory:")
                if statement.upper().startswith("CREATE"):
                    alone.execute(statement)
                    (table,) = alone.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchone()
                    if table.endswith("_new") and columns(table.removesuffix("_new")):
                        continue  # a migration's copy, renamed at once
                    if not columns(table):
                        conn.execute(statement)
                        continue
                    wanted = {r[1]: r[2] for r in alone.execute(f'PRAGMA table_info("{table}")')}
                else:
                    match = re.match(r'ALTER\s+TABLE\s+"?(\w+)"?\s+ADD\s+COLUMN\s+"?(\w+)"?\s*(\w*)', statement, re.I)
                    assert match is not None
                    table, wanted = match[1], {match[2]: match[3]}
                for column, kind in wanted.items():
                    if column not in columns(table):
                        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {kind}')
            except (sqlite3.Error, AssertionError):
                odd[name] += 1
        conn.commit()
    finally:
        conn.close()
    return odd


@pytest.fixture(scope="module")
def schema(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    """A database with every table the package can make, empty."""
    db = tmp_path_factory.mktemp("schema") / "episodic_memory.db"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(people_store, "DB_PATH", db)
        patch.setattr(episodic, "DB_PATH", db)
        patch.setattr("openexecutive.audit.log_event", lambda *a, **k: None)
        audit_logger.AuditLogger(db).initialize_db()
        odd = _make_schema(db)
    conn = sqlite3.connect(str(db))
    try:
        tables = {
            t: {r[1]: r for r in conn.execute(f'PRAGMA table_info("{t}")')}
            for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
        }
    finally:
        conn.close()
    return SimpleNamespace(db=db, tables=tables, odd=odd)


def _listed() -> set[tuple[str, str]]:
    return {(c.table, c.name) for c in (*erase.own_columns(), *erase.HELD, *erase.BLANKED, *erase.KEPT)}


def test_every_column_that_can_hold_a_person_is_listed(schema: SimpleNamespace) -> None:
    unknown = set(schema.odd) - set(_RUN_TO_MAKE)
    assert not unknown, f"{sorted(unknown)} make tables this test can't read: add each to _RUN_TO_MAKE"
    assert dict(schema.odd) == _UNREAD, (
        "a statement this test can't read was added or removed: check that the module's function in _RUN_TO_MAKE "
        "makes what it does, then set its number in _UNREAD"
    )
    named = {(t, c) for t, columns in schema.tables.items() for c in columns if _PERSON_COLUMN.search(c)}
    missing = sorted(named - _listed() - set(NOT_A_PERSON))
    assert not missing, (
        f"{missing} can hold a person's number. Add each to scripts/erase-person.py (THEIRS: their rows, deleted; "
        "BLANKED: someone else's row, number emptied; KEPT: kept, with the reason), or to NOT_A_PERSON here."
    )


def test_every_column_that_holds_a_conversation_is_listed(schema: SimpleNamespace) -> None:
    from openexecutive.cli import demo_reset

    listed = {*demo_reset.SESSION_STATE, *((t, c) for t, c, which in erase.HANGING if which == "sessions")}
    named = {(t, c) for t, columns in schema.tables.items() for c in columns if _CHAT_COLUMN.search(c)}
    assert named == listed | set(NOT_BY_CHAT), (
        "a column that holds a conversation's id: add it to HANGING in scripts/erase-person.py, "
        "or to NOT_BY_CHAT here with the reason"
    )
    assert not listed & set(NOT_BY_CHAT)


def test_no_list_names_a_column_twice_or_one_that_is_gone(schema: SimpleNamespace) -> None:
    for column in (*erase.THEIRS, *erase.HELD, *erase.BLANKED, *erase.KEPT):
        have = schema.tables.get(column.table, {})
        assert column.name in have, column
        assert column.only is None or column.only[0] in have, column
    for table, name, which in erase.HANGING:
        assert name in schema.tables.get(table, {}), (table, name)
        assert which in {*erase.Holdings.__dataclass_fields__, "artifact_ids"}
    for column, texts in erase.BLANKED.items():
        assert set(texts) <= set(schema.tables[column.table]), column
    for key in NOT_A_PERSON:
        assert key[1] in schema.tables.get(key[0], {}), key
    whole = [{(c.table, c.name) for c in group if c.only is None and not c.value} for group in (
        erase.own_columns(), erase.HELD, erase.BLANKED, erase.KEPT, [erase.Column(*k) for k in NOT_A_PERSON],
    )]
    assert sum(len(w) for w in whole) == len(set().union(*whole))


def _seed(conn: sqlite3.Connection, schema: SimpleNamespace, table: str, values: dict[str, Any], n: int) -> int:
    """One row of ``table``: ``values``, and something in every column that needs it."""
    row = dict(values)
    for name, (_, _, kind, needed, default, key) in schema.tables[table].items():
        if name in row or not (needed or key) or (default is not None and not key):
            continue
        if key and kind.upper() == "INTEGER" and sum(1 for c in schema.tables[table].values() if c[5]) == 1:
            continue  # numbers itself
        row[name] = 9000 + n if kind.upper() in {"INTEGER", "REAL"} else f"seed-{n}"
    names = ", ".join(f'"{c}"' for c in row)
    cursor = conn.execute(f'INSERT INTO "{table}" ({names}) VALUES ({",".join("?" * len(row))})', list(row.values()))
    return int(cursor.lastrowid or 0)


def test_each_list_does_what_it_says_and_to_no_one_else(schema: SimpleNamespace, tmp_path: Path) -> None:
    """One row of theirs and one of someone else's for every listed column."""
    db = tmp_path / "episodic_memory.db"
    shutil.copy(schema.db, db)
    dana, priya = 7, 8
    every = [*erase.own_columns(), *erase.HELD, *erase.BLANKED, *erase.KEPT]
    rows: dict[Any, dict[int, int]] = {}
    conn = sqlite3.connect(str(db))
    # A table of one row (``CHECK (id = 1)``) holds theirs alone.
    alone = {t for (t, sql) in conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'")
             if re.search(r"CHECK\s*\(\s*id\s*=\s*1\s*\)", sql)}
    n = 0
    for column in every:
        for who in (dana, priya):
            n += 1
            if column.table in alone and who == priya:
                continue
            values: dict[str, Any] = {column.name: column.value.format(id=who).replace("*", "x") if column.value else who}
            if column.only is not None:
                values[column.only[0]] = column.only[1][0]
            values |= {t: "words" for t in erase.BLANKED.get(column, ())}
            if column == erase.CARDS:  # only a decided card is kept
                values["status"] = "rejected"
            rows.setdefault(column, {})[who] = _seed(conn, schema, column.table, values, n)
    conn.commit()
    conn.close()

    paths = erase.Paths(db=db, company=tmp_path, chroma=tmp_path / "none")
    person = erase.Person(id=dana)
    conn = sqlite3.connect(str(db))
    held = erase.holdings(conn, person)
    before = erase.table_counts(conn, person, held)
    conn.close()
    for column in every:
        if column not in erase.KEPT:
            name = f"{column.table}.{column.name}" if column in erase.BLANKED else column.table
            assert before.get(name), column
    done = erase.clear_and_delete_rows(paths, person, held)

    conn = sqlite3.connect(str(db))
    try:
        # The address goes with the People row, in the archive step.
        assert erase.table_counts(conn, person, held) == {"person_emails": 1}
        assert erase.kept_counts(conn, person, held) == Counter(f"{c.table}.{c.name}" for c in erase.KEPT)
        for column, seeded in rows.items():
            if column.table in alone:
                continue
            def row(who: int, column: Any = column, seeded: Any = seeded) -> Any:
                names = ", ".join(f'"{c}"' for c in (column.name, *erase.BLANKED.get(column, ())))
                return conn.execute(
                    f'SELECT {names} FROM "{column.table}" WHERE rowid = ?', (seeded[who],)
                ).fetchone()

            theirs, others = row(dana), row(priya)
            assert others is not None and others[0] is not None, f"someone else's row changed: {column}"
            if column in erase.BLANKED:
                assert theirs is not None and theirs[0] is None and not any(theirs[1:]), column
                assert all(others[1:])
            elif column in erase.KEPT:
                assert theirs is not None and theirs[0] == (column.value.format(id=dana).replace("*", "x") or dana), column
            elif column.table != "person_emails":  # goes with the People row, in the archive step
                assert theirs is None, column
    finally:
        conn.close()
    assert set(done["emptied"]) == {f"{c.table}.{c.name}" for c in erase.BLANKED}


def test_rows_that_hang_off_theirs_go_and_a_row_left_behind_is_counted(
    schema: SimpleNamespace, tmp_path: Path
) -> None:
    db = tmp_path / "episodic_memory.db"
    shutil.copy(schema.db, db)
    conn = sqlite3.connect(str(db))
    mine: dict[str, Any] = {}
    others: dict[str, Any] = {}
    for n, (who, ids) in enumerate(((7, mine), (8, others))):
        ids["alerts"] = _seed(conn, schema, "alerts", {"owner_person_id": who}, 10 + n)
        ids["decisions"] = _seed(conn, schema, "decision_instances", {"approver_person_id": who}, 20 + n)
        ids["roster_requests"] = _seed(conn, schema, "roster_requests", {"resolved_person_id": who}, 30 + n)
        ids["workflows"] = f"wf-{who}"
        ids["sessions"], ids["artifact_ids"] = f"chat-{who}", f"alert:{ids['alerts']}"
        _seed(conn, schema, "sessions", {"session_id": ids["sessions"], "caller_person_id": who}, 40 + n)
        _seed(conn, schema, "dynamic_workflows", {"name": f"wf-{who}", "owner_person_id": who}, 50 + n)
        _seed(conn, schema, "scheduled_actions", {
            "kind": "dynamic_workflow", "channel_ref": f"wf-{who}", "assigned_to_person_id": 9,
        }, 60 + n)
        for i, (table, name, which) in enumerate(erase.HANGING):
            _seed(conn, schema, table, {name: ids[which]}, 100 + 2 * i + n)
    conn.commit()
    person = erase.Person(id=7)
    held = erase.holdings(conn, person)
    conn.close()
    erase.clear_and_delete_rows(erase.Paths(db=db, company=tmp_path, chroma=tmp_path / "none"), person, held)
    conn = sqlite3.connect(str(db))
    try:
        for table, name, which in erase.HANGING:
            left = [r[0] for r in conn.execute(f'SELECT "{name}" FROM "{table}"')]
            assert left.count(mine[which]) == 0 and left.count(others[which]) == 1, table
        assert [r[0] for r in conn.execute("SELECT channel_ref FROM scheduled_actions")] == ["wf-8"]
        # One that stayed behind is found, though the card it hung off is gone.
        _seed(conn, schema, "delegation_card_files", {"decision_id": mine["decisions"]}, 999)
        assert erase.table_counts(conn, person, held) == {"delegation_card_files": 1}
    finally:
        conn.close()


def test_their_erp_files_go_and_a_link_in_the_store_is_not_followed(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    store = world.company / "erp_files"
    kept = world.tmp / "elsewhere"
    conn = sqlite3.connect(str(world.db))
    conn.execute("CREATE TABLE erp_files (id TEXT PRIMARY KEY, owner_person_id INTEGER NOT NULL)")
    for name, who in (("a" * 32, world.dana), ("b" * 32, world.dana), ("c" * 32, world.other)):
        conn.execute("INSERT INTO erp_files VALUES (?, ?)", (name, who))
    # A name that isn't a file id is never made into a path.
    conn.execute("INSERT INTO erp_files VALUES ('../docs', ?)", (world.dana,))
    conn.commit()
    conn.close()
    for folder in (store / ("a" * 32), store / ("c" * 32), kept):
        folder.mkdir(parents=True)
        (folder / "data").write_text("figures")
    try:
        (store / ("b" * 32)).symlink_to(kept, target_is_directory=True)
    except OSError:
        pytest.skip("no links here")
    assert _apply(world) == 0, capsys.readouterr().out
    assert '"erp_file_folders_deleted": 2' in capsys.readouterr().out
    assert [p.name for p in store.iterdir()] == ["c" * 32]
    assert (kept / "data").exists() and (world.company / "docs" / "company-plan.md").exists()
    assert _rows(world.db, "SELECT id FROM erp_files") == [("c" * 32,)]


def test_a_kept_row_is_named_and_their_tag_alone_goes(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    _kept_rows_and_a_tag(world, capsys, archived_first=False)


# Two tests, not one with a parameter: pytest would give both the same folder
# name, and the index client keeps a path it has opened for the whole run.
def test_someone_archived_before_leaves_no_more_behind(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    _kept_rows_and_a_tag(world, capsys, archived_first=True)


def _kept_rows_and_a_tag(world: SimpleNamespace, capsys: pytest.CaptureFixture[str], *, archived_first: bool) -> None:
    conn = sqlite3.connect(str(world.db))
    conn.execute("ALTER TABLE document_records ADD COLUMN erp_name TEXT")
    conn.execute("ALTER TABLE document_records ADD COLUMN tagged_by INTEGER")
    conn.execute("UPDATE document_records SET erp_name = 'SO-1', tagged_by = ? WHERE filename = 'company-plan.md'",
                 (world.dana,))
    conn.execute("CREATE TABLE contact_notes (person_id INTEGER PRIMARY KEY, note TEXT)")
    conn.execute("INSERT INTO contact_notes VALUES (?, 'words')", (world.dana,))
    conn.execute(
        "INSERT INTO chat_messages (session_id, role, content, created_at, sender_person_id)"
        " VALUES ('priya-1', 'user', 'a word in a shared chat', ?, ?)", (NOW, world.dana),
    )
    conn.execute(
        "INSERT INTO audit_log (ts, event_type, actor, summary, details_json, private_to_person)"
        " VALUES (?, 'chat_turn', 'system', 'User: words', '{}', ?)", (NOW, world.dana),
    )
    conn.commit()
    conn.close()
    if archived_first:
        assert people_store.archive_person(world.dana, db_path=world.db)
    assert _apply(world) == 0, capsys.readouterr().out
    out = capsys.readouterr().out
    assert "Nothing of theirs is left in the database or the index, except the rows listed as kept." in out
    assert "Kept: 1 row(s) with their number in chat_messages.sender_person_id" in out
    assert "Kept: 1 row(s) with their number in audit_log.private_to_person" in out
    assert _rows(world.db, "SELECT filename, erp_name, tagged_by FROM document_records") == [
        ("company-plan.md", "SO-1", None)
    ]
    assert _rows(world.db, "SELECT COUNT(*) FROM contact_notes") == [(0,)]
    (private,) = _rows(world.db, "SELECT summary FROM audit_log WHERE private_to_person = ?", world.dana)
    assert "words" not in private[0]


def test_a_key_with_their_number_is_matched_to_its_end(schema: SimpleNamespace, tmp_path: Path) -> None:
    db = tmp_path / "episodic_memory.db"
    shutil.copy(schema.db, db)
    conn = sqlite3.connect(str(db))
    keys = [k for who in (7, 77) for k in (
        f"act_as_me|person:{who}|style|a@example.com", f"take_the_lead|message|person:{who}",
        f"take_the_lead|assign|person:{who}", f"take_the_lead|book|people:{who}",
        f"take_the_lead|book|people:{who},9", f"take_the_lead|book|people:5,{who}",
        f"take_the_lead|book|people:5,{who},9",
    )]
    for n, key in enumerate(keys):
        for table in ("take_the_lead_allowed", "take_the_lead_dismissed"):
            words = {"label": "Message Dana", "example": "Dana, hi"} if table == "take_the_lead_allowed" else {}
            _seed(conn, schema, table, {"key": key, **words}, n)
    for n, who in enumerate((7, 77)):
        _seed(conn, schema, "briefing_narrative", {"scope": f"person:{who}"}, n)
        _seed(conn, schema, "audit_log", {"actor": f"person:{who}", "summary": f"Sent by person:{who}, done"}, n)
    conn.commit()
    person = erase.Person(id=7)
    held = erase.holdings(conn, person)
    assert erase.mention_counts(conn, person)["take_the_lead_allowed.key"] == 3
    conn.close()
    erase.clear_and_delete_rows(erase.Paths(db=db, company=tmp_path, chroma=tmp_path / "none"), person, held)
    conn = sqlite3.connect(str(db))
    try:
        for table in ("take_the_lead_allowed", "take_the_lead_dismissed"):
            # What goes out as them is theirs; what the account owner lets
            # be sent to them is the owner's, and stays without their name.
            assert [r[0] for r in conn.execute(f"SELECT key FROM {table} ORDER BY rowid")] == keys[1:]
        assert conn.execute("SELECT label, example FROM take_the_lead_allowed ORDER BY id").fetchall() == [
            ("Message Deleted person 7", ""), ("Assign things to Deleted person 7", ""),
            ("Book meetings with Deleted person 7", ""),
            *[("Book meetings with Deleted person 7 and others", "")] * 3,
            *[("Message Dana", "Dana, hi")] * 7,
        ]
        assert erase.kept_counts(conn, person, held) == {"take_the_lead_allowed.key": 6, "take_the_lead_dismissed.key": 6}
        assert conn.execute("SELECT scope FROM briefing_narrative").fetchall() == [("person:77",)]
        assert erase.mention_counts(conn, person) == {
            "audit_log.actor": 1, "audit_log.summary": 1,
            "take_the_lead_allowed.key": 2, "take_the_lead_dismissed.key": 2,
        }
    finally:
        conn.close()


def test_what_only_their_conversation_ties_to_them_goes_or_is_counted(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rows that name the conversation and not the person."""
    conn = sqlite3.connect(str(world.db))
    for chat in ("dana-1", "priya-1"):
        for made_by, status in ((None, "done"), (world.other, "pending")):
            conn.execute(
                "INSERT INTO scheduled_actions (created_at, run_at, channel, channel_ref, intent_text, kind, status,"
                " originating_session_id, created_by_person_id) VALUES (?, ?, 'slack', 'U1', 'words', 'ad_hoc', ?, ?, ?)",
                (NOW, NOW, status, chat, made_by),
            )
        conn.execute("INSERT INTO decisions (timestamp, domain, summary, rationale, outcome, tags, session_id)"
                     " VALUES (?, 'd', 'words', '', '', '[]', ?)", (NOW, chat))
        conn.execute("INSERT INTO advice_given (timestamp, domain, query_summary, advice_summary, session_id)"
                     " VALUES (?, 'd', 'words', 'words', ?)", (NOW, chat))
        conn.execute("INSERT INTO outbound_context (created_at, channel, channel_ref, outbound_text,"
                     " originating_session_id) VALUES (?, 'slack', 'U1', 'words', ?)", (NOW, chat))
    conn.execute("INSERT INTO outbound_context (created_at, channel, channel_ref, outbound_text)"
                 " VALUES (?, 'slack', 'U1', 'words')", (NOW,))
    conn.execute("ALTER TABLE alerts ADD COLUMN topic_tags TEXT")
    cards = [(chat, who) for chat in ("dana-1", "priya-1") for who in (world.other, None)] + [("priya-1", world.dana)]
    for n, (chat, approver) in enumerate(cards, start=1):
        conn.execute(
            "INSERT INTO decision_instances (id, decision_class, created_at, originating_session_id,"
            " proposed_payload_json, approver_person_id) VALUES (?, 'meeting_scheduling', ?, ?, ?, ?)",
            (n, NOW, chat, json.dumps({"title": "words", "attendee_person_ids": [world.other, world.dana]}), approver),
        )
        conn.execute("INSERT INTO alerts (id, owner_person_id, body, topic_tags) VALUES (?, NULL, 'words', ?)",
                     (100 + n, json.dumps(["needs_decision", f"decision_instance:{n}"])))
    conn.commit()
    conn.close()
    assert _apply(world) == 0, capsys.readouterr().out
    out = capsys.readouterr().out
    left = "SELECT originating_session_id, created_by_person_id FROM scheduled_actions ORDER BY id"
    assert _rows(world.db, left) == [("dana-1", world.other), ("priya-1", None), ("priya-1", world.other)]
    for table in ("decisions", "advice_given"):
        assert _rows(world.db, f"SELECT session_id FROM {table}") == [("priya-1",)]
    assert _rows(world.db, "SELECT originating_session_id FROM outbound_context") == [("priya-1",), (None,)]
    assert _rows(world.db, "SELECT id FROM decision_instances") == [(1,), (2,), (3,), (4,)]
    assert "Kept: 2 row(s) by decision_instances.originating_session_id" in out
    assert "Kept: 1 row(s) by scheduled_actions.originating_session_id" in out
    assert "Kept: 3 row(s) by alerts.topic_tags" in out  # the two kept cards', and the deleted one's
    assert '"decision_instances.proposed_payload_json": 4' in out  # their number in the invite's list
    assert "1 message(s) sent to someone don't say from which conversation" in out
    assert "except the rows listed as kept." in out


@pytest.mark.parametrize("text", ["", "no", "[1, 2]", '{"person_id": 77}', '{"note": 7}', '{"person_id": true}'])
def test_a_json_text_without_their_number_is_no_mention(text: str) -> None:
    assert not erase._json_names(text, 7)
    assert not erase._json_names(text, 1)


def test_their_chat_handles_go_and_are_looked_for(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    from openexecutive.integrations import telegram_chats
    from openexecutive.people import roster_requests

    conn = sqlite3.connect(str(world.db))
    conn.executescript(telegram_chats._DDL + roster_requests._DDL)
    conn.execute("UPDATE people SET telegram_chat_id = '700100200', slack_user_id = 'U0DANA77' WHERE id = ?", (world.dana,))
    for chat in ("700100200", "700100201"):
        conn.execute("INSERT INTO telegram_chats VALUES (?, 'private', 'D', 'd', ?, ?)", (chat, NOW, NOW))
        conn.execute("INSERT INTO roster_ack_log (channel, channel_ref, sent_at) VALUES ('telegram', ?, ?)", (chat, NOW))
    conn.execute("INSERT INTO roster_ack_log (channel, channel_ref, sent_at) VALUES ('slack', 'U0DANA77', ?)", (NOW,))
    conn.commit()
    conn.close()
    assert _apply(world) == 0, capsys.readouterr().out
    assert _rows(world.db, "SELECT chat_id FROM telegram_chats") == [("700100201",)]
    assert _rows(world.db, "SELECT channel_ref FROM roster_ack_log") == [("700100201",)]
    out = capsys.readouterr().out
    assert "700100200" not in out and "U0DANA77" not in out


def test_a_handle_left_in_another_row_is_reported(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = sqlite3.connect(str(world.db))
    conn.execute("UPDATE people SET slack_user_id = 'U0DANA77' WHERE id = ?", (world.dana,))
    conn.execute("INSERT INTO scheduled_actions (created_at, run_at, channel, channel_ref, intent_text)"
                 " VALUES (?, ?, 'slack', 'U0DANA77', 'words')", (NOW, NOW))
    conn.commit()
    conn.close()
    assert _apply(world) == 1
    out = capsys.readouterr().out
    assert '"scheduled_actions": 1' in out and "Something is left" in out and "U0DANA77" not in out


def test_saved_client_copies_are_searched_and_not_changed(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    slots = world.company / "_client_slots"
    for name in ("acme", "birch", "cedar"):
        (slots / name).mkdir(parents=True)
    shutil.copy(world.db, slots / "acme" / "state.db")
    sqlite3.connect(str(slots / "birch" / "state.db")).close()
    (slots / "cedar" / "state.db").write_bytes(b"not a database, but long enough to be read as one" * 30)
    before = _files(slots)
    assert _apply(world) == 1
    out = capsys.readouterr().out
    assert '"with_their_text": 1' in out and '"unread": 1' in out
    assert "3 saved client database(s) are in _client_slots" in out and "Something is left" in out
    assert "They were searched for the address" in out and "NOT searched" not in out
    assert _files(slots) == before

    # A second run has nothing to search for, and says so; the one that can't be read still counts.
    assert _apply(world, "b2") == 1
    out = capsys.readouterr().out
    assert '"unread": 1' in out and '"with_their_text": 1' not in out
    assert "They were NOT searched" in out and "They were searched" not in out
    (slots / "cedar" / "state.db").unlink()
    assert _apply(world, "b3") == 0
    assert "2 saved client database(s)" in (out := capsys.readouterr().out) and "They were NOT searched" in out


def _report(out: str) -> dict[str, Any]:
    """The first report a run prints: what was there before."""
    return json.JSONDecoder().raw_decode(out)[0]["before"]


def test_a_second_run_does_not_search_for_the_name_the_first_one_gave(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = sqlite3.connect(str(world.db))
    # Another erased person, whose number starts with this one's.
    conn.execute(
        "INSERT INTO people (id, full_name, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (world.dana * 10 + 1, f"Deleted person {world.dana}1", NOW, NOW),
    )
    conn.commit()
    conn.close()
    assert _apply(world, "b1") == 0, capsys.readouterr().out
    first = capsys.readouterr().out
    assert "was blank already" not in first and "Nothing of theirs is left" in first

    assert erase.main(["--person-id", str(world.dana)]) == 0
    out = capsys.readouterr().out
    assert _report(out)["text_hits_db"] == {} and "was blank already" in out
    assert _apply(world, "b2") == 0
    out = capsys.readouterr().out
    # It doesn't claim what it can't know.
    assert "was blank already" in out and "were not searched for" in out
    assert "Nothing of theirs is left" not in out and "Something is left" not in out

    conn = sqlite3.connect(str(world.db))
    try:
        assert erase.load_person(conn, world.dana).needles == []
        # An address given to the blank row since is still looked for.
        conn.execute("UPDATE people SET email = ? WHERE id = ?", (DANA_EMAIL, world.dana))
        assert erase.load_person(conn, world.dana).needles == [DANA_EMAIL]
        # Only this person's own blank name is left out.
        conn.execute("UPDATE people SET full_name = ? WHERE id = ?", (f"Deleted person {world.dana}1", world.dana))
        assert not erase.load_person(conn, world.dana).blanked
    finally:
        conn.close()


def test_what_an_archive_gave_the_account_owner_is_named_by_its_audit_row(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = sqlite3.connect(str(world.db))
    rows = []
    for who, owned in ((world.dana, ["dana_weekly", "stock"]), (world.dana * 10 + 1, ["other"])):
        rows.append(conn.execute(
            "INSERT INTO audit_log (ts, event_type, actor, summary, details_json)"
            " VALUES (?, 'workflows_passed_to_principal', 'system', 'moved', ?)",
            (NOW, json.dumps({"person_id": who, "owned": owned, "recipient_only": ["sales"]})),
        ).lastrowid)
    conn.commit()
    conn.close()
    assert erase.main(["--person-id", str(world.dana)]) == 0
    out = capsys.readouterr().out
    assert _report(out)["passed_workflows"] == {"owned": 2, "recipient_only": 1, "audit_rows": [rows[0]]}
    assert f"Audit row(s) {rows[0]} name them" in out and "dana_weekly" not in out
    # The last line of a run doesn't say that nothing is left, first time or second.
    for folder, start, blank in (
        ("b1", "Nothing of theirs is left", False), ("b2", "Nothing found by their number is left", True),
    ):
        assert _apply(world, folder) == 0
        out = capsys.readouterr().out
        assert json.JSONDecoder().raw_decode(out)[0]["already_blank"] is blank
        last = out.strip().splitlines()[-1]
        assert last.startswith(start) and ", except the workflows counted above that went to the account owner" in last


def test_without_that_audit_row_it_says_it_cannot_tell(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    assert erase.main(["--person-id", str(world.dana)]) == 0
    assert "doesn't prove that none did" in capsys.readouterr().out


def test_the_home_notices_of_an_archive_lose_their_name(schema: SimpleNamespace, tmp_path: Path) -> None:
    from openexecutive.people import leaver_cards
    from openexecutive.workflows import leaver

    db = tmp_path / "episodic_memory.db"
    shutil.copy(schema.db, db)
    conn = sqlite3.connect(str(db))
    sources = (leaver.SOURCE, leaver_cards.SOURCE, "other")
    for n, (who, source) in enumerate((w, s) for w in (7, 77) for s in sources):
        _seed(conn, schema, "alerts", {
            "source": source, "external_id": f"person:{who}", "headline": "Dana has left", "body": "Dana's",
        }, n)
    conn.commit()
    person = erase.Person(id=7)
    held = erase.holdings(conn, person)
    conn.close()
    erase.clear_and_delete_rows(erase.Paths(db=db, company=tmp_path, chroma=tmp_path / "none"), person, held)
    assert _rows(db, "SELECT headline, body FROM alerts ORDER BY rowid") == [
        ("Workflows of Deleted person 7 are now yours", ""),
        ("Cards waiting on Deleted person 7 passed to you", ""),
        *[("Dana has left", "Dana's")] * 4,
    ]


def test_a_decided_card_keeps_its_row_without_its_words_and_an_undecided_one_goes(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = sqlite3.connect(str(world.db))
    cards = [
        # (approver, status, resolver)
        (world.dana, "approved_unchanged", world.dana), (world.dana, "rejected", world.dana),
        (world.dana, "failed", None), (world.dana, "auto_no_response", world.dana),
        # Passed on when they were archived, then dismissed by someone else.
        (world.dana, "rejected", world.other),
        (world.dana, "proposed", None), (world.dana, "auto_no_response", None),
        (world.dana, "closed_externally", None),
        (world.other, "rejected", world.other), (world.other, "proposed", None),
    ]
    for n, (approver, status, resolver) in enumerate(cards, start=1):
        conn.execute(
            "INSERT INTO decision_instances (id, decision_class, created_at, originating_session_id,"
            " proposed_payload_json, idempotency_key, approver_person_id, status, resolved_at, resolver_person_id,"
            " final_payload_json, external_event_id, reversal_reason)"
            " VALUES (?, 'erpnext_draft', ?, 'priya-1', ?, ?, ?, ?, ?, ?, ?, 'MAT-1', 'words')",
            (n, NOW, json.dumps({"body": "words"}), f"key-words-{n}", approver, status, NOW, resolver,
             json.dumps({"body": "words"})),
        )
    conn.commit()
    conn.close()
    assert erase.main(["--person-id", str(world.dana)]) == 0
    out = capsys.readouterr().out
    before = _report(out)["tables"]
    assert (before["decision_instances"], before["decision_instances.words"]) == (3, 5)
    assert _report(out)["decided_cards"] == [
        {"id": n, "kind": "erpnext_draft", "status": status} for n, (_a, status, _r) in enumerate(cards[:5], start=1)
    ]

    for folder in ("b1", "b2"):  # a second run finds nothing more to do
        assert _apply(world, folder) == 0, capsys.readouterr().out
        assert "Kept: 5 row(s) with their number in decision_instances.approver_person_id" in capsys.readouterr().out
        kept = _rows(
            world.db, "SELECT id, status, resolved_at, resolver_person_id, external_event_id, proposed_payload_json"
            " FROM decision_instances WHERE approver_person_id = ? ORDER BY id", world.dana,
        )
        assert kept == [
            (n, status, NOW, resolver, "MAT-1", '{"private": true}')
            for n, (_a, status, resolver) in enumerate(cards[:5], start=1)
        ]
        assert _rows(
            world.db, "SELECT COUNT(*) FROM decision_instances WHERE approver_person_id = ? AND (final_payload_json"
            " IS NOT NULL OR reversal_reason IS NOT NULL OR idempotency_key IS NOT NULL OR originating_session_id"
            " IS NOT NULL)", world.dana,
        ) == [(0,)]
    # Someone else's cards are as they were.
    assert _rows(
        world.db, "SELECT id, final_payload_json, idempotency_key FROM decision_instances"
        " WHERE approver_person_id = ? ORDER BY id", world.other,
    ) == [(n, '{"body": "words"}', f"key-words-{n}") for n in (9, 10)]


def test_an_approval_that_stopped_half_way_never_waits_again(
    world: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its words say whether it was tried; without them it must not reopen."""
    from openexecutive.memory import decision_ledger

    conn = sqlite3.connect(str(world.db))
    conn.executemany(
        "INSERT INTO decision_instances (id, decision_class, created_at, proposed_payload_json, approver_person_id,"
        " status, resolver_person_id) VALUES (?, 'erpnext_draft', ?, '{\"tried\": true}', ?, 'executing', ?)",
        [(1, NOW, world.dana, world.dana), (2, NOW, world.other, world.other)],
    )
    conn.commit()
    conn.close()
    # Whether it was made can't be known here, so a person is told to look.
    look = "Approval(s) stopped half way, by card number: 1. "
    assert erase.main(["--person-id", str(world.dana)]) == 0
    assert look in capsys.readouterr().out
    assert _apply(world) == 0
    assert look in capsys.readouterr().out
    (status, resolved, payload), others = _rows(
        world.db, "SELECT status, resolved_at, proposed_payload_json FROM decision_instances ORDER BY id",
    )
    assert (status, payload) == ("failed", '{"private": true}') and resolved
    # Someone else's approval under way is left to finish.
    assert others == ("executing", None, '{"tried": true}')
    assert not decision_ledger.release_claim(1, db_path=world.db)
    assert _apply(world, "b2") == 0  # closed by now, so there is nothing to look for
    assert "stopped half way" not in capsys.readouterr().out


def test_the_decided_statuses_are_the_ledgers() -> None:
    from openexecutive.memory import decision_ledger

    every = {v for k, v in vars(decision_ledger).items() if k.startswith("STATUS_")}
    assert every - set(erase.DECIDED_STATUSES) == {"proposed", "auto_no_response", "closed_externally"}
