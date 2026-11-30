"""A teammate's snooze and reopen of a card routed to no one are their own.

Such a card is on every teammate's Home and the principal's. The owner's L6
Q5 a: a reader's snooze and reopen change their own copy only
(``alert_reader_state``), so the shared row, and with it the principal's
Home, stays as it was. The principal's own snooze still changes the shared
row, and both audit rows name who did it.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from openexecutive.alerts import store as alerts_store
from openexecutive.api.routes import today as today_route

from .principal_gate_support import app_client, call, make_roster


@pytest.fixture
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    ids = make_roster(tmp_path, monkeypatch)
    alerts_store.initialize_db()
    audit: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "openexecutive.audit.log_event",
        lambda event, _summary, **kw: audit.append((event, kw.get("details") or {})),
    )
    shared = alerts_store.insert_alert(
        source="test", external_id="shared", severity="medium", headline="The quarter's numbers are in",
        body="", routed_to_person_id=None,
    )
    assert shared is not None
    return {**ids, "shared": shared, "audit": audit}


def _row(alert_id: int) -> tuple[str, str | None]:
    alert = alerts_store.get_alert(alert_id)
    assert alert is not None
    return alert.status, alert.snoozed_until


def _home(person_id: int | None) -> set[int]:
    """The ids on a caller's own Home board, as GET /today builds it."""
    from openexecutive.orchestrator.artifact_records import viewer_for_person

    principal = person_id is None
    alerts = today_route._board_alerts(
        datetime.now(UTC), include_private=principal, viewer=viewer_for_person(person_id),
    )
    return {a.id for a in alerts}


def _until(days: int = 2) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


