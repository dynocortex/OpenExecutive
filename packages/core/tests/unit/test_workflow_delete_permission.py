"""A custom workflow is deleted, changed or switched by the person who created
it or the principal.

Ported from upstream OpenExecutive (ForeactLabs/OpenExecutive#843,
Apache-2.0), which covers deleting. Here the same rule covers every path that
changes one, because a saved workflow's steps run as its creator: DELETE and
PUT /workflows/custom/{name}, POST .../save-edit, POST .../activate, DELETE
.../targets and POST /workflows/designer/edit (here and in
test_workflows_custom_routes.py), and from chat save_workflow replacing a
saved one (test_workflow_authoring_tools.py). Both GETs say who may.
Running stays shared: a run started by hand is the caller's.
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


def test_one_workflow_says_who_can_delete_and_change(team: Path) -> None:
    client = _client()
    _make(client, "sams_digest", MATE)
    for email, allowed in ((MATE, True), (OTHER, False), (OWNER, True)):
        body = client.get("/workflows/custom/sams_digest", headers=_as(email)).json()
        assert (body["can_delete"], body["can_change"]) == (allowed, allowed), email


def test_the_refusal_names_the_account_owner(team: Path) -> None:
    client = _client()
    _make(client, "sams_digest", MATE)
    r = client.delete("/workflows/custom/sams_digest", headers=_as(OTHER))
    assert r.status_code == 403
    assert r.json()["detail"] == (
        "Only the person who created this workflow or the account owner can change or delete it."
    )
    assert "principal" not in r.json()["detail"]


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


def _designer_client() -> TestClient:
    from openexecutive.api.routes.workflow_designer import router as designer_router

    client = _client()
    client.app.include_router(designer_router)  # type: ignore[attr-defined]
    return client


def _staged_edit(client: TestClient, email: str, title: str) -> tuple[str, dict[str, Any]]:
    """Open a designer edit of sams_digest as ``email`` and stand in for the
    model's turn: the session's draft becomes a rewrite titled ``title``."""
    from openexecutive.api.routes import workflow_designer as wd
    from openexecutive.workflows.dynamic_models import DynamicWorkflowDef
    from openexecutive.workflows.dynamic_store import get_definition

    r = client.post("/workflows/designer/edit", json={"name": "sams_digest"}, headers=_as(email))
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    stored = get_definition("sams_digest")
    assert stored is not None
    changed = DynamicWorkflowDef.model_validate({**stored.model_dump(mode="json"), "title": title})
    session = wd._designer_sessions[sid]
    session.draft = wd.WorkflowDraft(definition=changed)
    session.phase = "draft"
    return sid, changed.model_dump(mode="json")


def test_teammate_cannot_open_a_designer_edit_of_someone_elses(team: Path) -> None:
    client = _designer_client()
    _make(client, "sams_digest", MATE)
    r = client.post("/workflows/designer/edit", json={"name": "sams_digest"}, headers=_as(OTHER))
    assert r.status_code == 403, r.text
    assert "created this workflow" in r.json()["detail"]


def test_teammate_cannot_save_a_designer_edit_of_someone_elses(team: Path) -> None:
    client = _designer_client()
    _make(client, "sams_digest", MATE)
    # Even holding a conversation its creator opened.
    sid, reviewed = _staged_edit(client, MATE, "Rewritten by Riley")
    r = client.post(
        "/workflows/custom/sams_digest/save-edit",
        json={"session_id": sid, "definition": reviewed},
        headers=_as(OTHER),
    )
    assert r.status_code == 403, r.text
    assert _title(client, "sams_digest") == "Sams Digest"


def test_the_principal_cant_save_a_designer_edit_a_teammate_opened(team: Path) -> None:
    """The principal may change any workflow, but through a conversation of
    their own: a teammate's session answers them like a missing one."""
    client = _designer_client()
    _make(client, "sams_digest", MATE)
    sid, reviewed = _staged_edit(client, MATE, "Rewritten by Jordan")
    r = client.post(
        "/workflows/custom/sams_digest/save-edit",
        json={"session_id": sid, "definition": reviewed},
        headers=_as(OWNER),
    )
    assert r.status_code == 404, r.text
    assert _title(client, "sams_digest") == "Sams Digest"


