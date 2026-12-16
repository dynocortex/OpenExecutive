"""Who may archive, restore and delete a workflow output or a run, who reads
the client list, and who tests an agent's draft.

Archive, restore and delete are the principal's, or the person's for what is
theirs (a run they started): the team's runs are the principal's alone, and a
run still going is refused until it is stopped. Each writes an audit row
private to the person it belongs to. ``GET /clients`` carries every slot's
fees, contacts and notes, and ``POST /agents/{id}/test`` spends a model call:
both are the principal's, and the test is capped per person.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from openexecutive.alerts import store as alerts_store
from openexecutive.workflows import persistence as wf_persistence

from .principal_gate_support import CASES, app_client, call, make_roster

TEAM = "own-team"
MINE = "own-teammate"
THEIRS = "own-principal"
GOING = "own-going"
TEAM_GOING = "own-team-going"


@pytest.fixture
def ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    ids = make_roster(tmp_path, monkeypatch)
    db = Path("./episodic_memory.db").resolve()
    monkeypatch.setattr(wf_persistence, "DB_PATH", db)
    wf_persistence.initialize_runs_db(db)
    alerts_store.initialize_db()
    owners = {TEAM: None, MINE: ids["teammate"], THEIRS: ids["principal"]}
    for run_id, owner in owners.items():
        wf_persistence.create_run(run_id, "custom_flow", run_id, {}, owner_person_id=owner)
        wf_persistence.complete_run(run_id, f"# {run_id}")
    # Started by the teammate and still going.
    wf_persistence.create_run(GOING, "custom_flow", GOING, {}, owner_person_id=ids["teammate"])
    wf_persistence.create_run(TEAM_GOING, "custom_flow", TEAM_GOING, {}, owner_person_id=None)
    return ids


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    import openexecutive.audit as audit

    rows: list[dict[str, Any]] = []

    def capture(event_type: str, summary: str, **kw: Any) -> None:
        rows.append({"event_type": event_type, "summary": summary, **kw})

    monkeypatch.setattr(audit, "log_event", capture)
    return rows


# ── workflow outputs on /artifacts ────────────────────────────────────────────


def test_a_teammate_changes_their_own_output_but_not_the_teams(
    ids: dict[str, int], monkeypatch: pytest.MonkeyPatch, audited: list[dict[str, Any]],
) -> None:
    client = app_client(monkeypatch, signed=True)
    for method, path in (("POST", f"/artifacts/run:{TEAM}/archive"), ("DELETE", f"/artifacts/run:{TEAM}")):
        r = call(client, True, "teammate", method, path)
        assert r.status_code == 403, (method, r.text)
    team = wf_persistence.get_run(TEAM)
    assert team is not None and team.get("archived_at") is None
    assert audited == []

    for method, path in (
        ("POST", f"/artifacts/run:{MINE}/archive"),
        ("POST", f"/artifacts/run:{MINE}/restore"),
        ("DELETE", f"/artifacts/run:{MINE}"),
    ):
        r = call(client, True, "teammate", method, path)
        assert r.status_code == 200, (method, r.text)
    assert wf_persistence.get_run(MINE) is None
    assert [row["event_type"] for row in audited] == ["artifact_archived", "artifact_restored", "artifact_deleted"]
    assert all(row["private"] is True and row["private_to_person"] == ids["teammate"] for row in audited)


def test_the_principal_changes_the_teams_output(
    ids: dict[str, int], monkeypatch: pytest.MonkeyPatch, audited: list[dict[str, Any]],
) -> None:
    client = app_client(monkeypatch, signed=True)
    assert call(client, True, "principal", "POST", f"/artifacts/run:{TEAM}/archive").status_code == 200
    assert call(client, True, "principal", "DELETE", f"/artifacts/run:{TEAM}").status_code == 200
    assert wf_persistence.get_run(TEAM) is None
    # The team's: private, and the principal's view shows a row with no person.
    assert all(row["private"] is True and row["private_to_person"] is None for row in audited)


def test_a_change_that_fails_writes_no_audit_row(
    ids: dict[str, int], monkeypatch: pytest.MonkeyPatch, audited: list[dict[str, Any]],
) -> None:
    """Allowed, but the change itself fails: no row says it happened."""
    from openexecutive.api.routes import artifacts as artifacts_route
    from openexecutive.orchestrator.artifact_records import ArtifactNotFound

    def gone(*_a: Any, **_kw: Any) -> Any:
        raise ArtifactNotFound("gone meanwhile")

    monkeypatch.setattr(artifacts_route, "set_artifact_archived", gone)
    monkeypatch.setattr(artifacts_route, "delete_artifact_record", gone)
    client = app_client(monkeypatch, signed=True)
    for method, path in (
        ("POST", f"/artifacts/run:{MINE}/archive"),
        ("POST", f"/artifacts/run:{MINE}/restore"),
        ("DELETE", f"/artifacts/run:{MINE}"),
    ):
        assert call(client, True, "teammate", method, path).status_code == 404, (method, path)
    # Refused ones write none either.
    assert call(client, True, "teammate", "DELETE", f"/artifacts/run:{TEAM}").status_code == 403
    assert audited == []
    assert wf_persistence.get_run(MINE) is not None


# ── DELETE /workflows/runs/{id} ───────────────────────────────────────────────


def test_a_teammate_deletes_their_own_finished_run_only(
    ids: dict[str, int], monkeypatch: pytest.MonkeyPatch, audited: list[dict[str, Any]],
) -> None:
    client = app_client(monkeypatch, signed=True)
    r = call(client, True, "teammate", "DELETE", f"/workflows/runs/{TEAM}")
    assert r.status_code == 403, r.text
    assert wf_persistence.get_run(TEAM) is not None
    r = call(client, True, "teammate", "DELETE", f"/workflows/runs/{GOING}")
    assert r.status_code == 409, r.text
    assert wf_persistence.get_run(GOING) is not None
    assert audited == []
    r = call(client, True, "teammate", "DELETE", f"/workflows/runs/{MINE}")
    assert r.status_code == 200, r.text
    assert wf_persistence.get_run(MINE) is None
    (row,) = audited
    assert row["event_type"] == "workflow_run_deleted"
    assert row["private"] is True and row["private_to_person"] == ids["teammate"]


def test_the_principal_deletes_a_team_run_but_not_one_still_going(
    ids: dict[str, int], monkeypatch: pytest.MonkeyPatch, audited: list[dict[str, Any]],
) -> None:
    client = app_client(monkeypatch, signed=True)
    assert call(client, True, "principal", "DELETE", f"/workflows/runs/{TEAM_GOING}").status_code == 409
    assert wf_persistence.get_run(TEAM_GOING) is not None
    assert call(client, True, "principal", "DELETE", f"/workflows/runs/{TEAM}").status_code == 200
    assert wf_persistence.get_run(TEAM) is None


# ── GET /clients ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("signed", "who"), CASES)
def test_only_the_principal_reads_the_client_list(
    ids: dict[str, int], monkeypatch: pytest.MonkeyPatch, signed: bool, who: str,
) -> None:
    client = app_client(monkeypatch, signed=signed)
    r = call(client, signed, who, "GET", "/clients")
    assert r.status_code == 403, r.text
    assert "fixture_active" not in r.text


def test_the_principal_reads_the_client_list(ids: dict[str, int], monkeypatch: pytest.MonkeyPatch) -> None:
    client = app_client(monkeypatch, signed=True)
    r = call(client, True, "principal", "GET", "/clients")
    assert r.status_code == 200, r.text
    assert "clients" in r.json()


# ── POST /agents/{id}/test ────────────────────────────────────────────────────


@pytest.mark.parametrize(("signed", "who"), CASES)
def test_only_the_principal_tests_an_agent(
    ids: dict[str, int], monkeypatch: pytest.MonkeyPatch, signed: bool, who: str,
) -> None:
    client = app_client(monkeypatch, signed=signed)
    r = call(client, signed, who, "POST", "/agents/finance/test", {"query": "What is our runway?"})
    assert r.status_code == 403, r.text


def test_agent_tests_are_capped_per_person(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.api.routes import agents as agents_route
    from openexecutive.api.routes import chat as chat_route

    agents_route._TESTS.clear()
    who = {"id": 1}
    monkeypatch.setattr(chat_route, "_resolve_caller_person_id", lambda _request: who["id"])
    for i in range(agents_route.TEST_LIMIT):
        agents_route._count_test(object(), now=float(i))  # type: ignore[arg-type]
    with pytest.raises(HTTPException) as err:
        agents_route._count_test(object(), now=10.0)  # type: ignore[arg-type]
    assert err.value.status_code == 429
    # Someone else has their own count, and the window moves on.
    who["id"] = 2
    agents_route._count_test(object(), now=10.0)  # type: ignore[arg-type]
    who["id"] = 1
    agents_route._count_test(object(), now=agents_route.TEST_WINDOW_S + 1.0)  # type: ignore[arg-type]
    agents_route._TESTS.clear()
