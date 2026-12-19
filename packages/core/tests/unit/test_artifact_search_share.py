"""Documents page search (`GET /artifacts?q=`) and Share by link
(`orchestrator/artifact_shares.py`, the share routes, `/shared-documents`).

Route handlers are called directly, as in test_artifact_routes.py, against
one temp SQLite file holding the alerts and workflow_runs tables.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException, Response

from openexecutive.alerts import store as alerts_store
from openexecutive.api.routes import artifacts as artifacts_route
from openexecutive.orchestrator import artifact_records, artifact_shares
from openexecutive.orchestrator.artifact_records import Viewer
from openexecutive.workflows import persistence as wf_persistence

PRINCIPAL = Viewer(person_id=1, is_principal=True)
TEAMMATE = Viewer(person_id=2)
OTHER = Viewer(person_id=3)
_REQ: Any = object()


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    db_path = tmp_path / "episodic.db"
    alerts_store.initialize_db(db_path)
    wf_persistence.initialize_runs_db(db_path)
    monkeypatch.setattr(alerts_store, "DB_PATH", db_path)
    monkeypatch.setattr(wf_persistence, "DB_PATH", db_path)
    # The record of ERPNext reads outside a turn (audit.erpnext_reads).
    from openexecutive.memory import episodic

    monkeypatch.setattr(episodic, "DB_PATH", db_path)
    who: dict[str, Any] = {"viewer": PRINCIPAL, "left": set(), "demo": set(), "path": db_path}
    monkeypatch.setattr(artifacts_route, "_viewer", lambda request: who["viewer"])
    # The roster: 1 is the principal, 2 and 3 teammates; "left" are archived.
    by_id = {1: PRINCIPAL, 2: TEAMMATE, 3: OTHER}
    monkeypatch.setattr(
        "openexecutive.people.store.get_person",
        lambda pid: SimpleNamespace(
            archived=pid in who["left"], active=pid not in who["left"],
            is_principal=by_id[pid].is_principal, demo=pid in who["demo"],
        )
        if pid in by_id else None,
    )

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr("openexecutive.orchestrator.artifact_tools.unindex_artifact", _noop)
    audited: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "openexecutive.audit.log_event",
        lambda event_type, summary, **kw: audited.append((event_type, kw)),
    )
    who["audited"] = audited
    return who


def _draft(db: dict[str, Any], key: str, headline: str, body: str, **kw: Any) -> str:
    aid = alerts_store.insert_alert(
        source="artifact", external_id=key, severity="medium", headline=headline,
        body=body, topic_tags=["artifact"], db_path=db["path"], **kw,
    )
    assert aid is not None
    return f"alert:{aid}"


def _run(db: dict[str, Any], run_id: str, name: str, title: str, body: str) -> str:
    wf_persistence.create_run(run_id, name, title, {}, db_path=db["path"])
    wf_persistence.complete_run(run_id, body, db_path=db["path"])
    return f"run:{run_id}"


async def _ids(q: str, archived: bool = False) -> set[str]:
    res = await artifacts_route.list_artifacts(_REQ, archived=archived, q=q)
    return {a.id for a in res["artifacts"]}


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


async def test_search_matches_title_text_and_source(db: dict[str, Any]) -> None:
    memo = _draft(db, "a1", "Board memo", "We respond to the price cut.")
    plan = _draft(db, "a2", "Hiring plan", "Two engineers in Q1.")
    watch = _run(db, "r1", "weekly_fleet_pricing_watch", "Week of Sept 28", "Prices held.")

    assert await _ids("board") == {memo}
    assert await _ids("PRICE CUT") == {memo}  # any case, text
    assert await _ids("engineers q1") == {plan}  # every word, any order
    assert await _ids("fleet pricing") == {watch}  # workflow name as words
    assert await _ids("") == {memo, plan, watch}  # empty = everything
    assert await _ids("board engineers") == set()


async def test_search_finds_letters_beyond_a_to_z_as_typed(db: dict[str, Any]) -> None:
    uber = _draft(db, "a1", "Über plan", "Résumé review")
    assert await _ids("Über") == {uber}
    assert await _ids("Résumé") == {uber}


async def test_search_escapes_like_wildcards(db: dict[str, Any]) -> None:
    _draft(db, "a1", "Plain", "nothing special")
    pct = _draft(db, "a2", "Margin", "Up 40% this year")
    assert await _ids("%") == {pct}
    assert await _ids("_") == set()


async def test_search_stays_within_what_the_caller_sees(db: dict[str, Any]) -> None:
    theirs = _draft(db, "a1", "Secret memo", "private", owner_person_id=2)
    mine = _draft(db, "a2", "Secret plan", "mine")
    assert await _ids("secret") == {mine}
    db["viewer"] = TEAMMATE
    assert await _ids("secret") == {theirs}


async def test_search_respects_the_archive_view(db: dict[str, Any]) -> None:
    cid = _draft(db, "a1", "Old memo", "text")
    await artifacts_route.archive_artifact(cid, _REQ)
    assert await _ids("memo") == set()
    assert await _ids("memo", archived=True) == {cid}


# ---------------------------------------------------------------------------
# Share by link
# ---------------------------------------------------------------------------


def _key(path: str) -> str:
    assert path.startswith("/shared/")
    return path.removeprefix("/shared/")


async def test_share_open_copy_and_stop(db: dict[str, Any]) -> None:
    cid = _draft(db, "a1", "Board memo", "## Plan\n\nHold the price.")
    res = await artifacts_route.share_artifact(cid, _REQ)
    key = _key(res["share_path"])
    assert artifact_shares.KEY_PATTERN.fullmatch(key)
    # Asking again answers the same link (Copy).
    assert (await artifacts_route.share_artifact(cid, _REQ))["share_path"] == res["share_path"]

    listed = {a.id: a for a in (await artifacts_route.list_artifacts(_REQ))["artifacts"]}
    assert listed[cid].can_share is True
    assert listed[cid].share_path == res["share_path"]

    response = Response()
    doc = await artifacts_route.shared_document(key, response)
    assert doc.title == "Board memo"
    assert "Hold the price." in doc.body
    assert set(doc.model_dump()) == {"title", "format", "format_label", "created_at", "body"}
    assert response.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert response.headers["Cache-Control"] == "no-store"

    await artifacts_route.stop_sharing_artifact(cid, _REQ)
    with pytest.raises(HTTPException) as exc:
        await artifacts_route.shared_document(key, Response())
    assert exc.value.status_code == 404
    listed = {a.id: a for a in (await artifacts_route.list_artifacts(_REQ))["artifacts"]}
    assert listed[cid].share_path is None


async def test_two_shares_at_once_make_one_link(db: dict[str, Any]) -> None:
    import asyncio

    cid = _draft(db, "a1", "Board memo", "text")
    keys = await asyncio.gather(*(
        asyncio.to_thread(artifact_shares.share, cid, viewer=PRINCIPAL) for _ in range(8)
    ))
    assert len(set(keys)) == 1


@pytest.mark.parametrize("bad", ["", "short", "x" * 31 + "!", "../../etc/passwd" + "a" * 16])
async def test_malformed_or_unknown_keys_are_not_found(db: dict[str, Any], bad: str) -> None:
    with pytest.raises(HTTPException) as exc:
        await artifacts_route.shared_document(bad, Response())
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException):
        await artifacts_route.shared_document("a" * 32, Response())


async def test_archive_pauses_the_link_and_delete_ends_it(db: dict[str, Any]) -> None:
    cid = _draft(db, "a1", "Memo", "text")
    key = _key((await artifacts_route.share_artifact(cid, _REQ))["share_path"])
    await artifacts_route.archive_artifact(cid, _REQ)
    with pytest.raises(HTTPException):
        await artifacts_route.shared_document(key, Response())
    await artifacts_route.restore_artifact(cid, _REQ)
    assert (await artifacts_route.shared_document(key, Response())).title == "Memo"
    await artifacts_route.delete_artifact(cid, _REQ)
    assert artifact_shares.share_keys([cid]) == {}


async def test_archived_document_cannot_be_shared(db: dict[str, Any]) -> None:
    cid = _draft(db, "a1", "Memo", "text")
    await artifacts_route.archive_artifact(cid, _REQ)
    with pytest.raises(HTTPException) as exc:
        await artifacts_route.share_artifact(cid, _REQ)
    assert exc.value.status_code == 409


async def test_link_documents_keep_their_own_sharing(db: dict[str, Any]) -> None:
    cid = _draft(
        db, "a1", "Q4 plan", "A doc", artifact_format="link",
        artifact_url="https://docs.example.com/d/1",
    )
    listed = {a.id: a for a in (await artifacts_route.list_artifacts(_REQ))["artifacts"]}
    assert listed[cid].can_share is False
    with pytest.raises(HTTPException) as exc:
        await artifacts_route.share_artifact(cid, _REQ)
    assert exc.value.status_code == 409


async def test_who_may_share(db: dict[str, Any]) -> None:
    team_run = _run(db, "r1", "board_prep", "Deck", "# Deck")
    teammates = _draft(db, "a1", "Their memo", "text", owner_person_id=2)

    # A teammate can open the team's run but not share it.
    db["viewer"] = TEAMMATE
    listed = {a.id: a for a in (await artifacts_route.list_artifacts(_REQ))["artifacts"]}
    assert listed[team_run].can_share is False
    with pytest.raises(HTTPException) as exc:
        await artifacts_route.share_artifact(team_run, _REQ)
    assert exc.value.status_code == 404
    # Their own draft, they can.
    assert listed[teammates].can_share is True
    await artifacts_route.share_artifact(teammates, _REQ)

    # Someone else can't see it, so can't share or stop it.
    db["viewer"] = OTHER
    for call in (artifacts_route.share_artifact, artifacts_route.stop_sharing_artifact):
        with pytest.raises(HTTPException) as exc:
            await call(teammates, _REQ)
        assert exc.value.status_code == 404
    assert artifact_shares.share_keys([teammates]) != {}

    # The principal may share the team's documents, but a run's never: which
    # runs read ERPNext isn't recorded.
    db["viewer"] = PRINCIPAL
    with pytest.raises(HTTPException) as refused:
        await artifacts_route.share_artifact(team_run, _REQ)
    assert refused.value.status_code == 409
    # A teammate who can open it sees no link.
    db["viewer"] = TEAMMATE
    listed = {a.id: a for a in (await artifacts_route.list_artifacts(_REQ))["artifacts"]}
    assert listed[team_run].can_share is False and listed[team_run].share_path is None


async def test_a_malformed_id_is_a_bad_request(db: dict[str, Any]) -> None:
    for call in (artifacts_route.share_artifact, artifacts_route.stop_sharing_artifact):
        with pytest.raises(HTTPException) as exc:
            await call("not-an-id", _REQ)
        assert exc.value.status_code == 400


async def test_link_ends_when_its_sharer_leaves(db: dict[str, Any]) -> None:
    db["viewer"] = TEAMMATE
    cid = _draft(db, "a1", "Their memo", "text", owner_person_id=2)
    key = _key((await artifacts_route.share_artifact(cid, _REQ))["share_path"])
    assert (await artifacts_route.shared_document(key, Response())).title == "Their memo"
    db["left"].add(2)
    with pytest.raises(HTTPException):
        await artifacts_route.shared_document(key, Response())
    # Ended, not paused: coming back doesn't bring the old link back.
    db["left"].discard(2)
    with pytest.raises(HTTPException):
        await artifacts_route.shared_document(key, Response())
    assert artifact_shares.share_keys([cid]) == {}
    # Sharing again makes a new link.
    again = _key((await artifacts_route.share_artifact(cid, _REQ))["share_path"])
    assert again != key


async def test_a_busy_people_list_doesnt_end_a_link(db: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3

    cid = _draft(db, "a1", "Memo", "text")
    key = _key((await artifacts_route.share_artifact(cid, _REQ))["share_path"])

    def locked(pid: int) -> Any:
        raise sqlite3.OperationalError("database is locked")

    from openexecutive.people import store as people_store

    on_roster = people_store.get_person
    monkeypatch.setattr(people_store, "get_person", locked)
    with pytest.raises(HTTPException):
        await artifacts_route.shared_document(key, Response())
    assert artifact_shares.share_keys([cid]) == {cid: key}
    monkeypatch.setattr(people_store, "get_person", on_roster)
    assert (await artifacts_route.shared_document(key, Response())).title == "Memo"


async def test_a_new_principal_gets_a_new_link(db: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    run = _draft(db, "r1", "Deck", "# Deck")  # the team's: the principal shares it
    old = _key((await artifacts_route.share_artifact(run, _REQ))["share_path"])
    successor = Viewer(person_id=3, is_principal=True)
    db["viewer"] = successor
    new = _key((await artifacts_route.share_artifact(run, _REQ))["share_path"])
    assert new != old
    with pytest.raises(HTTPException):
        await artifacts_route.shared_document(old, Response())


async def test_share_and_stop_are_audited(db: dict[str, Any]) -> None:
    db["viewer"] = TEAMMATE
    cid = _draft(db, "a1", "Their memo", "text", owner_person_id=2)
    await artifacts_route.share_artifact(cid, _REQ)
    await artifacts_route.share_artifact(cid, _REQ)  # asking again is not a new share
    await artifacts_route.stop_sharing_artifact(cid, _REQ)
    await artifacts_route.stop_sharing_artifact(cid, _REQ)  # nothing left to stop
    events = [(e, kw["details"]["artifact_id"], kw["private_to_person"]) for e, kw in db["audited"]]
    assert events == [("document_shared", cid, 2), ("document_share_stopped", cid, 2)]


async def test_a_revision_is_not_on_the_old_link(db: dict[str, Any]) -> None:
    first = _draft(db, "a1", "Memo v1", "first text")
    key = _key((await artifacts_route.share_artifact(first, _REQ))["share_path"])
    _draft(db, "a2", "Memo v2", "second text", supersedes_id=first)
    doc = await artifacts_route.shared_document(key, Response())
    assert "first text" in doc.body


def test_record_loader_is_unchanged_for_viewers(db: dict[str, Any]) -> None:
    cid = _draft(db, "a1", "Memo", "text", owner_person_id=2)
    with pytest.raises(artifact_records.ArtifactNotFound):
        artifact_records.load_artifact(cid, viewer=PRINCIPAL)


async def test_reading_links_never_writes(db: dict[str, Any]) -> None:
    import sqlite3

    _draft(db, "a1", "Memo", "text")
    await artifacts_route.list_artifacts(_REQ)
    with pytest.raises(HTTPException):
        await artifacts_route.shared_document("a" * 32, Response())
    assert artifact_shares.forget("alert:1") is False
    with sqlite3.connect(db["path"]) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "artifact_shares" not in tables


async def test_a_document_made_from_erp_data_is_never_shared(
    db: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document made from ERP files or an ERP job (orchestrator.erp_files)
    isn't shared by link, and a link made before it was tied to ERP data
    stops working. An error reading that is a refusal too."""
    from openexecutive.orchestrator import erp_files

    cid = _draft(db, "a1", "Board memo", "text")
    shared = await artifacts_route.share_artifact(cid, _REQ)
    key = _key(shared["share_path"])
    monkeypatch.setattr(erp_files, "made_from_erp", lambda artifact_id: artifact_id == cid)
    with pytest.raises(HTTPException) as exc:
        await artifacts_route.share_artifact(cid, _REQ)
    assert exc.value.status_code == 409 and "ERP data" in exc.value.detail
    with pytest.raises(HTTPException) as gone:
        await artifacts_route.shared_document(key, Response())
    assert gone.value.status_code == 404

    def broken(_artifact_id: str) -> bool:
        raise RuntimeError("db gone")

    other = _draft(db, "a2", "Plan", "text")
    monkeypatch.setattr(erp_files, "made_from_erp", broken)
    with pytest.raises(HTTPException) as refused:
        await artifacts_route.share_artifact(other, _REQ)
    assert refused.value.status_code == 409


