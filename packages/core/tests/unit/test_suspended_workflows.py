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
