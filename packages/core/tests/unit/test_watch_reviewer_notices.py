"""A watch job's notice reaches the job's reviewer on their own Home.

The runner leaves a job's notices private, routed to the reviewer
``watch.cards.route`` names (Settings: "The reviewer sees this job's
notices"). Home showed a teammate a private alert only when it named them
(an ERPNext credit hold), so the reviewer never saw them. Now a notice
routed to its job's current reviewer is on their Home, and they may clear
it (ack, snooze, reopen); nobody else gains anything, and the principal's
board is as before.
"""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.alerts import store as alert_store
from openexecutive.alerts.models import NEEDS_FYI, PRIVATE_ALERT_TAG
from openexecutive.api.routes import alerts as alerts_route
from openexecutive.api.routes import today as today_route
from openexecutive.briefing import home_rules
from openexecutive.briefing import narrative as briefing_narrative
from openexecutive.people import store as people_store
from openexecutive.watch import cards, registry, runner
from openexecutive.watch import settings as watch_settings

from .test_today_route import _setup_isolated_db

JOB = "collections"
PAT, ELLEN, DAN, DEE = "pat@example.com", "ellen@example.com", "dan@example.com", "dee@prospect.example"


@pytest.fixture(autouse=True)
def _no_model(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _empty(**_kwargs: object) -> str:
        return ""

    async def _none(*_a: object, **_k: object) -> None:
        return None

    from openexecutive.people import insights

    monkeypatch.setattr(briefing_narrative, "synthesize_briefing_narrative", _empty)
    monkeypatch.setattr(insights, "generate_person_insight", _none)


@pytest.fixture(autouse=True)
def _routing_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """What ``cards.route`` needs to send a notice to a reviewer at all."""
    monkeypatch.setattr("openexecutive.integrations.erpnext_drafts.teammates_on", lambda: True)
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)


def _notice(db: Path, to: int, finding: str = "SINV-1", *, source: str = runner.SOURCE,
            key: str | None = None) -> int:
    dedup = key or f"private:{runner.dedup_key(JOB, finding)}"
    return alert_store.insert_alert(
        source=source, external_id=f"{dedup}:2026-11-30", severity=runner.NOTICE_SEVERITY,
        headline=f"Collections: {finding}", body="Overdue.", topic_tags=[PRIVATE_ALERT_TAG],
        dedup_key=dedup, routed_to_person_id=to, needs=NEEDS_FYI, db_path=db,
    )


def _review(by: int, reviewer: int | None) -> None:
    job = registry.get(JOB)
    assert job is not None
    watch_settings.save(
        job, enabled=True, settings=None, reviewer_person_id=reviewer, set_reviewer=True,
        configured_by_person_id=by, now=datetime.now(UTC),
    )


@pytest.fixture()
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    db = tmp_path / "home.db"
    _setup_isolated_db(db, monkeypatch)
    monkeypatch.setattr(home_rules, "_WAITING_CARDS", {})
    monkeypatch.setattr("openexecutive.audit.log_event", lambda *a, **kw: None)
    ids = {
        "pat": people_store.upsert_person(full_name="Pat Principal", email=PAT, is_principal=True),
        "ellen": people_store.upsert_person(full_name="Ellen Reviewer", email=ELLEN),
        "dan": people_store.upsert_person(full_name="Dan Other", email=DAN),
        "dee": people_store.upsert_person(full_name="Dee Demo", email=DEE),
    }
    people_store.link_directory(ids["dee"], "kc-dee")
    assert people_store.set_directory_demo(ids["dee"], True)
    _review(ids["pat"], ids["ellen"])
    app = FastAPI()
    app.include_router(today_route.router)
    app.include_router(alerts_route.router)
    return {"db": db, "client": TestClient(app), **ids}


def _home(board: dict[str, Any], email: str) -> set[int]:
    r = board["client"].get("/today", headers={"x-caller-email": email})
    assert r.status_code == 200, r.text
    return {p["alert_id"] for p in r.json()["proposals"]}


def test_the_reviewer_sees_the_jobs_notice_and_no_one_else_does(board: dict[str, Any]) -> None:
    notice = _notice(board["db"], board["ellen"])
    assert notice in _home(board, ELLEN)
    for other in (DAN, DEE, "nobody@elsewhere.example"):
        assert notice not in _home(board, other), other
    # The principal's board is unchanged: they see every private alert.
    assert notice in _home(board, PAT)
    # The shared builds (the brief, the digest, a cached narrative) never do.
    shared = today_route._build_today(include_private=False)
    assert notice not in {p.alert_id for p in shared.proposals}


def test_only_while_they_review_the_job(board: dict[str, Any]) -> None:
    notice = _notice(board["db"], board["ellen"])
    _review(board["pat"], board["dan"])
    assert notice not in _home(board, ELLEN)
    # Dan reviews it now, but it was routed to Ellen: not his either.
    assert notice not in _home(board, DAN)
    _review(board["pat"], None)
    assert notice not in _home(board, ELLEN)


