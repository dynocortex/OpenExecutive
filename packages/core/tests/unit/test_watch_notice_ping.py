"""A watch job's reviewer hears, in their chat app, that a notice waits
(watch.notice_ping; the owner's L6 Q6 a), and nobody else ever does."""
# ruff: noqa: F811 — pytest fixtures imported from another test module share their names with the test parameters.
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from openexecutive.alerts import store as alert_store
from openexecutive.attunement.outcomes import SOURCE_WATCH_NOTICE, current_tag
from openexecutive.watch import notice_ping, registry

from .test_watch_reviewer_notices import (  # noqa: F401
    DEE,
    JOB,
    _no_model,
    _notice,
    _review,
    _routing_on,
    board,
)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What reaches message_person, with the proactive tag it was sent under."""
    calls: list[dict[str, Any]] = []

    async def fake(tool_input: dict[str, Any], *, alert_fallback: bool = True) -> str:
        calls.append({**tool_input, "alert_fallback": alert_fallback, "tag": current_tag()})
        return '{"status": "sent"}'

    monkeypatch.setattr("openexecutive.orchestrator.schedule_tools.message_person", fake)
    return calls


def _ping(alert_id: Any, job_id: str = JOB) -> bool:
    job = registry.get(job_id)
    assert job is not None
    return asyncio.run(notice_ping.ping_reviewer(job, alert_id))


def test_the_reviewer_hears_a_notice_waits_and_nothing_of_it(board: dict[str, Any], sent: list[dict[str, Any]]) -> None:
    notice = _notice(board["db"], board["ellen"])
    assert _ping(notice) is True
    job = registry.get(JOB)
    assert job is not None
    [call] = sent
    assert call == {
        "person_id": board["ellen"], "text": f"{job.title}: a notice waits on your Home.", "alert_fallback": False,
        "tag": (SOURCE_WATCH_NOTICE, f"alert:{notice}"),
    }
    stored = alert_store.get_alert(notice)
    assert stored is not None
    # Neither the notice's subject nor its body, nor any figure.
    assert stored.headline not in call["text"] and stored.body not in call["text"]


def test_no_one_hears_one_routed_to_the_principal(board: dict[str, Any], sent: list[dict[str, Any]]) -> None:
    assert _ping(_notice(board["db"], board["pat"])) is False
    assert sent == []


def test_a_past_reviewer_hears_nothing_and_neither_does_the_principal(
    board: dict[str, Any], sent: list[dict[str, Any]]
) -> None:
    notice = _notice(board["db"], board["ellen"])
    _review(board["pat"], board["dan"])
    assert _ping(notice) is False
    _review(board["pat"], None)
    assert _ping(notice) is False
    assert sent == []


def test_a_demo_reviewer_hears_nothing(board: dict[str, Any], sent: list[dict[str, Any]]) -> None:
    _review(board["pat"], board["dee"])
    assert _ping(_notice(board["db"], board["dee"], finding="dee")) is False
    assert sent == []


@pytest.mark.parametrize(
    ("source", "key"),
    [("email", "private:mail:x"), ("executive_watch", None), ("watch", f"private:failed:{JOB}")],
)
def test_nothing_but_a_jobs_notice_is_told(
    board: dict[str, Any], sent: list[dict[str, Any]], source: str, key: str | None
) -> None:
    """Another private alert, one the model raised as "watch" (stored as
    executive_watch, alert_tools.RESERVED_SOURCES), a failed run's notice."""
    assert _ping(_notice(board["db"], board["ellen"], source=source, key=key)) is False
    assert sent == []


def test_only_for_its_own_job(board: dict[str, Any], sent: list[dict[str, Any]]) -> None:
    assert _ping(_notice(board["db"], board["ellen"]), job_id="bank-rules") is False
    assert sent == []


def test_a_read_that_fails_sends_nothing(
    board: dict[str, Any], sent: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    notice = _notice(board["db"], board["ellen"])

    def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(alert_store, "get_alert", broken)
    assert _ping(notice) is False
    monkeypatch.undo()
    monkeypatch.setattr("openexecutive.watch.settings.get_row", broken)
    assert _ping(notice) is False
    assert sent == []
    assert _ping(None) is False and _ping(True) is False


def test_held_counts_and_a_failed_send_never_raises(
    board: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    notice = _notice(board["db"], board["ellen"])

    async def held(_tool_input: dict[str, Any], *, alert_fallback: bool = True) -> str:
        return '{"status": "held"}'

    monkeypatch.setattr("openexecutive.orchestrator.schedule_tools.message_person", held)
    assert _ping(notice) is True

    async def boom(_tool_input: dict[str, Any], *, alert_fallback: bool = True) -> str:
        raise RuntimeError("slack down")

    monkeypatch.setattr("openexecutive.orchestrator.schedule_tools.message_person", boom)
    assert _ping(notice) is False
    assert DEE  # the roster has a demo person (test_a_demo_reviewer_hears_nothing)
