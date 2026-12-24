"""A suspended person's scheduled workflows pause, and resume when they're
restored (scheduler.runner._owner_paused): checked as each one fires, for a
suspension from the People page and from the directory sync alike."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.memory import episodic
from openexecutive.people import store as people_store
from openexecutive.scheduler import runner
from openexecutive.workflows import dynamic_store
from openexecutive.workflows import persistence as _persistence

# The real ones, for the resume tests: the fixture stubs them for the scheduler's.
_REAL = {name: getattr(_persistence, name) for name in ("create_run", "complete_run", "fail_run")}

NOW = datetime(2026, 12, 28, 8, 0, tzinfo=UTC)


@pytest.fixture()
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    path = tmp_path / "episodic_memory.db"
    monkeypatch.setattr(episodic, "DB_PATH", path)
    monkeypatch.setattr(people_store, "DB_PATH", path)
    episodic.initialize_db(path)
    people_store.initialize_db(path)
    owner = people_store.upsert_person(full_name="Dana Owner", email="dana@fernway.example", db_path=path)
    audited: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr("openexecutive.audit.log_event", lambda event, summary, **k: audited.append((event, k)))

    defn = SimpleNamespace(name="mail_digest", title="Mail digest", description="", is_active=True)
    monkeypatch.setattr(dynamic_store, "get_definition", lambda name: defn if name == "mail_digest" else None)
    monkeypatch.setattr(dynamic_store, "get_owner", lambda name, db_path=None: owner)
    ran: list[str] = []

    class _Inputs:
        def __call__(self) -> Any:
            return SimpleNamespace(model_dump=lambda: {})

    class _Workflow:
        title = "Mail digest"
        input_model = staticmethod(lambda: _Inputs())

        async def run(self, inputs: Any, store: Any) -> AsyncIterator[Any]:
            ran.append("mail_digest")
            yield SimpleNamespace(type="artifact", content="Three mails need you.")

    monkeypatch.setattr("openexecutive.workflows.get_workflow", lambda name: _Workflow())
    monkeypatch.setattr("openexecutive.knowledge.store.ChromaDBStore", lambda **k: object())
    for name in ("create_run", "complete_run", "fail_run"):
        monkeypatch.setattr(f"openexecutive.workflows.persistence.{name}", lambda *a, **k: None)
    monkeypatch.setattr("openexecutive.delegation.workflow_reads.owns_runs", lambda name: None)
    chained: list[str] = []
    monkeypatch.setattr(
        "openexecutive.workflows.dynamic_cadence.schedule_dynamic_workflow_cadence",
        lambda d, after=None: chained.append(d.name),
    )
    done: list[int] = []
    monkeypatch.setattr(runner, "mark_action_done", lambda aid: done.append(aid))
    yield SimpleNamespace(path=path, owner=owner, ran=ran, chained=chained, done=done, audited=audited)


def _fire(action_id: int = 1, scope_key: str | None = None) -> None:
    action = SimpleNamespace(
        id=action_id, channel_ref="mail_digest", assigned_to_person_id=None, scope_key=scope_key,
        created_by_person_id=None,
    )
    asyncio.run(runner._run_dynamic_workflow(action, now=NOW))  # type: ignore[arg-type]


def _skips(setup: SimpleNamespace) -> list[dict[str, Any]]:
    return [k["details"] for e, k in setup.audited if e == "workflow_run_skipped"]


@pytest.mark.parametrize("by", ["principal", "directory"])
def test_a_suspended_creators_scheduled_run_is_skipped_logged_and_keeps_its_place(
    setup: SimpleNamespace, by: str,
) -> None:
    assert people_store.suspend_person(setup.owner, by=by, db_path=setup.path)  # type: ignore[arg-type]
    _fire()
    assert setup.ran == []
    # Done, and the next occurrence is still queued, so a restore picks it up.
    assert setup.done == [1] and setup.chained == ["mail_digest"]
    assert _skips(setup) == [
        {"workflow": "mail_digest", "owner_person_id": setup.owner, "reason": "owner_suspended", "action_id": 1},
    ]
    assert all(k.get("principal_only") for e, k in setup.audited if e == "workflow_run_skipped")


@pytest.mark.parametrize("by", ["principal", "directory"])
def test_restoring_them_resumes_the_next_run(setup: SimpleNamespace, by: str) -> None:
    people_store.suspend_person(setup.owner, by=by, db_path=setup.path)  # type: ignore[arg-type]
    _fire(1)
    assert people_store.restore_person(setup.owner, db_path=setup.path)
    _fire(2)
    assert setup.ran == ["mail_digest"]
    assert setup.done == [1, 2] and setup.chained == ["mail_digest", "mail_digest"]
    assert len(_skips(setup)) == 1


def test_a_suspension_between_two_runs_holds_from_the_next_one(setup: SimpleNamespace) -> None:
    """Checked as each run fires, not when it was queued: no race with the directory sync."""
    _fire(1)
    people_store.suspend_person(setup.owner, by="directory", db_path=setup.path)
    _fire(2)
    assert setup.ran == ["mail_digest"] and [d["action_id"] for d in _skips(setup)] == [2]


def test_a_run_again_while_suspended_is_skipped_and_leaves_the_cadence_alone(setup: SimpleNamespace) -> None:
    people_store.suspend_person(setup.owner, by="principal", db_path=setup.path)
    _fire(5, scope_key="rerun:abc")
    assert setup.ran == [] and setup.done == [5] and setup.chained == []


def test_an_active_creator_runs_as_before(setup: SimpleNamespace) -> None:
    _fire()
    assert setup.ran == ["mail_digest"] and _skips(setup) == []


def test_a_roster_that_cant_be_read_skips(setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(person_id: int, db_path: Path | None = None) -> None:
        raise OSError("disk")

    monkeypatch.setattr(people_store, "get_person", broken)
    _fire()
    assert setup.ran == [] and setup.chained == ["mail_digest"]


def test_an_archived_creators_scheduled_run_is_skipped_too(setup: SimpleNamespace) -> None:
    people_store.archive_person(setup.owner, db_path=setup.path)
    _fire()
    assert setup.ran == []
    assert [d["reason"] for d in _skips(setup)] == ["owner_archived"]


@pytest.mark.parametrize("by", ["principal", "directory"])
def test_a_run_that_paused_before_the_suspension_doesnt_resume_as_them(
    setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, by: str,
) -> None:
    """It waited for a key (resume_waiting) or a sign-off; its creator was
    suspended meanwhile: it ends with its reason, and nothing runs."""
    from openexecutive.workflows import persistence as wf_persistence
    from openexecutive.workflows import resumer

    monkeypatch.setattr(wf_persistence, "DB_PATH", setup.path)
    for name, real in _REAL.items():
        monkeypatch.setattr(wf_persistence, name, real)
    wf_persistence.initialize_runs_db(setup.path)
    driven: list[str] = []

    async def drive(row: dict[str, Any], claim: str, db_path: Path | None = None) -> bool:
        driven.append(row["run_id"])
        return True

    monkeypatch.setattr(resumer, "_drive_resume", drive)
    mate = people_store.upsert_person(full_name="Sam Mate", email="sam@fernway.example", db_path=setup.path)
    # Scheduled (no owner), started by the creator, and by an active teammate:
    # its steps use the creator's tools either way.
    for run_id, owner in (("r-scheduled", None), ("r-by-hand", setup.owner), ("r-by-mate", mate)):
        wf_persistence.create_run(run_id, "mail_digest", "Mail digest", {}, owner_person_id=owner, db_path=setup.path)
    people_store.suspend_person(setup.owner, by=by, db_path=setup.path)  # type: ignore[arg-type]
    for run_id in ("r-scheduled", "r-by-hand", "r-by-mate"):
        row = {"run_id": run_id, "workflow_name": "mail_digest", "resume_state_json": "{}"}
        assert asyncio.run(resumer._execute_resume(row, "claim", db_path=setup.path)) is True
        run = wf_persistence.get_run(run_id, db_path=setup.path)
        assert run is not None and run["status"] == "error"
        assert "suspended or removed while it waited" in str(run.get("error") or run.get("artifact") or run)
    assert driven == []
    skipped = [k["details"] for e, k in setup.audited if e == "workflow_resume_skipped"]
    assert [(d["run_id"], d["reason"]) for d in skipped] == [
        ("r-scheduled", "owner_suspended"), ("r-by-hand", "owner_suspended"), ("r-by-mate", "owner_suspended"),
    ]
    # Restored, a run that pauses from now on resumes as before.
    people_store.restore_person(setup.owner, db_path=setup.path)
    wf_persistence.create_run("r-later", "mail_digest", "Mail digest", {}, db_path=setup.path)
    row = {"run_id": "r-later", "workflow_name": "mail_digest", "resume_state_json": "{}"}
    asyncio.run(resumer._execute_resume(row, "claim", db_path=setup.path))
    assert driven == ["r-later"]


def test_starting_or_rerunning_a_suspended_creators_workflow_is_refused(
    setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.orchestrator import workflow_run_tools
    from openexecutive.workflows import failure_alerts
    from openexecutive.workflows.paused_owner import STARTS_PAUSED, start_refusal

    assert start_refusal("mail_digest") is None
    people_store.suspend_person(setup.owner, by="directory", db_path=setup.path)
    assert start_refusal("mail_digest") == STARTS_PAUSED
    # Run again: refused before anything is queued or the card closed.
    cadenced = SimpleNamespace(name="mail_digest", title="Mail digest", is_active=True, cadence="0 8 * * 1",
                               cadence_person_id=setup.owner)
    monkeypatch.setattr(dynamic_store, "get_definition", lambda name: cadenced)
    monkeypatch.setattr(failure_alerts, "_has_failure_card", lambda run_id: True)
    with pytest.raises(failure_alerts.RerunRefused) as refused:
        failure_alerts.rerun_target({"run_id": "r-1", "status": "error", "workflow_name": "mail_digest"})
    assert refused.value.args[0] == 409 or getattr(refused.value, "status", None) == 409
    assert "suspended" in str(refused.value.args)
    # From chat.
    monkeypatch.setattr(workflow_run_tools, "_principal_only_refusal", lambda name, wf: None)
    monkeypatch.setattr("openexecutive.delegation.lockdown.outside_reach_refusal", lambda tool: None)
    out = asyncio.run(workflow_run_tools.handle_run_workflow({"workflow": "mail_digest", "inputs": {}}))
    assert "suspended" in out and setup.ran == []
