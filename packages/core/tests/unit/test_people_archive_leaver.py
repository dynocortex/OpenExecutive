"""Archiving someone (people.store.archive_person): the principal can't be
archived, on the route, through the Executive's tool or in the store itself,
and a leaver's Act as me credential files go with them."""
from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.api.routes import people as people_route
from openexecutive.delegation import credential_file, gmail, outlook
from openexecutive.memory import episodic
from openexecutive.orchestrator.people_tools import handle_archive_person
from openexecutive.orchestrator.schedule_tools import current_session
from openexecutive.orchestrator.session import Session
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store


@pytest.fixture(autouse=True)
def audited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict]]:
    db = tmp_path / "test.db"
    monkeypatch.setattr(people_store, "DB_PATH", db)
    monkeypatch.setattr(episodic, "DB_PATH", db)
    episodic.initialize_db(db)
    people_store.initialize_db(db)
    people_registry.invalidate()
    rows: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "openexecutive.audit.log_event",
        lambda event_type, summary, **kw: rows.append((event_type, kw.get("details") or {})),
    )
    yield rows
    people_registry.invalidate()


@pytest.fixture(autouse=True)
def creds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "delegation_google"
    folder.mkdir()
    monkeypatch.setattr(gmail, "credentials_dir", lambda: folder)
    return folder


@pytest.fixture
def team() -> SimpleNamespace:
    principal = people_store.upsert_person(full_name="Pat Principal", is_principal=True, email="pat@co.example")
    sara = people_store.upsert_person(full_name="Sara Kim", email="sara@co.example")
    people_store.set_person_emails(sara, ["s.kim@co.example"])
    ben = people_store.upsert_person(full_name="Ben Ortiz", email="ben@co.example")
    return SimpleNamespace(principal=principal, sara=sara, ben=ben)


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(people_route.router)
    return TestClient(app)


def _principal_is(person_id: int) -> None:
    principal = people_store.find_principal_person()
    assert principal is not None and principal.id == person_id and principal.active


# --------------------------------------------------------------------------- #
# The principal
# --------------------------------------------------------------------------- #

def test_the_store_refuses_to_archive_the_principal(team: SimpleNamespace) -> None:
    with pytest.raises(people_store.PrincipalArchiveError):
        people_store.archive_person(team.principal)
    _principal_is(team.principal)
    # Someone else still goes, and a second archive finds no one.
    assert people_store.archive_person(team.sara) is True
    assert people_store.archive_person(team.sara) is False
    assert people_store.archive_person(9999) is False


def test_the_route_refuses_to_archive_the_principal(team: SimpleNamespace, client: TestClient) -> None:
    resp = client.post(f"/people/{team.principal}/archive")
    assert resp.status_code == 422
    assert "can't be archived" in resp.json()["detail"]
    _principal_is(team.principal)
    assert client.post(f"/people/{team.sara}/archive").status_code == 204
    assert people_store.get_person(team.sara).archived  # type: ignore[union-attr]


def test_the_tool_refuses_to_archive_the_principal(team: SimpleNamespace) -> None:
    token = current_session.set(Session(from_web_chat=True, caller_person_id=team.principal))
    try:
        result = json.loads(asyncio.run(handle_archive_person({"person_id": team.principal})))
    finally:
        current_session.reset(token)
    assert result["error"] == "the principal can't be archived"
    assert result["person_id"] == team.principal
    _principal_is(team.principal)


# --------------------------------------------------------------------------- #
# A leaver's mailbox credential
# --------------------------------------------------------------------------- #

def test_archiving_deletes_their_credential_files_only(
    team: SimpleNamespace, creds: Path, audited: list[tuple[str, dict]]
) -> None:
    for address in ("sara@co.example", "s.kim@co.example", "ben@co.example"):
        gmail.credential_path(address).write_text("{}", encoding="utf-8")

    assert people_store.archive_person(team.sara) is True

    assert not gmail.credential_path("sara@co.example").exists()
    assert not gmail.credential_path("s.kim@co.example").exists()
    assert gmail.credential_path("ben@co.example").exists()
    assert ("delegation_credential_deleted", {"person_id": team.sara, "files": 2}) in audited


@pytest.mark.parametrize("writer", ["encrypt", "rotate"])
def test_a_rewrite_in_progress_doesnt_bring_the_file_back(
    team: SimpleNamespace, creds: Path, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    """An archive that lands between a rewrite's read and its write waits for
    it, so the file is gone once both are done."""
    path = gmail.credential_path("sara@co.example")
    data = {"provider": "microsoft", "microsoft": {"refresh_token": "old"}}
    path.write_text(json.dumps(data), encoding="utf-8")
    archiving = threading.Thread(target=people_store.archive_person, args=(team.sara,))
    real_write = credential_file._write_bytes
    reached = threading.Event()
    real_path = gmail.credential_path

    def seen(*a: object, **k: object) -> Path:
        if threading.current_thread() is archiving:
            reached.set()
        return real_path(*a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(gmail, "credential_path", seen)

    def write(target: Path, blob: bytes) -> None:
        # The rewrite has read the file; the archive now gets to its delete.
        archiving.start()
        assert reached.wait(10)
        archiving.join(0.3)
        real_write(target, blob)

    monkeypatch.setattr(credential_file, "_write_bytes", write)
    if writer == "encrypt":
        fernet = Fernet(Fernet.generate_key())
        credential_file._encrypt_if_unchanged(path, path.read_bytes(), data, fernet)
    else:
        outlook._store_rotated("sara@co.example", "old", "new", creds)
    archiving.join(10)
    assert not archiving.is_alive()
    assert not path.exists()


def test_no_credential_file_no_audit_row(team: SimpleNamespace, audited: list[tuple[str, dict]]) -> None:
    assert people_store.archive_person(team.ben) is True
    assert not [t for t, _ in audited if t == "delegation_credential_deleted"]


def test_a_store_of_its_own_leaves_the_credential_folder_alone(tmp_path: Path, creds: Path) -> None:
    other = tmp_path / "other.db"
    episodic.initialize_db(other)
    people_store.initialize_db(other)
    pid = people_store.upsert_person(full_name="Sara Kim", email="sara@co.example", db_path=other)
    gmail.credential_path("sara@co.example").write_text("{}", encoding="utf-8")

    assert people_store.archive_person(pid, db_path=other) is True
    assert gmail.credential_path("sara@co.example").exists()
