"""A workflow run's document is shared by link only when no ERPNext read
outside someone's own turn fell inside the run (audit.erpnext_reads):
both directions, a run from before the record, a run still going, and
every way the record can't be read."""
from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from openexecutive.audit import erpnext_reads
from openexecutive.orchestrator import artifact_shares, erpnext_caller
from openexecutive.orchestrator.schedule_tools import current_session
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
    # No conversation in these tests read ERPNext unless it says so.
    monkeypatch.setattr(erpnext_reads, "session_read_erpnext", lambda _sid: False)
    monkeypatch.setattr(erpnext_reads, "_left_a_draft_card", lambda _sid: False)
    return path


@contextlib.contextmanager
def _turn(session: Any) -> Iterator[None]:
    token = current_session.set(session)
    try:
        yield
    finally:
        current_session.reset(token)


CLEAN_CHAT = Session(session_id="c-clean", from_web_chat=True)


def _run(run_id: str, *, read: Any = None, finish: bool = True, started_by: Any = CLEAN_CHAT) -> str:
    """A run started by ``started_by``'s turn that does ``read()`` while it
    goes, then finishes."""
    with _turn(started_by):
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


@pytest.mark.parametrize("started_by", [
    Session(session_id="c-read", from_web_chat=True, read_erpnext=True),  # a chat that read ERPNext
    Session(session_id="c-run", unattended=True),  # a run nobody watches
    Session(session_id="c-code"),  # a session code builds for itself
    Session(session_id="c-app", from_web_chat=True, from_mcp_client=True),  # another AI app
    None,  # a scheduled run: its inputs were written in some earlier turn
])
def test_what_a_run_is_given_counts_unless_a_clean_chat_gave_it(db: Path, started_by: Any) -> None:
    """Its inputs come from the starting turn's context, which may restate
    ERPNext figures read before the run began."""
    erpnext_reads.start_recording()
    assert erpnext_reads.run_read_erpnext(_run("s1", started_by=started_by)) is True


def test_an_answer_from_a_chat_that_read_erpnext_marks_a_waiting_run(db: Path) -> None:
    erpnext_reads.start_recording()
    run = _run("w1", finish=False)
    with wf._get_conn(wf._resolve(None)) as conn:
        conn.execute("UPDATE workflow_runs SET status = 'awaiting_human' WHERE run_id = ?", (run,))
    with _turn(Session(session_id="c-read2", from_web_chat=True, read_erpnext=True)):
        assert wf.store_resolution(run, "{}")
    wf.complete_run(run, "# Deck")
    assert erpnext_reads.run_read_erpnext(run) is True


def test_a_read_that_cant_be_written_says_so(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The gateway refuses an ERPNext call whose read can't be written down
    (orchestrator.mcp_gateway), so no run around it can look clean."""
    def unwritable() -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(erpnext_reads, "_reads_conn", unwritable)
    assert erpnext_reads.note_outside_read(None) is False
    assert erpnext_reads.note_outside_read(CLEAN_CHAT) is True  # nothing to write for a chat's own read


def test_a_run_whose_start_cant_be_recorded_isnt_kept(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its inputs may restate ERPNext figures: with no record of that, the
    run isn't started at all, and an answer to a waiting run isn't stored."""
    erpnext_reads.start_recording()
    waiting = _run("w2", finish=False)
    with wf._get_conn(wf._resolve(None)) as conn:
        conn.execute("UPDATE workflow_runs SET status = 'awaiting_human' WHERE run_id = ?", (waiting,))

    def unwritable() -> Any:
        raise OSError("database is locked")

    monkeypatch.setattr(erpnext_reads, "_reads_conn", unwritable)
    with _turn(Session(session_id="c-read3", from_web_chat=True, read_erpnext=True)):
        with pytest.raises(wf.RunInputNotRecorded):
            wf.create_run("n1", "board_prep", "Deck", {})
        with pytest.raises(wf.RunInputNotRecorded):
            wf.store_resolution(waiting, "{}")
    assert wf.get_run("n1") is None
    assert wf.get_run(waiting)["status"] == "awaiting_human"  # type: ignore[index]


def test_every_read_outside_a_turn_is_refused_when_it_cant_be_written() -> None:
    """A read whose record can't be written (note_outside_read -> False)
    gives no answer at every place that marks one, not only the gateway:
    an in-memory fallback is lost on restart and unseen by other workers."""
    import ast

    import openexecutive

    root = Path(openexecutive.__file__).parent
    calls = 0
    for path in sorted(root.rglob("*.py")):
        if path.name == "erpnext_reads.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        guarded = {
            id(node.test.operand)
            for node in ast.walk(tree)
            if isinstance(node, ast.If) and isinstance(node.test, ast.UnaryOp) and isinstance(node.test.op, ast.Not)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "note_outside_read":
                calls += 1
                assert id(node) in guarded, f"{path.relative_to(root)}:{node.lineno} ignores whether the read was kept"
    assert calls >= 8  # the gateway and the seven other places
