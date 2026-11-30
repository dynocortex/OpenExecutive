"""A watch job's reviewer hears, in their chat app, that notices wait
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
    JOB,
    _no_model,
    _notice,
    _review,
    _routing_on,
    board,
)

DAY = "2026-11-30"


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What reaches message_person, with the proactive tag it was sent under."""
    calls: list[dict[str, Any]] = []

    async def fake(tool_input: dict[str, Any], *, alert_fallback: bool = True, telegram_groups: bool = True) -> str:
        calls.append({**tool_input, "alert_fallback": alert_fallback, "telegram_groups": telegram_groups,
                      "tag": current_tag()})
        return '{"status": "sent"}'

    monkeypatch.setattr("openexecutive.orchestrator.schedule_tools.message_person", fake)
    monkeypatch.setattr("openexecutive.people.held_messages.waiting_for", lambda *_a, **_k: False)
    return calls


def _job(job_id: str = JOB) -> Any:
    job = registry.get(job_id)
    assert job is not None
    return job


def _ping(alert_ids: list[Any], job_id: str = JOB) -> int:
    return asyncio.run(notice_ping.ping_reviewers(_job(job_id), DAY, alert_ids))


def test_the_reviewer_hears_once_how_many_wait_and_nothing_of_them(
    board: dict[str, Any], sent: list[dict[str, Any]]
) -> None:
    first = _notice(board["db"], board["ellen"], finding="SINV-1")
    second = _notice(board["db"], board["ellen"], finding="SINV-2")
    assert _ping([first, second]) == 1
    [call] = sent
    assert call == {
        "person_id": board["ellen"], "text": f"{_job().title}, {DAY}: 2 notices wait on your Home.",
        "alert_fallback": False, "telegram_groups": False,
        "tag": (SOURCE_WATCH_NOTICE, f"watch_notice:{JOB}:{DAY}"),
    }
    for alert_id in (first, second):
        stored = alert_store.get_alert(alert_id)
        assert stored is not None
        assert stored.headline not in call["text"] and stored.body not in call["text"]
    assert notice_ping.message_for(_job(), DAY, 1) == f"{_job().title}, {DAY}: a notice waits on your Home."


def test_no_one_hears_of_one_routed_to_the_principal(board: dict[str, Any], sent: list[dict[str, Any]]) -> None:
    assert _ping([_notice(board["db"], board["pat"])]) == 0
    assert sent == []


def test_a_past_reviewer_hears_nothing_and_neither_does_the_principal(
    board: dict[str, Any], sent: list[dict[str, Any]]
) -> None:
    notice = _notice(board["db"], board["ellen"])
    _review(board["pat"], board["dan"])
    assert _ping([notice]) == 0
    _review(board["pat"], None)
    assert _ping([notice]) == 0
    assert sent == []


def test_a_demo_reviewer_hears_nothing(board: dict[str, Any], sent: list[dict[str, Any]]) -> None:
    _review(board["pat"], board["dee"])
    assert _ping([_notice(board["db"], board["dee"], finding="dee")]) == 0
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
    assert _ping([_notice(board["db"], board["ellen"], source=source, key=key)]) == 0
    assert sent == []


def test_only_for_its_own_job(board: dict[str, Any], sent: list[dict[str, Any]]) -> None:
    assert _ping([_notice(board["db"], board["ellen"])], job_id="bank-rules") == 0
    assert sent == []


def test_a_read_that_fails_sends_nothing(
    board: dict[str, Any], sent: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    notice = _notice(board["db"], board["ellen"])

    def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("database is locked")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(alert_store, "get_alert", broken)
        assert _ping([notice]) == 0
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("openexecutive.watch.settings.get_row", broken)
        assert _ping([notice]) == 0
    assert sent == []
    assert _ping([None, True, "1"]) == 0


def test_one_already_waiting_isnt_added_again(
    board: dict[str, Any], sent: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Held for their quiet hours or digest: one per job and day waits."""
    monkeypatch.setattr(
        "openexecutive.people.held_messages.waiting_for",
        lambda person_id, ref, **_k: ref == f"watch_notice:{JOB}:{DAY}" and person_id == board["ellen"],
    )
    assert _ping([_notice(board["db"], board["ellen"])]) == 0
    assert sent == []


def test_held_counts_and_a_slow_or_failed_send_never_raises(
    board: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    notice = _notice(board["db"], board["ellen"])
    monkeypatch.setattr("openexecutive.people.held_messages.waiting_for", lambda *_a, **_k: False)

    async def held(_tool_input: dict[str, Any], **_kw: Any) -> str:
        return '{"status": "held"}'

    monkeypatch.setattr("openexecutive.orchestrator.schedule_tools.message_person", held)
    assert _ping([notice]) == 1

    async def slow(_tool_input: dict[str, Any], **_kw: Any) -> str:
        await asyncio.sleep(5)
        return '{"status": "sent"}'

    monkeypatch.setattr(notice_ping, "PING_TIMEOUT_S", 0.05)
    monkeypatch.setattr("openexecutive.orchestrator.schedule_tools.message_person", slow)
    assert _ping([notice]) == 0

    async def boom(_tool_input: dict[str, Any], **_kw: Any) -> str:
        raise RuntimeError("slack down")

    monkeypatch.setattr("openexecutive.orchestrator.schedule_tools.message_person", boom)
    assert _ping([notice]) == 0
