"""Clearing a card (ack, snooze, reopen) holds two rules at once.

- Only a card the caller's own Home keeps (alerts._on_callers_home): anyone
  but the principal gets 404 on any other, as for a missing id, and the
  card is unchanged.
- A watch job's notice its reviewer reads is cleared on their own copy only
  (alerts._clearable_alert, alert_reader_state; the owner's L6 Q5 a): the
  shared row the principal and the job's runner read is unchanged.

Both run through the one gate, decided once, so neither rule opens a way
around the other.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from openexecutive.alerts import store as alerts_store
from openexecutive.alerts.models import NEEDS_FYI, PRIVATE_ALERT_TAG
from openexecutive.watch import registry, runner
from openexecutive.watch import settings as watch_settings

from .principal_gate_support import app_client, call, make_roster

JOB = "collections"


@pytest.fixture
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    ids = make_roster(tmp_path, monkeypatch)
    alerts_store.initialize_db()
    # What cards.route needs to send a job's notices to a reviewer at all.
    monkeypatch.setattr("openexecutive.integrations.erpnext_drafts.teammates_on", lambda: True)
    job = registry.get(JOB)
    assert job is not None
    watch_settings.save(
        job, enabled=True, settings=None, reviewer_person_id=ids["teammate"], set_reviewer=True,
        configured_by_person_id=ids["principal"], now=datetime.now(UTC),
    )
    key = f"private:{runner.dedup_key(JOB, 'SINV-1')}"

    def card(headline: str, routed: int | None, **kw: Any) -> int:
        alert_id = alerts_store.insert_alert(
            source=str(kw.pop("source", "test")), external_id=headline, severity="medium",
            headline=headline, body="", routed_to_person_id=routed, **kw,
        )
        assert alert_id is not None
        return alert_id

    return {
        **ids,
        "principals": card("Sign the lease", ids["principal"]),
        "bens": card("Order Ben's laptop", ids["teammate"]),
        "notice": card(
            "Collections: SINV-1", ids["teammate"], source=runner.SOURCE, topic_tags=[PRIVATE_ALERT_TAG],
            dedup_key=key, needs=NEEDS_FYI,
        ),
        "private_other": card(
            "A private note", ids["teammate"], source="email", topic_tags=[PRIVATE_ALERT_TAG],
            dedup_key="private:mail:x",
        ),
    }


def _row(alert_id: int) -> tuple[str, str | None]:
    alert = alerts_store.get_alert(alert_id)
    assert alert is not None
    return alert.status, alert.snoozed_until


def _clear_all(client: Any, who: str, alert_id: int) -> list[int]:
    until = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    return [
        call(client, True, who, "POST", f"/alerts/{alert_id}/ack", {"status": "dismissed"}).status_code,
        call(client, True, who, "POST", f"/alerts/{alert_id}/snooze", {"until": until}).status_code,
        call(client, True, who, "POST", f"/alerts/{alert_id}/reopen", {}).status_code,
    ]


def test_a_teammate_clears_no_card_their_home_doesnt_keep(board: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    client = app_client(monkeypatch, signed=True)
    for card in ("principals", "private_other"):
        before = _row(board[card])
        assert _clear_all(client, "teammate", board[card]) == [404, 404, 404], card
        assert _row(board[card]) == before, card


def test_the_reviewer_clears_the_jobs_notice_on_their_own_copy_only(
    board: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client = app_client(monkeypatch, signed=True)
    notice = board["notice"]
    before = _row(notice)
    r = call(client, True, "teammate", "POST", f"/alerts/{notice}/ack", {"status": "dismissed"})
    assert r.status_code == 200, r.text
    assert _row(notice) == before
    assert alerts_store.reader_states(board["teammate"], [notice])[notice]["dismissed_at"]
    assert call(client, True, "teammate", "POST", f"/alerts/{notice}/reopen", {}).status_code == 200
    until = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    assert call(client, True, "teammate", "POST", f"/alerts/{notice}/snooze", {"until": until}).status_code == 200
    assert _row(notice) == before
    # Only dismiss: "read" would be the shared row's, and is refused.
    assert call(client, True, "teammate", "POST", f"/alerts/{notice}/ack", {"status": "read"}).status_code == 403
    assert _row(notice) == before


def test_neither_rule_opens_the_other(board: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """No longer the reviewer, they read the notice as no one's copy: a
    private alert that isn't theirs, so 404 everywhere from the reader
    decision (it is still routed to them, so their Home check alone would
    pass), shared row and own copy alike unchanged. And a card that is
    theirs but not a notice still clears on the shared row, as before."""
    client = app_client(monkeypatch, signed=True)
    job = registry.get(JOB)
    assert job is not None
    watch_settings.save(
        job, enabled=True, settings=None, reviewer_person_id=None, set_reviewer=True,
        configured_by_person_id=board["principal"], now=datetime.now(UTC),
    )
    notice = board["notice"]
    before = _row(notice)
    assert _clear_all(client, "teammate", notice) == [404, 404, 404]
    assert _row(notice) == before
    assert alerts_store.reader_states(board["teammate"], [notice]) == {}
    r = call(client, True, "teammate", "POST", f"/alerts/{board['bens']}/ack", {"status": "dismissed"})
    assert r.status_code == 200, r.text
    assert _row(board["bens"])[0] == "dismissed"
    assert alerts_store.reader_states(board["teammate"], [board["bens"]]) == {}


@pytest.mark.parametrize("who", ["demo", "stranger", "unsigned"])
def test_no_one_else_clears_the_notice(board: dict[str, Any], monkeypatch: pytest.MonkeyPatch, who: str) -> None:
    client = app_client(monkeypatch, signed=True)
    notice = board["notice"]
    before = _row(notice)
    codes = _clear_all(client, who, notice)
    assert all(code in (401, 403, 404) for code in codes), codes
    assert _row(notice) == before
    assert alerts_store.reader_states(board["teammate"], [notice]) == {}
