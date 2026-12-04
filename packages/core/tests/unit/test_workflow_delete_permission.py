"""A custom workflow is deleted, changed or switched by the person who created
it or the principal.

Ported from upstream OpenExecutive (ForeactLabs/OpenExecutive#843,
Apache-2.0), which covers deleting. Here the same rule also covers changing
(PUT) and switching on or off (activate), because a saved workflow's steps run
as its creator. Running stays shared: a run started by hand is the caller's.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.api.routes.workflows import router as workflows_router
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store
from openexecutive.workflows import approved_targets, dynamic_store

OWNER = "jordan@example.com"
MATE = "sam@example.com"
OTHER = "riley@example.com"


@pytest.fixture()
def team(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    db = tmp_path / "workflow_delete.db"
    for module in (dynamic_store, people_store):
        monkeypatch.setattr(module, "DB_PATH", db)
    from openexecutive.audit import logger as audit_logger

    monkeypatch.setattr(audit_logger, "_default_logger", audit_logger.AuditLogger(db_path=db))
    monkeypatch.delenv("BACKEND_SHARED_SECRET", raising=False)
    people_registry.invalidate()
    people_store.initialize_db(db)
    dynamic_store.initialize_dynamic_workflows_db(db)
    approved_targets.initialize_approved_targets_db(db)
    people_store.upsert_person(
        full_name="Jordan Avery", is_principal=True, email=OWNER, kind="team", db_path=db,
    )
    people_store.upsert_person(full_name="Sam Lee", email=MATE, kind="team", db_path=db)
    people_store.upsert_person(full_name="Riley Cho", email=OTHER, kind="team", db_path=db)
    people_registry.invalidate()
    yield db
    people_registry.invalidate()


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(workflows_router)
    return TestClient(app, client=("203.0.113.5", 50000))


def _as(email: str) -> dict[str, str]:
    return {"x-caller-email": email}


def _definition(name: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": name,
        "title": name.replace("_", " ").title(),
        "input_fields": [{"name": "topic", "label": "Topic", "required": True}],
        "steps": [
            {"kind": "specialist", "id": "research", "title": "Research",
             "specialist": "cso", "goal": "Analyze {topic}."},
            {"kind": "synthesis", "id": "assemble", "title": "Assemble"},
        ],
    }
    base.update(overrides)
    return base


def _make(client: TestClient, name: str, email: str) -> None:
    r = client.post("/workflows/custom", json=_definition(name), headers=_as(email))
    assert r.status_code == 201, r.text


def _flags(client: TestClient, email: str, key: str) -> dict[str, bool]:
    r = client.get("/workflows/custom", headers=_as(email))
    assert r.status_code == 200, r.text
    return {d["name"]: d[key] for d in r.json()["definitions"]}


def _title(client: TestClient, name: str) -> str:
    return str(client.get(f"/workflows/custom/{name}", headers=_as(OWNER)).json()["title"])


def test_creator_deletes_their_own(team: Path) -> None:
    client = _client()
    _make(client, "sams_digest", MATE)
    assert client.delete("/workflows/custom/sams_digest", headers=_as(MATE)).status_code == 200
    assert client.get("/workflows/custom/sams_digest", headers=_as(MATE)).status_code == 404


def test_teammate_cannot_delete_someone_elses(team: Path) -> None:
    client = _client()
    _make(client, "sams_digest", MATE)
    _make(client, "owners_review", OWNER)
    for name in ("sams_digest", "owners_review"):
        r = client.delete(f"/workflows/custom/{name}", headers=_as(OTHER))
        assert r.status_code == 403, r.text
        assert "created this workflow" in r.json()["detail"]
        assert client.get(f"/workflows/custom/{name}", headers=_as(OTHER)).status_code == 200


def test_principal_deletes_any(team: Path) -> None:
    client = _client()
    _make(client, "sams_digest", MATE)
    assert client.delete("/workflows/custom/sams_digest", headers=_as(OWNER)).status_code == 200


def test_no_recorded_creator_is_the_principals(team: Path) -> None:
    client = _client()
    _make(client, "old_one", MATE)
    with sqlite3.connect(team) as conn:
        conn.execute("UPDATE dynamic_workflows SET owner_person_id = NULL WHERE name = 'old_one'")
    assert client.delete("/workflows/custom/old_one", headers=_as(MATE)).status_code == 403
    assert client.delete("/workflows/custom/old_one", headers=_as(OWNER)).status_code == 200


def test_unknown_workflow_is_a_404_for_everyone(team: Path) -> None:
    assert _client().delete("/workflows/custom/nope", headers=_as(OTHER)).status_code == 404


def test_list_says_who_can_delete_and_change(team: Path) -> None:
    client = _client()
    _make(client, "sams_digest", MATE)
    _make(client, "owners_review", OWNER)
    for key in ("can_delete", "can_change"):
        assert _flags(client, MATE, key) == {"sams_digest": True, "owners_review": False}
        assert _flags(client, OTHER, key) == {"sams_digest": False, "owners_review": False}
        assert _flags(client, OWNER, key) == {"sams_digest": True, "owners_review": True}


def test_teammate_cannot_change_someone_elses(team: Path) -> None:
    client = _client()
    _make(client, "sams_digest", MATE)
    r = client.put(
        "/workflows/custom/sams_digest", json=_definition("sams_digest", title="Rewritten"),
        headers=_as(OTHER),
    )
    assert r.status_code == 403, r.text
    assert "created this workflow" in r.json()["detail"]
    assert _title(client, "sams_digest") == "Sams Digest"


def test_creator_and_principal_change_it(team: Path) -> None:
    client = _client()
    _make(client, "sams_digest", MATE)
    for email, title in ((MATE, "By Sam"), (OWNER, "By Jordan")):
        r = client.put(
            "/workflows/custom/sams_digest", json=_definition("sams_digest", title=title),
            headers=_as(email),
        )
        assert r.status_code == 200, r.text
        assert _title(client, "sams_digest") == title


def test_teammate_cannot_switch_someone_elses(team: Path) -> None:
    client = _client()
    _make(client, "sams_digest", MATE)
    before = client.get("/workflows/custom/sams_digest", headers=_as(OWNER)).json()["is_active"]
    for on in (True, False):
        r = client.post(
            "/workflows/custom/sams_digest/activate", json={"is_active": on}, headers=_as(OTHER),
        )
        assert r.status_code == 403, r.text
    after = client.get("/workflows/custom/sams_digest", headers=_as(OWNER)).json()["is_active"]
    assert after == before


def test_creator_switches_their_own(team: Path) -> None:
    client = _client()
    _make(client, "sams_digest", MATE)
    r = client.post(
        "/workflows/custom/sams_digest/activate", json={"is_active": False}, headers=_as(MATE),
    )
    assert r.status_code == 200, r.text
    assert r.json()["is_active"] is False
