"""A workflow run's document is shared by link only when no ERPNext read
outside someone's own turn fell inside the run (audit.erpnext_reads):
both directions, a run from before the record, a run still going, and
every way the record can't be read."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from openexecutive.audit import erpnext_reads
from openexecutive.orchestrator import artifact_shares, erpnext_caller
from openexecutive.orchestrator.session import Session
from openexecutive.workflows import persistence as wf


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from openexecutive.memory import episodic

    path = tmp_path / "episodic.db"
    wf.initialize_runs_db(path)
    monkeypatch.setattr(wf, "DB_PATH", path)
    monkeypatch.setattr(episodic, "DB_PATH", path)
    monkeypatch.setattr(erpnext_reads, "_UNRECORDED", [])
    return path


def _run(run_id: str, *, read: Any = None, finish: bool = True) -> str:
    """A run that does ``read()`` while it goes, then finishes."""
    wf.create_run(run_id, "board_prep", "Deck", {})
    if read is not None:
        read()
    if finish:
        wf.complete_run(run_id, "# Deck")
    return run_id


def test_a_run_with_no_erpnext_read_can_be_shared(db: Path) -> None:
    erpnext_reads.start_recording()
    run = _run("r1")
    assert erpnext_reads.run_read_erpnext(run) is False
    assert not artifact_shares.built_on_erp(f"run:{run}")


@pytest.mark.parametrize("session", [None, Session(unattended=True), Session(), Session(from_mcp_client=True)])
def test_a_read_outside_someones_own_turn_marks_the_run(db: Path, session: Any) -> None:
    erpnext_reads.start_recording()
    run = _run("r2", read=lambda: erpnext_reads.note_outside_read(session))
    assert erpnext_reads.run_read_erpnext(run) is True
    assert artifact_shares.built_on_erp(f"run:{run}")


def test_a_read_on_someones_own_turn_doesnt_mark_a_run_but_a_workflow_step_does(db: Path) -> None:
    """A chat's own read is tied to that chat (Session.read_erpnext); a
    workflow step's read counts whatever session it runs under."""
    erpnext_reads.start_recording()
    chat = Session(from_web_chat=True)
    run = _run("r3", read=lambda: erpnext_reads.note_outside_read(chat))
    assert erpnext_reads.run_read_erpnext(run) is False

    def step() -> None:
        with erpnext_caller.workflow_calls():
            erpnext_reads.note_outside_read(chat)

    assert erpnext_reads.run_read_erpnext(_run("r4", read=step)) is True


def test_a_read_after_the_run_doesnt_mark_it(db: Path) -> None:
    erpnext_reads.start_recording()
    run = _run("r5")
    erpnext_reads.note_outside_read(None)
    # Archiving it later updates the row: the window grows, and fails closed.
    assert erpnext_reads.run_read_erpnext(run) is False


def test_a_run_from_before_the_record_counts_as_reading(db: Path) -> None:
    run = _run("r6")
    erpnext_reads.start_recording()
    assert erpnext_reads.run_read_erpnext(run) is True


def test_a_run_still_going_or_unknown_counts_as_reading(db: Path) -> None:
    erpnext_reads.start_recording()
    assert erpnext_reads.run_read_erpnext(_run("r7", finish=False)) is True
    assert erpnext_reads.run_read_erpnext("no-such-run") is True


def test_a_read_that_couldnt_be_written_marks_the_runs_around_it(
    db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    erpnext_reads.start_recording()

    def unwritable() -> Any:
        raise OSError("disk full")

    def read() -> None:
        with monkeypatch.context() as m:
            m.setattr(erpnext_reads, "_reads_conn", unwritable)
            erpnext_reads.note_outside_read(None)

    assert erpnext_reads.run_read_erpnext(_run("r8", read=read)) is True


def test_an_unreadable_record_refuses_the_share(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    erpnext_reads.start_recording()
    run = _run("r9")

    def unreadable() -> Any:
        raise OSError("database is locked")

    monkeypatch.setattr(erpnext_reads, "_reads_conn", unreadable)
    with pytest.raises(OSError):
        erpnext_reads.run_read_erpnext(run)
    assert artifact_shares.built_on_erp(f"run:{run}")