def test_a_teammates_snooze_hides_it_from_their_home_only(board: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    client = app_client(monkeypatch, signed=True)
    shared, ben = board["shared"], board["teammate"]
    before = _row(shared)
    r = call(client, True, "teammate", "POST", f"/alerts/{shared}/snooze", {"until": _until()})
    assert r.status_code == 200, r.text
    assert _row(shared) == before
    assert shared not in _home(ben)
    assert shared in _home(None)  # the principal's Home is unchanged
    assert ("alert_snoozed_own_copy", {"alert_id": shared, "person_id": ben, "until": r.json()["snoozed_until"]}) in board["audit"]
    # Unsnooze, and reopen, bring it back for them alone.
    assert call(client, True, "teammate", "POST", f"/alerts/{shared}/snooze", {"until": None}).status_code == 200
    assert shared in _home(ben) and _row(shared) == before
    assert call(client, True, "teammate", "POST", f"/alerts/{shared}/snooze", {"until": _until()}).status_code == 200
    assert call(client, True, "teammate", "POST", f"/alerts/{shared}/reopen", {}).status_code == 200
    assert shared in _home(ben) and _row(shared) == before


def test_a_teammates_reopen_never_resets_the_principals_dismiss(
    board: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client = app_client(monkeypatch, signed=True)
    shared = board["shared"]
    assert call(client, True, "principal", "POST", f"/alerts/{shared}/ack", {"status": "dismissed"}).status_code == 200
    before = _row(shared)
    assert before[0] == "dismissed"
    # Nothing of theirs to bring back: 403 (not 409, which the UI reads as
    # already done), and the row stays the principal's.
    assert call(client, True, "teammate", "POST", f"/alerts/{shared}/reopen", {}).status_code == 403
    assert _row(shared) == before
    # Nor can they snooze a card that's closed.
    assert call(client, True, "teammate", "POST", f"/alerts/{shared}/snooze", {"until": _until()}).status_code == 409
    assert _row(shared) == before
    assert alerts_store.reader_states(board["teammate"], [shared]) == {}


def test_the_principals_snooze_still_works_and_names_them(board: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    client = app_client(monkeypatch, signed=True)
    shared = board["shared"]
    r = call(client, True, "principal", "POST", f"/alerts/{shared}/snooze", {"until": _until()})
    assert r.status_code == 200, r.text
    assert _row(shared)[1] is not None
    assert shared not in _home(None)
    snoozed = [d for e, d in board["audit"] if e == "alert_snoozed"]
    assert snoozed and snoozed[-1]["person_id"] == board["principal"]
    alerts_store.set_status(shared, "dismissed")
    assert call(client, True, "principal", "POST", f"/alerts/{shared}/reopen", {}).status_code == 200
    reopened = [d for e, d in board["audit"] if e == "alert_reopened"]
    assert reopened and reopened[-1]["person_id"] == board["principal"]


def test_a_card_routed_to_the_teammate_is_still_snoozed_on_the_shared_row(
    board: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Theirs to clear (routed to them): unchanged, the shared row."""
    client = app_client(monkeypatch, signed=True)
    bens = alerts_store.insert_alert(
        source="test", external_id="bens", severity="medium", headline="Order Ben's laptop", body="",
        routed_to_person_id=board["teammate"],
    )
    assert bens is not None
    assert call(client, True, "teammate", "POST", f"/alerts/{bens}/snooze", {"until": _until()}).status_code == 200
    assert _row(bens)[1] is not None
    assert alerts_store.reader_states(board["teammate"], [bens]) == {}


def test_a_demo_person_still_cant_snooze_it(board: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    client = app_client(monkeypatch, signed=True)
    shared = board["shared"]
    before = _row(shared)
    assert call(client, True, "demo", "POST", f"/alerts/{shared}/snooze", {"until": _until()}).status_code in (403, 404)
    assert _row(shared) == before
    assert alerts_store.reader_states(board["demo"], [shared]) == {}


def test_a_card_routed_to_someone_else_on_their_home_is_snoozed_on_their_copy(
    board: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card on their Home that is someone else's to clear (a decision card
    they asked for, routed to its approver): their snooze is their own; the
    approver's and the principal's Home keep it, and only they clear its
    shared row."""
    client = app_client(monkeypatch, signed=True)
    approvers = alerts_store.insert_alert(
        source="test", external_id="approvers", severity="medium", headline="Approve Ben's meeting", body="",
        routed_to_person_id=board["principal"],
    )
    assert approvers is not None
    monkeypatch.setattr("openexecutive.api.routes.alerts._on_callers_home", lambda _alert, _request: True)
    before = _row(approvers)
    r = call(client, True, "teammate", "POST", f"/alerts/{approvers}/snooze", {"until": _until()})
    assert r.status_code == 200, r.text
    assert _row(approvers) == before
    assert alerts_store.reader_states(board["teammate"], [approvers])[approvers]["snoozed_until"]
    # Off their Home only: still on the principal's, whose card it is.
    assert approvers not in _home(board["teammate"])
    assert approvers in _home(None)
    assert call(client, True, "teammate", "POST", f"/alerts/{approvers}/snooze", {"until": None}).status_code == 200
    assert _row(approvers) == before
    # The card's own person still snoozes the shared row.
    assert call(client, True, "principal", "POST", f"/alerts/{approvers}/snooze", {"until": _until()}).status_code == 200
    assert _row(approvers)[1] is not None


def test_a_caller_who_cant_be_told_changes_nothing(board: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Not the principal, and the roster can't say who they are at the write
    decision: 404, never the shared row (a locked read between two lookups)."""
    client = app_client(monkeypatch, signed=True)
    approvers = alerts_store.insert_alert(
        source="test", external_id="approvers", severity="medium", headline="Approve it", body="",
        routed_to_person_id=board["principal"],
    )
    assert approvers is not None
    monkeypatch.setattr("openexecutive.api.routes.alerts._on_callers_home", lambda _alert, _request: True)
    real = __import__("openexecutive.api.routes.chat", fromlist=["x"])._resolve_caller_person_id
    calls = {"n": 0}

    def flaky(request: Any) -> Any:
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("database is locked")
        return real(request)

    monkeypatch.setattr("openexecutive.api.routes.chat._resolve_caller_person_id", flaky)
    before = _row(approvers)
    r = call(client, True, "teammate", "POST", f"/alerts/{approvers}/snooze", {"until": _until()})
    assert r.status_code == 404, r.text
    assert _row(approvers) == before
