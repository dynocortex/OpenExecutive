"""The runner tells a job's reviewer once that its notice waits: when it
leaves the notice, not again while it waits (watch.notice_ping)."""
# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.watch import notice_ping
from openexecutive.watch.registry import WatchJob

from .test_delegation_tools import db, fresh_turn_state  # noqa: F401
from .test_erpnext_drafts import FakeErpnext, erp, roster  # noqa: F401
from .test_watch_collections import _checks, _reads, job_on, signing, team  # noqa: F401
from .test_watch_jobs import _alerts, _run, alerts_db, model, triage  # noqa: F401


@pytest.fixture
def pings(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    told: list[tuple[str, int]] = []

    async def fake(job: Any, alert_id: int) -> bool:
        told.append((job.id, alert_id))
        return True

    monkeypatch.setattr(notice_ping, "ping_reviewer", fake)
    return told


def test_a_run_tells_the_reviewer_once_and_not_again_while_it_waits(
    job_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    pings: list[tuple[str, int]],
) -> None:
    _reads(erp)
    _checks(erp)
    _run(job_on)
    [notice] = _alerts()
    assert notice.routed_to_person_id == team.cara
    assert pings == [(job_on.id, notice.id)]
    # The next day the notice still waits: no new notice, no second message.
    _reads(erp)
    _run(job_on, "2026-11-11")
    assert pings == [(job_on.id, notice.id)]
