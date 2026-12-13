"""Who changes the departments and goals: the principal. Adding, renaming,
moving, closing and deleting are refused to everyone else with 403 before
any work (api.principal_gate.principal_only). An active teammate may still
report a goal's progress and whether it is on track (PATCH with only
`current` and `status`), but not mark it done or touch one that is done; a
demo person, a stranger and a suspended teammate may not even do that."""
from __future__ import annotations

from pathlib import Path

import pytest

from .principal_gate_support import app_client, call, make_roster


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    from openexecutive.departments import registry
    from openexecutive.departments import store as dept_store

    ids = make_roster(tmp_path, monkeypatch)
    monkeypatch.setattr(dept_store, "DB_PATH", Path("./episodic_memory.db").resolve())
    dept_store.initialize_db()
    dept_store.create_department("Sales")
    ids["goal"] = dept_store.insert_goal(
        "sales", period_type="quarter", period_value="2026-Q4",
        key_result="Close 50 deals", target="50", current="10", status="on_track",
    )
    ids["done_goal"] = dept_store.insert_goal(
        "sales", period_type="quarter", period_value="2026-Q4",
        key_result="Hire two reps", target="2", current="2", status="done",
    )
    registry.invalidate()
    return ids


def _writes(ids: dict[str, int]) -> list[tuple[str, str, dict | None]]:
    g = ids["goal"]
    return [
        ("POST", "/departments", {"title": "Support"}),
        ("PATCH", "/departments/sales", {"mission": "Sell more"}),
        ("POST", "/departments/sales/goals", {"period_type": "quarter", "period_value": "2026-Q4",
                                              "key_result": "Renew 20", "target": "20"}),
        ("POST", "/goals", {"area": "", "period_type": "quarter", "period_value": "2026-Q4",
                            "key_result": "Open Berlin"}),
        ("PATCH", f"/goals/{g}", {"target": "60"}),
        ("PATCH", f"/goals/{g}", {"key_result": "Close 60 deals"}),
        ("PATCH", f"/goals/{g}", {"department_slug": None}),
        ("PATCH", f"/goals/{g}", {"status": "done"}),
        ("PATCH", f"/goals/{ids['done_goal']}", {"status": "on_track"}),
        ("PATCH", f"/departments/sales/goals/{g}", {"target": "60", "current": "12"}),
        ("PATCH", f"/departments/sales/okrs/{g}", {"target": "60"}),
        ("POST", "/departments/sales/okrs", {"quarter": "2026-Q4", "key_result": "Renew 30"}),
        ("DELETE", f"/goals/{g}", None),
        ("DELETE", f"/departments/sales/goals/{g}", None),
        ("DELETE", f"/departments/sales/okrs/{g}", None),
        ("DELETE", "/departments/sales", None),
    ]


