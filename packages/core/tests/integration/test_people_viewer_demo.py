"""GET /people/me says who the demo gate classes as a demo person
(``is_demo``), so the UI offers them no Share: their chats are never
shared (``PUT /sessions/{id}/shares`` answers 403, test_demo_chat_shares).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from openexecutive.api import demo_gate

from .principal_gate_support import app_client, call, make_roster

DEMO_ONLY = {"principal": False, "operator": False, "teammate": False, "demo": True,
             "stranger": False, "unsigned": False}


@pytest.mark.parametrize("who", sorted(DEMO_ONLY))
def test_only_the_demo_person_is_classed_as_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    make_roster(tmp_path, monkeypatch)
    client = app_client(monkeypatch, signed=True)
    r = call(client, True, who, "GET", "/people/me")
    assert r.status_code == 200, r.text
    assert r.json()["is_demo"] is DEMO_ONLY[who]


def test_a_roster_that_cant_be_read_offers_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_roster(tmp_path, monkeypatch)
    client = app_client(monkeypatch, signed=True)

    def unreadable(_email: str) -> None:
        raise RuntimeError("roster unreadable")

    monkeypatch.setattr(demo_gate, "_person", unreadable)
    assert call(client, True, "teammate", "GET", "/people/me").json()["is_demo"] is True
    # A caller naming no one is never looked up.
    assert call(client, True, "operator", "GET", "/people/me").json()["is_demo"] is False


def test_a_demo_person_still_cant_share_their_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hiding Share leaves the server's refusal as it is."""
    from datetime import UTC, datetime

    from openexecutive.memory import session_store

    ids = make_roster(tmp_path, monkeypatch)
    session_store.create_session(
        "dana-chat", "Dana's chat", datetime.now(UTC).isoformat(), caller_person_id=ids["demo"],
        db_path=Path("./episodic_memory.db").resolve(),
    )
    client = app_client(monkeypatch, signed=True)
    r = call(client, True, "demo", "PUT", "/sessions/dana-chat/shares", {"person_ids": [ids["teammate"]]})
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == demo_gate.DEMO_REFUSED
