"""The runner tells a job's reviewer that notices wait, after the run has
stored and marked them: each notice once when it is left, and again only
when a kept-current notice is rewritten because the finding changed
(watch.notice_ping)."""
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
from .test_watch_jobs import _alerts, _ar, _run, alerts_db, model, triage  # noqa: F401
from .test_watch_runner_calendar_notice import _acting, _calendar_job, register  # noqa: F401


@pytest.fixture
def pings(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """(job, alert id) for each notice a run hands over to be told about."""
    told: list[tuple[str, int]] = []

    async def fake(job: Any, _day: str, alert_ids: list[int]) -> int:
        told.extend((job.id, alert_id) for alert_id in alert_ids)
        return 1

    monkeypatch.setattr(notice_ping, "ping_reviewers", fake)
    return told


def test_a_run_tells_the_reviewer_once_per_notice_it_leaves(
    job_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    pings: list[tuple[str, int]],
) -> None:
    _reads(erp)
    _checks(erp)
    _run(job_on)
    [notice] = _alerts()
    assert notice.routed_to_person_id == team.cara
    assert pings == [(job_on.id, notice.id)]
    # The next day: a message for each notice that run leaves for her, and
    # none again for the one already told.
    _reads(erp)
    _run(job_on, "2026-11-11")
    hers = [a.id for a in _alerts() if a.routed_to_person_id == team.cara]
    assert sorted(alert_id for _job, alert_id in pings) == sorted(hers)
    assert len({alert_id for _job, alert_id in pings}) == len(pings)


def test_a_kept_current_notice_is_told_again_only_when_it_changed(
    register: Any, erp: FakeErpnext, triage: list[Any], pings: list[tuple[str, int]],
) -> None:
    job = register(_calendar_job(updates=True, subject="Close of October: 1 of 2 clear", once=True))
    erp.replies.append(_ar(("Acme Retail", 10.0), acting=_acting(job.id)))
    _run(job)
    [notice] = _alerts()
    assert pings == [(job.id, notice.id)]
    # The same figures the next day: not rewritten, not told again.
    erp.replies.append(_ar(("Acme Retail", 10.0), acting=_acting(job.id)))
    _run(job, "2026-11-11")
    assert pings == [(job.id, notice.id)]
    # Changed figures: rewritten in place, told once more.
    erp.replies.append(_ar(("Acme Retail", 25.0), acting=_acting(job.id)))
    _run(job, "2026-11-12")
    assert pings == [(job.id, notice.id), (job.id, notice.id)]
