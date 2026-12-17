"""A demo person's words stay theirs, and who has left stays the principal's.

- A demo person's turn opens no open loop: a loop is owned by someone else
  ("Ask Priya to ..."), shows on /today and the principal's board, and goes
  into the nudge prompt, so it would carry the demo person's words there.
- Archiving a demo person deletes every loop their chats opened, whoever owns
  it (loops opened before the pass skipped demo turns).
- Only the principal lists archived people, on the People route and through
  the ``list_people`` chat tool.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.api.routes import people as people_route
from openexecutive.attunement import open_loops
from openexecutive.memory import episodic
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store

os.environ.setdefault("ANTHROPIC_API_KEY", "sk-test-not-used")

_NOW = datetime.now(UTC).isoformat()


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "test.db"
    monkeypatch.setattr(people_store, "DB_PATH", db)
    monkeypatch.setattr(episodic, "DB_PATH", db)
    episodic.initialize_db(db)
    people_store.initialize_db(db)
    people_registry.invalidate()
    monkeypatch.setattr("openexecutive.audit.log_event", lambda *a, **k: None)
    monkeypatch.setattr("openexecutive.audit.usage.log_model_usage", lambda *a, **k: None)
    yield
    people_registry.invalidate()


def _demo(name: str = "Dana Demo", email: str = "dana@example.com") -> int:
    pid = people_store.upsert_person(full_name=name, email=email, role="Demo user")
    people_store.link_directory(pid, f"kc-{email}")
    assert people_store.set_directory_demo(pid, True)
    return pid


@pytest.fixture
def team() -> SimpleNamespace:
    principal = people_store.upsert_person(
        full_name="Pat Principal", is_principal=True, email="pat@co.example"
    )
    priya = people_store.upsert_person(full_name="Priya Shah", email="priya@co.example")
    return SimpleNamespace(principal=principal, priya=priya, dana=_demo())


def _session(session_id: str, caller_person_id: int) -> None:
    with episodic._get_conn(episodic.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO sessions (session_id, title, created_at, updated_at, caller_person_id)"
            " VALUES (?, 'chat', ?, ?, ?)",
            (session_id, _NOW, _NOW, caller_person_id),
        )


def _loop(owner: int, text: str, session_id: str) -> int:
    loop_id = open_loops.open_loop(
        owner_person_id=owner,
        description=text,
        due_at=datetime.now(UTC) + timedelta(days=3),
        originating_session_id=session_id,
    )
    assert loop_id is not None
    return loop_id


def _loop_ids() -> set[int]:
    with episodic._get_conn(episodic.DB_PATH) as conn:
        return {
            int(r[0]) for r in conn.execute(
                "SELECT id FROM scheduled_actions WHERE kind = ?", (open_loops.OPEN_LOOP_KIND,)
            )
        }


# --------------------------------------------------------------------------- #
# G1: no loop from a demo turn
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("entry", ["stream_chat", "stream_chat_with_committee", "chat"])
@pytest.mark.parametrize("demo", [True, False])
def test_a_demo_turn_runs_no_open_loop_pass(entry: str, demo: bool, tmp_path: Path) -> None:
    from openexecutive.audit import AuditLogger, set_audit_logger
    from openexecutive.orchestrator.executive import Executive
    from openexecutive.orchestrator.session import Session

    from .test_executive_memory_text import PROMPT, _provider

    set_audit_logger(AuditLogger(db_path=tmp_path / "turn.db"))
    passes: list[str] = []

    async def _run() -> None:
        session = Session(session_id=f"t-demo-{entry}-{demo}")
        session.demo_caller = demo
        if entry == "chat":
            await Executive().chat(PROMPT, session, person_id=42, peer_memory_context="")
            return
        async for _ in getattr(Executive(), entry)(PROMPT, session, person_id=42, peer_memory_context=""):
            pass

    with (
        patch("openexecutive.orchestrator.executive.audit_log", new=lambda *a, **k: None),
        patch("openexecutive.orchestrator.executive.get_provider", return_value=_provider()),
        patch("openexecutive.memory.honcho_client.sync_turn", new=lambda *a, **k: None),
        patch(
            "openexecutive.orchestrator.executive._sync_consulted_departments_to_honcho",
            new=lambda *a, **k: None,
        ),
        patch("openexecutive.memory.episodic.schedule_extraction", new=lambda *a, **k: None),
        patch(
            "openexecutive.attunement.open_loops.schedule_open_loop_pass",
            new=lambda text, *a, **k: passes.append(text),
        ),
    ):
        try:
            asyncio.run(_run())
        finally:
            set_audit_logger(None)
    assert passes == ([] if demo else [PROMPT])


async def test_the_pass_opens_nothing_for_a_demo_speaker(
    team: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []

    async def _create(**kwargs: Any) -> Any:
        calls.append(kwargs)
        raise AssertionError("no model call for a demo speaker")

    monkeypatch.setattr(
        "openexecutive.providers.get_provider", lambda model: SimpleNamespace(messages_create=_create)
    )
    counts = await open_loops.run_open_loop_pass(
        "Ask Priya to send me the price list by Friday.", "Noted.", person_id=team.dana, session_id="s-dana"
    )
    assert counts == {"opened": 0, "closed": 0, "dropped": 0}
    assert calls == []
    assert _loop_ids() == set()


# --------------------------------------------------------------------------- #
# G1: archiving a demo person deletes what their chats opened
# --------------------------------------------------------------------------- #


def test_archiving_a_demo_person_deletes_the_loops_their_chats_opened(team: SimpleNamespace) -> None:
    _session("s-dana", team.dana)
    _session("s-pat", team.principal)
    from_dana = _loop(team.priya, "Priya Shah was asked to: send Dana the price list", "s-dana")
    dana_closed = _loop(team.principal, "Pat Principal was asked to: call Dana back", "s-dana")
    open_loops.close_open_loop(dana_closed, reason="done")
    from_pat = _loop(team.priya, "Priya Shah was asked to: send the board pack", "s-pat")

    assert people_store.archive_person(team.dana) is True

    assert _loop_ids() == {from_pat}
    assert from_dana not in _loop_ids()


def test_archiving_someone_not_in_the_demo_keeps_the_loops_their_chats_opened(
    team: SimpleNamespace,
) -> None:
    _session("s-priya", team.priya)
    asked = _loop(team.principal, "Pat Principal was asked to: sign the lease", "s-priya")

    assert people_store.archive_person(team.priya) is True

    assert _loop_ids() == {asked}


def test_deleting_loops_by_session_touches_no_other_kind(team: SimpleNamespace) -> None:
    _session("s-dana", team.dana)
    _loop(team.priya, "Priya Shah was asked to: send Dana the price list", "s-dana")
    other = episodic.insert_scheduled_action(
        run_at=datetime.now(UTC).isoformat(), channel="discord_dm", channel_ref="x",
        intent_text="a reminder", originating_session_id="s-dana",
    )

    assert open_loops.delete_loops_from_sessions(["s-dana"]) == 1
    assert open_loops.delete_loops_from_sessions([]) == 0
    with episodic._get_conn(episodic.DB_PATH) as conn:
        assert [r[0] for r in conn.execute("SELECT id FROM scheduled_actions")] == [other]


# --------------------------------------------------------------------------- #
# G2: archived people are the principal's to list
# --------------------------------------------------------------------------- #


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(people_route.router)
    return TestClient(app)


def test_only_the_principal_lists_archived_people(team: SimpleNamespace, client: TestClient) -> None:
    people_store.archive_person(team.dana)
    as_priya = {"x-caller-email": "priya@co.example"}

    listed = client.get("/people", params={"include_archived": "true"}, headers=as_priya)
    assert listed.status_code == 200
    assert {p["id"] for p in listed.json()} == {team.principal, team.priya}
    assert "dana@example.com" not in listed.text

    as_pat = {"x-caller-email": "pat@co.example"}
    principal_view = client.get("/people", params={"include_archived": "true"}, headers=as_pat).json()
    assert team.dana in {p["id"] for p in principal_view}


def test_the_chat_tool_lists_archived_people_only_on_the_principals_turn(
    team: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openexecutive.orchestrator import people_tools

    people_store.archive_person(team.dana)

    monkeypatch.setattr(people_tools, "contacts_reachable_now", lambda: False)
    out = json.loads(asyncio.run(people_tools.handle_list_people({"include_archived": True})))
    assert team.dana not in {p["person_id"] for p in out["people"]}
    assert "dana@example.com" not in json.dumps(out)

    monkeypatch.setattr(people_tools, "contacts_reachable_now", lambda: True)
    out = json.loads(asyncio.run(people_tools.handle_list_people({"include_archived": True})))
    assert team.dana in {p["person_id"] for p in out["people"]}
