"""Who may pause everything, and who may resume it.

Pausing is a safety brake, so anyone on the team may pull it (audited); a
demo person, who may look around but change nothing, may not (the demo gate,
since /executive isn't on its write list). Resuming is the owner's alone.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from openexecutive.scheduler import pause as pause_store

from .principal_gate_support import app_client, call, make_roster


@pytest.fixture
def ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    ids = make_roster(tmp_path, monkeypatch)
    pause_store.initialize_pause_db()
    return ids


@pytest.mark.parametrize("signed", [False, True])
def test_a_demo_person_may_not_pause(ids: dict[str, int], monkeypatch: pytest.MonkeyPatch, signed: bool) -> None:
    client = app_client(monkeypatch, signed=signed)
    r = call(client, signed, "demo", "POST", "/executive/pause", {"reason": "try"})
    assert r.status_code == 403, r.text
    assert pause_store.get_pause_state().paused is False


@pytest.mark.parametrize("signed", [False, True])
def test_a_teammate_may_pause_but_only_the_owner_resumes(
    ids: dict[str, int], monkeypatch: pytest.MonkeyPatch, signed: bool,
) -> None:
    client = app_client(monkeypatch, signed=signed)
    r = call(client, signed, "teammate", "POST", "/executive/pause", {"reason": "something looks wrong"})
    assert r.status_code == 200, r.text
    assert pause_store.get_pause_state().paused is True
    assert call(client, signed, "teammate", "POST", "/executive/resume").status_code == 403
    assert call(client, signed, "demo", "POST", "/executive/resume").status_code == 403
    assert pause_store.get_pause_state().paused is True
    assert call(client, signed, "principal", "POST", "/executive/resume").status_code == 200
    assert pause_store.get_pause_state().paused is False