@pytest.mark.parametrize(
    ("source", "key"),
    [
        ("email", None),  # another source's private alert routed to her
        (runner.SOURCE, f"private:failed:{JOB}"),  # a failed run's notice
        (runner.SOURCE, "private:watch:no-such-job:" + "a" * 24),  # no such job
        (runner.SOURCE, f"private:watch:{JOB}:not-a-digest"),
        (runner.SOURCE, f"private:other:{JOB}:" + "a" * 24),
    ],
)
def test_nothing_else_private_reaches_her(board: dict[str, Any], source: str, key: str | None) -> None:
    alert = _notice(board["db"], board["ellen"], source=source, key=key or f"private:mail:{source}")
    assert alert not in _home(board, ELLEN)
    r = board["client"].post(f"/alerts/{alert}/ack", json={"status": "dismissed"}, headers={"x-caller-email": ELLEN})
    assert r.status_code == 404


def test_a_reviewer_who_isnt_an_active_teammate_gets_nothing(board: dict[str, Any]) -> None:
    _review(board["pat"], board["dee"])
    demo = _notice(board["db"], board["dee"], finding="dee")
    assert demo not in _home(board, DEE)
    notice = _notice(board["db"], board["ellen"])
    store_alert = alert_store.get_alert(notice)
    _review(board["pat"], board["ellen"])
    assert cards.reviewer_notice_ids([store_alert], board["ellen"]) == {notice}
    # `active` is derived: an archived or a suspended person isn't.
    for change in ({"archived": True}, {"suspended": True}, {"kind": "contact"}):
        person = people_store.get_person(board["ellen"])
        assert person is not None
        changed = person.model_copy(update=change)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(people_store, "get_person", lambda _pid, _p=changed: _p)
            assert cards.reviewer_notice_ids([store_alert], board["ellen"]) == set(), change
    assert cards.reviewer_notice_ids([], board["ellen"]) == set()
    assert cards.reviewer_notice_ids([object()], None) == set()


def test_not_when_routing_wouldnt_send_it_to_her(board: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """``route`` sends a run to the principal with teammates' drafts or signed
    callers off, or when the reviewer set the job up; so does Home, for the
    notices left before too."""
    notice = _notice(board["db"], board["ellen"])
    assert notice in _home(board, ELLEN)
    for switch in ("openexecutive.integrations.erpnext_drafts.teammates_on", "openexecutive.api.caller.signing_on"):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(switch, lambda: False)
            assert notice not in _home(board, ELLEN), switch
    _review(board["ellen"], board["ellen"])
    assert notice not in _home(board, ELLEN)


def test_the_model_cant_raise_an_alert_as_a_watch_job() -> None:
    """create_alert stores the model's "watch" as executive_watch, so no
    model-raised alert passes for a job's notice or coalesces into one."""
    from openexecutive.orchestrator import alert_tools

    for said in ("watch", " Watch "):
        assert alert_tools._source({"source": said}) != runner.SOURCE
    assert alert_tools._source({"source": "watch"}) == "executive_watch"


def test_the_reviewer_clears_it_and_nobody_else_can(board: dict[str, Any]) -> None:
    client = board["client"]
    notice = _notice(board["db"], board["ellen"])

    def post(path: str, body: Any, email: str) -> int:
        return int(client.post(path, json=body, headers={"x-caller-email": email}).status_code)

    for email in (DAN, DEE):
        assert post(f"/alerts/{notice}/ack", {"status": "dismissed"}, email) == 404
        assert post(f"/alerts/{notice}/snooze", {"until": None}, email) == 404
    # Clearing only: the routes that act on a card still don't open it.
    assert post(f"/alerts/{notice}/approve", {}, ELLEN) == 404
    assert post(f"/alerts/{notice}/answer", {"answer": "x"}, ELLEN) == 404
    assert post(f"/alerts/{notice}/snooze", {"until": None}, ELLEN) == 200
    # "read" would take it off the principal's Home with no reopen: dismiss only.
    assert post(f"/alerts/{notice}/ack", {"status": "read"}, ELLEN) == 403
    assert post(f"/alerts/{notice}/ack", {"status": "dismissed"}, ELLEN) == 200
    stored = alert_store.get_alert(notice)
    assert stored is not None and stored.status == "dismissed"
    assert post(f"/alerts/{notice}/reopen", {}, ELLEN) == 200


def test_a_settings_read_that_fails_shows_nothing(board: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    notice = _notice(board["db"], board["ellen"])

    def broken(_job: str, **_kw: Any) -> Any:
        raise RuntimeError("settings unreadable")

    monkeypatch.setattr(watch_settings, "get_row", broken)
    assert notice not in _home(board, ELLEN)