async def test_a_run_from_before_the_record_is_never_shared(db: dict[str, Any]) -> None:
    """A run that started before ERPNext reads outside a turn were recorded
    can't show it read none, so its document isn't shared by link
    (audit.erpnext_reads.run_read_erpnext)."""
    run = _run(db, "r9", "board_prep", "Deck", "# Deck")
    with pytest.raises(HTTPException) as exc:
        await artifacts_route.share_artifact(run, _REQ)
    assert exc.value.status_code == 409 and "ERP data" in exc.value.detail


async def test_an_erp_check_that_errors_on_open_keeps_the_link(
    db: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A check that can't be read just now refuses that open but doesn't end
    the link: a busy database never deletes a share."""
    from openexecutive.orchestrator import erp_files

    cid = _draft(db, "a7", "Plan", "text")
    key = _key((await artifacts_route.share_artifact(cid, _REQ))["share_path"])

    def broken(_artifact_id: str) -> bool:
        raise RuntimeError("database is locked")

    real = erp_files.made_from_erp
    monkeypatch.setattr(erp_files, "made_from_erp", broken)
    with pytest.raises(HTTPException):
        await artifacts_route.shared_document(key, Response())
    assert artifact_shares.share_keys([cid]) == {cid: key}
    monkeypatch.setattr(erp_files, "made_from_erp", real)
    assert (await artifacts_route.shared_document(key, Response())).title == "Plan"


# ---------------------------------------------------------------------------
# SHARE_LINKS_ENABLED: one switch for the whole install
# ---------------------------------------------------------------------------


def _logged(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The info lines artifact_shares logs, recorded straight from its logger
    (other tests' logging setup can keep them from pytest's capture)."""
    lines: list[str] = []
    monkeypatch.setattr(
        artifact_shares.logger, "info", lambda msg, *args, **_kw: lines.append(msg % args if args else msg)
    )
    return lines


@pytest.mark.parametrize("off", ["false", "0", "flase", "maybe"])
async def test_links_off_refuses_a_new_link(db: dict[str, Any], monkeypatch: pytest.MonkeyPatch, off: str) -> None:
    monkeypatch.setenv("SHARE_LINKS_ENABLED", off)
    cid = _draft(db, "a1", "Board memo", "text")
    lines = _logged(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        await artifacts_route.share_artifact(cid, _REQ)
    assert exc.value.status_code == 409
    assert exc.value.detail == artifact_shares.SHARE_LINKS_OFF
    assert artifact_shares.share_keys([cid]) == {}
    assert lines == [f"artifact share refused: share links are off (artifact {cid})"]
    assert not [e for e, _ in db["audited"] if e == "document_shared"]


async def test_links_off_hides_share_by_link(db: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    cid = _draft(db, "a1", "Board memo", "text")
    path = (await artifacts_route.share_artifact(cid, _REQ))["share_path"]
    monkeypatch.setenv("SHARE_LINKS_ENABLED", "false")
    listed = {a.id: a for a in (await artifacts_route.list_artifacts(_REQ))["artifacts"]}
    assert listed[cid].can_share is False
    assert listed[cid].share_path is None
    monkeypatch.setenv("SHARE_LINKS_ENABLED", "true")
    listed = {a.id: a for a in (await artifacts_route.list_artifacts(_REQ))["artifacts"]}
    assert listed[cid].can_share is True
    assert listed[cid].share_path == path


async def test_links_off_answers_not_found_and_on_again_brings_them_back(
    db: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    cid = _draft(db, "a1", "Board memo", "Hold the price.")
    key = _key((await artifacts_route.share_artifact(cid, _REQ))["share_path"])
    monkeypatch.setenv("SHARE_LINKS_ENABLED", "false")
    with pytest.raises(HTTPException) as exc:
        await artifacts_route.shared_document(key, Response())
    assert exc.value.status_code == 404
    # Kept, not deleted: the link works again once links are back on.
    assert artifact_shares.share_keys([cid]) == {cid: key}
    monkeypatch.setenv("SHARE_LINKS_ENABLED", "true")
    assert (await artifacts_route.shared_document(key, Response())).title == "Board memo"


async def test_a_new_link_is_logged_once_without_its_key(db: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    cid = _draft(db, "a1", "Board memo", "text")
    lines = _logged(monkeypatch)
    key = artifact_shares.share(cid, viewer=PRINCIPAL)
    # Asking again answers the same link: nothing new is created.
    assert artifact_shares.share(cid, viewer=PRINCIPAL) == key
    assert lines == [f"artifact share created (artifact {cid})"]
    assert key not in " ".join(lines)


def test_links_are_on_unless_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SHARE_LINKS_ENABLED", raising=False)
    assert artifact_shares.links_on() is True
    monkeypatch.setenv("SHARE_LINKS_ENABLED", "0")
    assert artifact_shares.links_on() is False


def test_the_start_up_line_names_only_the_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SHARE_LINKS_ENABLED", raising=False)
    assert artifact_shares.state_line() == "share links: on"
    monkeypatch.setenv("SHARE_LINKS_ENABLED", "false")
    assert artifact_shares.state_line() == "share links: off"


def test_the_api_logs_the_start_up_line() -> None:
    import inspect

    from openexecutive.api import main as api_main

    assert "log_state()" in inspect.getsource(api_main.lifespan)


def test_the_start_up_line_is_written_whatever_the_log_level(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import logging

    monkeypatch.setenv("SHARE_LINKS_ENABLED", "false")
    parent = logging.getLogger("openexecutive")
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    old_level, old_propagate = parent.level, parent.propagate
    parent.addHandler(handler)
    parent.setLevel(logging.ERROR)
    parent.propagate = False
    try:
        artifact_shares.log_state()
    finally:
        parent.removeHandler(handler)
        parent.setLevel(old_level)
        parent.propagate = old_propagate
    assert out.getvalue() == "share links: off\n"


@pytest.mark.parametrize("value", ["true", "TRUE", "1", "yes", "on", " On "])
def test_a_clear_yes_keeps_links_on(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("SHARE_LINKS_ENABLED", value)
    assert artifact_shares.links_on() is True


@pytest.mark.parametrize("value", ["flase", "maybe", "2", "enabled", "  "])
def test_anything_else_set_fails_closed_and_still_starts(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    from openexecutive.config import get_settings

    monkeypatch.setenv("SHARE_LINKS_ENABLED", value)
    assert get_settings().share_links_enabled is False
    assert artifact_shares.state_line() == "share links: off"


def test_a_blank_value_is_unset_and_keeps_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # As for every setting here, an empty value is ignored (env_ignore_empty).
    monkeypatch.setenv("SHARE_LINKS_ENABLED", "")
    assert artifact_shares.links_on() is True


DEMO = Viewer(person_id=2, demo=True)


async def test_a_demo_person_may_neither_share_nor_change(db: dict[str, Any]) -> None:
    cid = _draft(db, "a1", "Their memo", "text", owner_person_id=2)
    db["viewer"] = DEMO
    listed = {a.id: a for a in (await artifacts_route.list_artifacts(_REQ))["artifacts"]}
    # They still see and read their own document.
    assert listed[cid].can_share is False and listed[cid].can_change is False
    assert (await artifacts_route.get_artifact(cid, _REQ)).title == "Their memo"
    with pytest.raises(HTTPException) as exc:
        await artifacts_route.share_artifact(cid, _REQ)
    assert exc.value.status_code == 404
    for call in (artifacts_route.archive_artifact, artifacts_route.delete_artifact):
        with pytest.raises(HTTPException) as refused:
            await call(cid, _REQ)
        assert refused.value.status_code == 403
    assert artifact_shares.share_keys([cid]) == {}

    # Off the demo list, the owner may again.
    db["viewer"] = TEAMMATE
    listed = {a.id: a for a in (await artifacts_route.list_artifacts(_REQ))["artifacts"]}
    assert listed[cid].can_share is True and listed[cid].can_change is True


async def test_can_change_follows_who_may_change(db: dict[str, Any]) -> None:
    team_run = _run(db, "r1", "board_prep", "Deck", "# Deck")
    own = _draft(db, "a1", "Their memo", "text", owner_person_id=2)
    db["viewer"] = TEAMMATE
    listed = {a.id: a for a in (await artifacts_route.list_artifacts(_REQ))["artifacts"]}
    assert listed[own].can_change is True
    assert listed[team_run].can_change is False
    db["viewer"] = PRINCIPAL
    listed = {a.id: a for a in (await artifacts_route.list_artifacts(_REQ))["artifacts"]}
    assert listed[team_run].can_change is True


async def test_a_link_pauses_while_its_sharer_is_on_the_demo_list(db: dict[str, Any]) -> None:
    db["viewer"] = TEAMMATE
    cid = _draft(db, "a1", "Their memo", "text", owner_person_id=2)
    key = _key((await artifacts_route.share_artifact(cid, _REQ))["share_path"])
    db["demo"].add(2)
    with pytest.raises(HTTPException) as exc:
        await artifacts_route.shared_document(key, Response())
    assert exc.value.status_code == 404
    # Paused, not ended: the link is kept, and opens again off the list.
    assert artifact_shares.share_keys([cid]) == {cid: key}
    db["demo"].discard(2)
    assert (await artifacts_route.shared_document(key, Response())).title == "Their memo"


async def test_the_principal_may_stop_any_link(db: dict[str, Any]) -> None:
    db["viewer"] = TEAMMATE
    cid = _draft(db, "a1", "Their memo", "text", owner_person_id=2)
    key = _key((await artifacts_route.share_artifact(cid, _REQ))["share_path"])
    db["demo"].add(2)
    db["audited"].clear()

    # Nobody else may list the links.
    db["viewer"] = DEMO
    with pytest.raises(HTTPException) as exc:
        await artifacts_route.list_share_links(_REQ)
    assert exc.value.status_code == 403

    # The principal can't open the teammate's own document, but sees its
    # link by id (no title) and can stop it.
    db["viewer"] = PRINCIPAL
    with pytest.raises(HTTPException):
        await artifacts_route.get_artifact(cid, _REQ)
    links = (await artifacts_route.list_share_links(_REQ))["links"]
    assert [(link.id, link.shared_by) for link in links] == [(cid, 2)]
    assert set(links[0].model_dump()) == {"id", "shared_by", "created_at"}
    await artifacts_route.stop_sharing_artifact(cid, _REQ)
    assert artifact_shares.share_keys([cid]) == {}
    db["demo"].discard(2)
    with pytest.raises(HTTPException):
        await artifacts_route.shared_document(key, Response())
    # Its audit row names no title and is private to the sharer.
    [(event, kw)] = db["audited"]
    assert event == "document_share_stopped"
    assert kw["private"] is True and kw["private_to_person"] == 2

    # With no link there, it is not found, as before.
    with pytest.raises(HTTPException) as gone:
        await artifacts_route.stop_sharing_artifact(cid, _REQ)
    assert gone.value.status_code == 404


async def test_a_teammate_still_cant_stop_anothers_link(db: dict[str, Any]) -> None:
    db["viewer"] = TEAMMATE
    cid = _draft(db, "a1", "Their memo", "text", owner_person_id=2)
    await artifacts_route.share_artifact(cid, _REQ)
    db["viewer"] = OTHER
    with pytest.raises(HTTPException) as exc:
        await artifacts_route.stop_sharing_artifact(cid, _REQ)
    assert exc.value.status_code == 404
    assert artifact_shares.share_keys([cid]) != {}


def test_an_unreadable_roster_makes_a_demo_viewer(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(pid: int) -> None:
        raise RuntimeError("busy")

    monkeypatch.setattr("openexecutive.people.store.get_person", _boom)
    viewer = artifact_records.viewer_for_person(5)
    assert viewer.demo is True and viewer.is_principal is False
    monkeypatch.setattr(
        "openexecutive.people.store.get_person",
        lambda pid: SimpleNamespace(is_principal=True, active=True, demo=True),
    )
    # The principal is never a demo viewer.
    assert artifact_records.viewer_for_person(1).demo is False


async def test_only_the_principal_lists_the_links(
    db: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openexecutive.api.routes.people.caller_is_principal", lambda request: False)
    for viewer in (TEAMMATE, OTHER, DEMO):
        db["viewer"] = viewer
        with pytest.raises(HTTPException) as exc:
            await artifacts_route.list_share_links(_REQ)
        assert exc.value.status_code == 403
    # A demo person is refused even where the caller check would say yes.
    monkeypatch.setattr("openexecutive.api.routes.people.caller_is_principal", lambda request: True)
    db["viewer"] = DEMO
    with pytest.raises(HTTPException) as refused:
        await artifacts_route.list_share_links(_REQ)
    assert refused.value.status_code == 403


async def test_whoever_may_list_the_links_may_stop_them(
    db: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    db["viewer"] = TEAMMATE
    cid = _draft(db, "a1", "Their memo", "text", owner_person_id=2)
    await artifacts_route.share_artifact(cid, _REQ)
    # The principal as the caller check finds them (no signed-in caller),
    # with no principal flag on the viewer: the same test lists and stops.
    monkeypatch.setattr("openexecutive.api.routes.people.caller_is_principal", lambda request: True)
    db["viewer"] = Viewer(person_id=None)
    assert [link.id for link in (await artifacts_route.list_share_links(_REQ))["links"]] == [cid]
    await artifacts_route.stop_sharing_artifact(cid, _REQ)
    assert artifact_shares.share_keys([cid]) == {}