@pytest.mark.parametrize("who", ["teammate", "demo", "stranger", "unsigned"])
def test_only_the_principal_changes_what_the_goals_are(
    world: dict[str, int], monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    from openexecutive.departments import store as dept_store

    client = app_client(monkeypatch, signed=True)
    for method, path, body in _writes(world):
        r = call(client, True, who, method, path, body)
        assert r.status_code == 403, (who, method, path, r.text)
    # Nothing changed.
    assert [d.config.slug for d in dept_store.list_departments()] == ["sales"]
    goal = dept_store.get_goal(world["goal"])
    assert goal is not None and (goal.target, goal.current, goal.status) == ("50", "10", "on_track")
    assert dept_store.get_goal(world["done_goal"]).status == "done"  # type: ignore[union-attr]


def test_the_teammate_is_told_they_can_still_report_progress(
    world: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    client = app_client(monkeypatch, signed=True)
    r = call(client, True, "teammate", "PATCH", f"/goals/{world['goal']}", {"target": "60"})
    assert r.status_code == 403
    assert "You can report its progress" in r.json()["detail"]
    r = call(client, True, "teammate", "POST", "/departments", {"title": "Support"})
    assert r.json()["detail"] == "Only the account owner can change the departments and goals."


@pytest.mark.parametrize("path", ["/goals/{g}", "/departments/sales/goals/{g}", "/departments/sales/okrs/{g}"])
def test_an_active_teammate_reports_progress(
    world: dict[str, int], monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    from openexecutive.departments import store as dept_store

    client = app_client(monkeypatch, signed=True)
    r = call(client, True, "teammate", "PATCH", path.format(g=world["goal"]),
             {"current": "14", "status": "at_risk"})
    assert r.status_code == 200, r.text
    goal = dept_store.get_goal(world["goal"])
    assert goal is not None and (goal.current, goal.status, goal.target) == ("14", "at_risk", "50")


@pytest.mark.parametrize("who", ["demo", "stranger", "unsigned", "suspended"])
def test_progress_is_the_teams_only(
    world: dict[str, int], monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    from openexecutive.departments import store as dept_store
    from openexecutive.people import registry as people_registry
    from openexecutive.people import store as people_store

    client = app_client(monkeypatch, signed=True)
    if who == "suspended":
        assert people_store.suspend_person(world["teammate"], by="principal")
        people_registry.invalidate()
        who = "teammate"
    r = call(client, True, who, "PATCH", f"/goals/{world['goal']}", {"current": "14"})
    assert r.status_code == 403, r.text
    assert dept_store.get_goal(world["goal"]).current == "10"  # type: ignore[union-attr]


@pytest.mark.parametrize("who", ["principal", "operator"])
def test_the_principal_changes_them(
    world: dict[str, int], monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    from openexecutive.departments import store as dept_store

    client = app_client(monkeypatch, signed=True)
    g = world["goal"]
    assert call(client, True, who, "PATCH", f"/goals/{g}", {"target": "60", "status": "done"}).status_code == 200
    assert call(client, True, who, "PATCH", f"/goals/{g}", {"status": "on_track"}).status_code == 200
    assert call(client, True, who, "POST", "/departments", {"title": "Support"}).status_code == 201
    assert call(client, True, who, "DELETE", f"/goals/{g}", None).status_code == 204
    assert call(client, True, who, "DELETE", "/departments/support", None).status_code == 204
    assert dept_store.get_goal(g) is None


def test_every_write_route_has_a_gate() -> None:
    """A write route added to departments.py later can't land ungated: each
    one refuses a demo person and is principal-only, or (a goal's PATCH)
    member-only with the progress split in _patch_goal."""
    from fastapi.routing import APIRoute

    from openexecutive.api.routes import departments

    writes = [
        r for r in departments.router.routes
        if isinstance(r, APIRoute) and r.methods - {"GET", "HEAD", "OPTIONS"}
    ]
    assert len(writes) >= 12
    for route in writes:
        gates = {getattr(d.call, "__qualname__", "") for d in route.dependant.dependencies}
        assert "refuse_demo_reader" in gates, route.path
        if "principal_only.<locals>._gate" in gates:
            continue
        assert "member_only.<locals>._gate" in gates, (route.methods, route.path)
        assert "PATCH" in route.methods and "goals/" in route.path or "okrs/" in route.path, (
            "only a goal's PATCH is open to the team", route.methods, route.path,
        )


def test_each_change_leaves_a_private_audit_row(
    world: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Who changed what: actor, route, ids and field names; never a value."""
    rows: list[tuple[str, dict]] = []

    def _log(event: str, summary: str, **kw: object) -> None:
        rows.append((event, {"summary": summary, **kw}))

    monkeypatch.setattr("openexecutive.audit.log_event", _log)
    client = app_client(monkeypatch, signed=True)
    g = world["goal"]
    assert call(client, True, "teammate", "PATCH", f"/goals/{g}", {"current": "Secret 14"}).status_code == 200
    assert call(client, True, "principal", "POST", "/departments", {"title": "Support"}).status_code == 201
    assert call(client, True, "principal", "DELETE", f"/goals/{g}", None).status_code == 204

    assert [e for e, _ in rows] == ["goal_updated", "department_created", "goal_deleted"]
    progress = rows[0][1]
    assert progress["actor"] == "teammate" and progress["private"] is True
    assert progress["details"] == {
        "route": "PATCH /goals/{goal_id}", "person_id": world["teammate"],
        "fields": ["current"], "department_slug": "sales", "goal_id": g,
    }
    assert "Secret" not in repr(rows)
    assert rows[1][1]["actor"] == "principal"
    assert rows[1][1]["details"]["department_slug"] == "support"
    assert rows[2][1]["details"]["route"] == "DELETE /goals/{goal_id}"


@pytest.mark.parametrize("path", ["/goals/{g}", "/departments/sales/goals/{g}", "/departments/sales/okrs/{g}"])
def test_a_teammates_progress_is_refused_past_the_cap(
    world: dict[str, int], monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    from openexecutive.departments import store as dept_store
    from openexecutive.departments.models import TEAM_PROGRESS_MAX_CHARS, TEAM_PROGRESS_TOO_LONG

    client = app_client(monkeypatch, signed=True)
    url = path.format(g=world["goal"])
    long = "9" * (TEAM_PROGRESS_MAX_CHARS + 1)
    r = call(client, True, "teammate", "PATCH", url, {"current": long})
    assert r.status_code == 422 and r.json()["detail"] == TEAM_PROGRESS_TOO_LONG
    assert dept_store.get_goal(world["goal"]).current == "10"  # type: ignore[union-attr]
    # At the cap it goes through, and the principal is not capped.
    assert call(client, True, "teammate", "PATCH", url, {"current": "9" * TEAM_PROGRESS_MAX_CHARS}).status_code == 200
    assert call(client, True, "principal", "PATCH", url, {"current": long}).status_code == 200
    assert dept_store.get_goal(world["goal"]).current == long  # type: ignore[union-attr]
