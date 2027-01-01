"""A heartbeat scan whose switch is turned off stops at its next tick.

The nudge scan, the external monitor and the watchlist research are seeded
at start-up only while their switch is on, and each run queues the next.
The runner reads the switch too: off, the due row is marked done without
running, and no next row is queued. On, the scan runs and chains as before.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from openexecutive.audit import logger as audit_logger
from openexecutive.memory.episodic import (
    claim_due_actions,
    get_scheduled_action,
    initialize_db,
    insert_scheduled_action,
    list_scheduled_actions,
)
from openexecutive.scheduler.runner import _execute_action

# kind, its switch, the module running it, and its run function's name.
SCANS = [
    ("nudge_scan", "NUDGE_SCAN_ENABLED", "openexecutive.scheduler.nudge_engine", "run_nudge_scan"),
    (
        "external_monitor_scan",
        "EXTERNAL_MONITOR_ENABLED",
        "openexecutive.monitoring.pipeline",
        "run_external_monitor_scan",
    ),
    (
        "watchlist_research_scan",
        "WATCHLIST_RESEARCH_ENABLED",
        "openexecutive.monitoring.research.scheduler",
        "run_watchlist_research_scan",
    ),
]


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "episodic.db"
    initialize_db(db_path)
    monkeypatch.setattr("openexecutive.memory.episodic.DB_PATH", db_path)
    monkeypatch.setattr(audit_logger, "_default_logger", audit_logger.AuditLogger(db_path=db_path))
    return db_path


def _fire(kind: str, monkeypatch: pytest.MonkeyPatch, module: str, run: str) -> list[int]:
    ran: list[int] = []

    async def _run(**_kwargs: object) -> int:
        ran.append(1)
        return 0

    monkeypatch.setattr(f"{module}.{run}", _run)
    action_id = insert_scheduled_action(
        run_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
        channel="__internal__",
        channel_ref="__internal__",
        intent_text=kind,
        kind=kind,
    )
    claimed = claim_due_actions(datetime.now(UTC))
    assert [a.id for a in claimed] == [action_id]
    asyncio.run(_execute_action(claimed[0], gateway=None))
    stored = get_scheduled_action(action_id)
    assert stored is not None
    assert stored.status == "done"
    return ran


def _pending(kind: str) -> list[object]:
    return [a for a in list_scheduled_actions(status="pending") if a.kind == kind]


@pytest.mark.parametrize(("kind", "switch", "module", "run"), SCANS)
def test_a_scan_switched_off_neither_runs_nor_chains(
    kind: str, switch: str, module: str, run: str, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(switch, "false")
    assert _fire(kind, monkeypatch, module, run) == []
    assert _pending(kind) == []


@pytest.mark.parametrize(("kind", "switch", "module", "run"), SCANS)
def test_a_scan_switched_on_runs_and_chains(
    kind: str, switch: str, module: str, run: str, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(switch, "true")
    assert _fire(kind, monkeypatch, module, run) == [1]
    assert len(_pending(kind)) == 1