def test_creator_saves_their_own_designer_edit(team: Path) -> None:
    client = _designer_client()
    _make(client, "sams_digest", MATE)
    sid, reviewed = _staged_edit(client, MATE, "By Sam, by conversation")
    r = client.post(
        "/workflows/custom/sams_digest/save-edit",
        json={"session_id": sid, "definition": reviewed},
        headers=_as(MATE),
    )
    assert r.status_code == 200, r.text
    assert _title(client, "sams_digest") == "By Sam, by conversation"


def test_teammate_cannot_forget_someone_elses_approved_target(team: Path) -> None:
    client = _client()
    _make(client, "sams_digest", MATE)
    r = client.delete(
        "/workflows/custom/sams_digest/targets", params={"value": "x"}, headers=_as(OTHER),
    )
    assert r.status_code == 403, r.text
    missing = client.delete("/workflows/custom/nope/targets", params={"value": "x"}, headers=_as(MATE))
    assert missing.status_code == 404


def test_chat_replaces_a_workflow_only_for_its_creator_or_the_principal(
    team: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.orchestrator import workflow_authoring_tools as wat

    client = _client()
    _make(client, "sams_digest", MATE)
    ids = {p.email: p.id for p in people_store.list_people(db_path=team)}
    for email, refused in ((OTHER, True), (MATE, False), (OWNER, False)):
        monkeypatch.setattr(wat, "_session_caller_id", lambda e=email: ids[e])
        assert (wat._replace_refusal("sams_digest") is not None) is refused, email
    monkeypatch.setattr(wat, "_session_caller_id", lambda: None)
    assert wat._replace_refusal("sams_digest") == wat.REPLACE_NOT_YOURS


def test_saving_from_chat_straight_away_refuses_someone_elses_workflow(
    team: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import json

    from openexecutive.orchestrator import workflow_authoring_tools as wat

    client = _client()
    _make(client, "sams_digest", MATE)
    ids = {p.email: p.id for p in people_store.list_people(db_path=team)}
    revised = _definition("sams_digest", title="Rewritten from chat")

    def save_as(email: str) -> dict[str, Any]:
        monkeypatch.setattr(wat, "_session_caller_id", lambda: ids[email])
        drafted = json.loads(asyncio.run(wat.handle_draft_workflow({"definition": revised})))
        payload = {"definition": revised, "confirm_token": drafted["confirm_token"], "overwrite": True}
        return dict(json.loads(asyncio.run(wat.handle_save_workflow(payload))))

    # A specialist-only workflow saves with no card: the refusal is the save's own.
    assert save_as(OTHER) == {"error": wat.REPLACE_NOT_YOURS}
    assert _title(client, "sams_digest") == "Sams Digest"
    assert "error" not in save_as(MATE)
    assert _title(client, "sams_digest") == "Rewritten from chat"


def test_a_put_lands_only_on_the_row_it_was_checked_against(
    team: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delete and a colleague's create of the same name while a PUT
    validates: the PUT is a 409, and the colleague's workflow is untouched."""
    from openexecutive.api.routes import workflows as routes

    client = _client()
    _make(client, "shared_name", MATE)
    real = routes.validate_definition_and_tools

    async def swap_then_validate(defn: Any) -> Any:
        # Once, during the PUT; the colleague's create validates for real.
        monkeypatch.setattr(routes, "validate_definition_and_tools", real)
        assert client.delete("/workflows/custom/shared_name", headers=_as(MATE)).status_code == 200
        _make(client, "shared_name", OTHER)
        return await real(defn)

    monkeypatch.setattr(routes, "validate_definition_and_tools", swap_then_validate)
    r = client.put(
        "/workflows/custom/shared_name", json=_definition("shared_name", title="By Sam"),
        headers=_as(MATE),
    )
    assert r.status_code == 409, r.text
    assert _title(client, "shared_name") == "Shared Name"

