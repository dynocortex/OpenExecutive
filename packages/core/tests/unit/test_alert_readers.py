"""A reader group's own copy of an ERPNext alert (oe_connector's
alert readers).

oe_connector sends the principal's event with everything and one more event
per group of readers who may read the same rows, ``readers_only``, with the
principal's key. Here: a kind both apps list names readers
(``ERPNEXT_NAMED_KINDS``); each group's event becomes a private copy of its
own (``alerts.models.READERS_ONLY_TAG``), routed to its first reader and never
to the principal, kept out of every shared read, with that group's evidence;
the principal sees one card per situation; each reader sees only their
group's copy and acts on their own copy of it; and a group's event that names
no one here is dropped, never given to the principal instead.
"""
from __future__ import annotations

import asyncio
import json
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from openexecutive.alerts import dispatcher, pipeline
from openexecutive.alerts import store as alert_store
from openexecutive.alerts.models import (
    PRIVATE_ALERT_TAG,
    READERS_ONLY_TAG,
    AlertChannel,
    AlertEvent,
    AlertSeverity,
    TriageDecision,
    is_readers_only,
    named_people,
)
from openexecutive.api.caller import JtiLedger
from openexecutive.integrations import erpnext_events
from openexecutive.integrations.erpnext_events import ASSERTION_HEADER, PATH

from .test_erpnext_events import _Site
from .test_erpnext_evidence import TABLES

KEY = "ACC-SINV-2026-00012"
PRINCIPALS = {
    "kind": "overdue_receivable", "key": KEY, "title": f"{KEY} is 75 days overdue",
    "text": "Acme Ltd owes 4,100.00 EUR.", "evidence": TABLES,
}


def _group(*users: str, **over: Any) -> dict[str, Any]:
    return {
        "kind": "overdue_receivable", "key": KEY, "title": f"{KEY} is 75 days overdue",
        "text": "Acme Ltd owes a total that includes records you can't see.",
        "for_users": sorted(users), "readers_only": True, **over,
    }


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from openexecutive.agents import triage as triage_module
    from openexecutive.memory import episodic
    from openexecutive.people import registry as people_registry
    from openexecutive.people import store as people_store

    db = tmp_path / "readers.db"
    for module in (alert_store, people_store, episodic):
        monkeypatch.setattr(module, "DB_PATH", db)
    alert_store.initialize_db(db)
    people_store.initialize_db(db)
    principal = people_store.upsert_person(full_name="Pat Principal", is_principal=True, email="pat@co.com")
    sara = people_store.upsert_person(full_name="Sara Sales", email="sara@co.com")
    ben = people_store.upsert_person(full_name="Ben Credit", email="ben@co.com")
    olga = people_store.upsert_person(full_name="Olga Other", email="olga@co.com")
    people_registry.invalidate()

    signer = _Site()
    monkeypatch.setenv("ERPNEXT_PANEL_PUBLIC_KEYS", signer.public_keys)
    monkeypatch.setattr(erpnext_events, "_ledger", JtiLedger())
    monkeypatch.setattr(erpnext_events, "_recent", deque())
    monkeypatch.setattr(erpnext_events, "named_kinds", lambda: frozenset({"credit_hold", "overdue_receivable"}))
    monkeypatch.setattr(pipeline, "_recent_event_ts", deque(maxlen=pipeline._RATE_LIMIT_PER_MIN))
    audited: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "openexecutive.audit.log_event", lambda event, *_a, **k: audited.append((event, k.get("details") or {})),
    )
    scheduled: list[AlertEvent] = []
    monkeypatch.setattr(pipeline, "schedule_evaluation", scheduled.append)
    seen_by_triage: list[list[str]] = []

    # Triage asks for every channel and tries to name someone and mark a copy.
    async def fake_triage(self: Any, event: Any, *, recent_alerts: Any = (), **_: Any) -> TriageDecision:
        seen_by_triage.append([a["headline"] for a in recent_alerts])
        return TriageDecision(
            alert=True, severity=AlertSeverity.HIGH,
            channels=[AlertChannel.PERSISTED, AlertChannel.WEB, AlertChannel.COMPANY_BROADCAST],
            headline=event.subject, body=event.subject, dedup_key="model-key",
            topic_tags=["finance", READERS_ONLY_TAG, f"named:{olga}"],
        )

    monkeypatch.setattr(triage_module.TriageAgent, "triage", fake_triage)
    dispatched: list[list[AlertChannel]] = []
    pushed: list[list[int]] = []

    async def _dispatch(alert: Any, channels: Any, **_: Any) -> None:
        dispatched.append(list(channels))

    async def _push(alert: Any, ids: list[int], **_: Any) -> int:
        pushed.append(list(ids))
        return len(ids)

    monkeypatch.setattr(dispatcher, "dispatch_all", _dispatch)
    monkeypatch.setattr(dispatcher, "push_to_named", _push)
    app = FastAPI()
    app.include_router(erpnext_events.router)
    return SimpleNamespace(
        db=db, principal=principal, sara=sara, ben=ben, olga=olga, client=TestClient(app), signer=signer,
        scheduled=scheduled, dispatched=dispatched, pushed=pushed, audited=audited, seen_by_triage=seen_by_triage,
    )


def _send(world: SimpleNamespace, *events: dict[str, Any]) -> list[int]:
    """Post ``events`` signed, then triage what was scheduled; the ids stored."""
    body = json.dumps({"events": list(events)}).encode()
    reply = world.client.post(
        PATH, content=body, headers={"content-type": "application/json", ASSERTION_HEADER: world.signer.sign(body)},
    )
    assert reply.status_code == 200, reply.text
    ids: list[int] = []
    for event in world.scheduled:
        _, alert_id = asyncio.run(pipeline.evaluate_and_dispatch(event, db_path=world.db))
        if alert_id is not None:
            ids.append(alert_id)
    world.scheduled.clear()
    return ids


def _board(person: int, *, principal: bool = False) -> list[Any]:
    from openexecutive.api.routes.today import _board_alerts
    from openexecutive.orchestrator.artifact_records import viewer_for_person

    alerts = _board_alerts(datetime.now(UTC), include_private=principal, viewer=viewer_for_person(person))
    return [a for a in alerts if a.source == "erpnext"]


def _as(monkeypatch: pytest.MonkeyPatch, person: int) -> object:
    monkeypatch.setattr("openexecutive.api.routes.chat._resolve_caller_person_id", lambda _r: person)
    return object()


def test_one_card_per_situation_for_the_principal_and_one_for_each_reader(world: SimpleNamespace) -> None:
    ids = _send(
        world, PRINCIPALS, _group("sara@co.com"), _group("ben@co.com"), _group("olga@co.com"),
    )
    assert len(ids) == 4
    principals = _board(world.principal, principal=True)
    # The principal's own card only, never a group's copy beside it.
    assert [a.id for a in principals] == [ids[0]]
    assert principals[0].routed_to_person_id == world.principal and not is_readers_only(principals[0])
    assert named_people(principals[0]) == frozenset()
    for person, copy in ((world.sara, ids[1]), (world.ben, ids[2]), (world.olga, ids[3])):
        (mine,) = _board(person)
        # Their own group's copy, routed to them, and nobody else's.
        assert mine.id == copy and mine.routed_to_person_id == person
        assert is_readers_only(mine) and named_people(mine) == {person}
    # The briefs, the review and the reflection read the board with no viewer.
    from openexecutive.api.routes.today import _board_alerts

    assert not [a for a in _board_alerts(datetime.now(UTC), include_private=False, viewer=None) if a.source == "erpnext"]


def test_a_groups_copy_is_stored_private_for_its_readers_only(world: SimpleNamespace) -> None:
    (copy_id,) = _send(world, _group("sara@co.com", "ben@co.com"))
    copy = alert_store.get_alert(copy_id, db_path=world.db)
    assert copy is not None
    assert PRIVATE_ALERT_TAG in copy.topic_tags and READERS_ONLY_TAG in copy.topic_tags
    # The event's readers only: triage's own "named:" tag is dropped.
    assert named_people(copy) == {world.sara, world.ben}
    # Routed to its first reader (the event's users are sorted), never the principal.
    assert copy.routed_to_person_id == world.ben != world.principal
    assert copy.dedup_key == f"private:erpnext:overdue_receivable:{KEY}:readers:{min(world.sara, world.ben)},{max(world.sara, world.ben)}"
    assert copy.needs == "fyi"
    # Stored only, and pushed to the readers' own chats.
    assert world.dispatched == [[AlertChannel.PERSISTED]]
    assert world.pushed == [[world.ben, world.sara]]
    # Its inbound row stays out of the principal's brief.
    (row,) = [d for e, d in world.audited if e == "integration_inbound"]
    assert row["readers_only"] is True and row["in_brief"] is False


def test_triage_writing_the_copy_tag_never_makes_one(world: SimpleNamespace) -> None:
    (alert_id,) = _send(world, PRINCIPALS)
    alert = alert_store.get_alert(alert_id, db_path=world.db)
    assert alert is not None and not is_readers_only(alert) and named_people(alert) == frozenset()
    assert alert.routed_to_person_id == world.principal


def test_triage_of_a_groups_event_never_sees_the_principals_private_alerts(world: SimpleNamespace) -> None:
    alert_store.insert_alert(
        source="email", external_id="m1", severity="high", headline="Private: the CFO is leaving",
        body="b", topic_tags=[PRIVATE_ALERT_TAG], db_path=world.db,
    )
    _send(world, _group("sara@co.com"))
    assert world.seen_by_triage == [[]]


def test_each_group_keeps_its_own_evidence(world: SimpleNamespace) -> None:
    from openexecutive.integrations.erpnext_evidence import evidence_for

    principal_id, sara_id, ben_id = _send(
        world, PRINCIPALS, _group("sara@co.com", evidence=TABLES[:1]), _group("ben@co.com"),
    )

    def shown(alert_id: int) -> Any:
        return evidence_for(alert_store.get_alert(alert_id, db_path=world.db))

    assert shown(principal_id) == TABLES
    assert shown(sara_id) == TABLES[:1]
    # A group sent without evidence shows none, not the principal's.
    assert shown(ben_id) is None


def test_a_groups_event_that_names_no_one_here_is_dropped_whole(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A kind this install doesn't list, an unknown user, no users at all.
    assert _send(
        world,
        _group("sara@co.com", kind="budget_exceeded", key="Acme:Marketing:2026"),
        _group("stranger@else.com"),
        {**_group("sara@co.com"), "for_users": []},
    ) == []
    assert alert_store.list_alerts(db_path=world.db) == []
    assert world.pushed == []


def test_a_groups_event_never_suggests_a_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(erpnext_events, "named_kinds", lambda: frozenset({"credit_hold"}))
    (event,) = erpnext_events.parse_events({"events": [
        {**_group("sara@co.com", kind="credit_hold", key="Acme:SO-1"), "suggest": {"doctype": "Customer"}},
    ]})
    assert event["suggest"] is None and event["readers_only"] is True


@pytest.mark.parametrize("bad", [
    AlertEvent(source="erpnext", external_id="x1", private=True, readers_only=True),
    AlertEvent(source="erpnext", external_id="x2", private=False, readers_only=True, named_person_ids=[2]),
    AlertEvent(source="email", external_id="x3", private=True, readers_only=True, named_person_ids=[2]),
])
def test_the_pipeline_never_gives_a_readerless_copy_to_anyone(world: SimpleNamespace, bad: AlertEvent) -> None:
    decision, alert_id = asyncio.run(pipeline.evaluate_and_dispatch(bad, db_path=world.db))
    assert alert_id is None and decision.reason_if_suppressed == "no_readers"
    assert alert_store.list_alerts(db_path=world.db) == []


def test_each_reader_acts_on_their_own_copy(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.alerts.readers import reader_copies
    from openexecutive.api.routes import alerts as alerts_route

    (copy_id,) = _send(world, _group("sara@co.com", "ben@co.com"))
    request = _as(monkeypatch, world.sara)
    alerts_route.ack_alert(copy_id, alerts_route.AckBody(status="dismissed"), request)  # type: ignore[arg-type]
    assert reader_copies(world.sara) == []
    # One reader's dismiss never clears it for the rest of their group.
    assert [a.id for a in reader_copies(world.ben)] == [copy_id]
    stored = alert_store.get_alert(copy_id, db_path=world.db)
    assert stored is not None and stored.status == "unread"
    alerts_route.reopen_alert(copy_id, request)  # type: ignore[arg-type]
    assert [a.id for a in reader_copies(world.sara)] == [copy_id]

    later = datetime.now(UTC) + timedelta(days=1)
    ben = _as(monkeypatch, world.ben)
    alerts_route.snooze_alert(copy_id, alerts_route.SnoozeBody(until=later), ben)  # type: ignore[arg-type]
    assert reader_copies(world.ben) == []
    assert [a.id for a in reader_copies(world.sara)] == [copy_id]
    assert [e for e, _ in world.audited if e.endswith("_own_copy")] == [
        "alert_dismissed_own_copy", "alert_reopened_own_copy", "alert_snoozed_own_copy",
    ]


def test_a_reader_looks_and_asks_but_approves_nothing(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.api.routes import alerts as alerts_route

    (copy_id,) = _send(world, _group("sara@co.com"))
    request = _as(monkeypatch, world.sara)
    seen = alerts_route._visible_alert(copy_id, request)  # type: ignore[arg-type]
    assert seen.routed_to_person_id == world.sara and seen.status == "unread"
    with pytest.raises(HTTPException) as refused:
        asyncio.run(alerts_route.approve_alert(copy_id, alerts_route.ApproveBody(), request))  # type: ignore[arg-type]
    assert refused.value.status_code == 409


@pytest.mark.parametrize("who", ["principal", "olga"])
def test_nobody_outside_the_group_reaches_its_copy(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, who: str,
) -> None:
    from openexecutive.api.routes import alerts as alerts_route

    (copy_id,) = _send(world, _group("sara@co.com"))
    request = _as(monkeypatch, getattr(world, who))
    for reach in (alerts_route._visible_alert, alerts_route._clearable_alert):
        with pytest.raises(HTTPException) as refused:
            reach(copy_id, request)  # type: ignore[arg-type]
        assert refused.value.status_code == 404


def test_a_reader_who_left_the_team_loses_their_copy(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.alerts.readers import reader_copies
    from openexecutive.api.routes import alerts as alerts_route
    from openexecutive.people import registry as people_registry
    from openexecutive.people import store as people_store

    (copy_id,) = _send(world, _group("sara@co.com"))
    people_store.archive_person(world.sara)
    people_registry.invalidate()
    assert reader_copies(world.sara) == []
    with pytest.raises(HTTPException):
        alerts_route._visible_alert(copy_id, _as(monkeypatch, world.sara))  # type: ignore[arg-type]


def test_a_readers_copy_is_in_their_needs_you(world: SimpleNamespace) -> None:
    from openexecutive.api.routes.today import needs_you_count

    _send(world, PRINCIPALS, _group("sara@co.com"))
    now = datetime.now(UTC)
    assert needs_you_count(world.sara, principal=False, now=now) == 1


def test_a_copy_opens_the_document_its_key_names(world: SimpleNamespace) -> None:
    (copy_id,) = _send(world, _group("sara@co.com"))
    copy = alert_store.get_alert(copy_id, db_path=world.db)
    assert erpnext_events.record_for(copy) == {"doctype": "Sales Invoice", "name": KEY}


def test_this_install_lists_the_kinds_that_may_name_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    assert erpnext_events.named_kinds() == frozenset({"credit_hold"})
    monkeypatch.setenv("ERPNEXT_NAMED_KINDS", "overdue_receivable, credit_hold,not_a_kind")
    assert erpnext_events.named_kinds() == frozenset({"overdue_receivable", "credit_hold"})
    # "none" names no one: a credit hold's readers are dropped, its event kept.
    monkeypatch.setenv("ERPNEXT_NAMED_KINDS", "none")
    assert erpnext_events.named_kinds() == frozenset()
    (event,) = erpnext_events.parse_events({"events": [
        {"kind": "credit_hold", "key": "Acme:SO-1", "title": "SO-1 is held", "for_users": ["sara@co.com"]},
    ]})
    assert event["for_users"] == []


def test_a_key_that_ends_like_a_groups_is_never_taken() -> None:
    events = erpnext_events.parse_events({"events": [
        {**PRINCIPALS, "key": f"{KEY}:readers:5", "evidence": None},
        {**PRINCIPALS, "key": f"{KEY}:named:5,6", "evidence": None},
        {**PRINCIPALS, "evidence": None},
    ]})
    assert [e["key"] for e in events] == [KEY]


def test_no_search_list_or_sweep_reaches_a_copy(world: SimpleNamespace) -> None:
    principal_id, copy_id = _send(world, PRINCIPALS, _group("sara@co.com"))
    assert [a.id for a in alert_store.search_alerts("overdue", db_path=world.db)] == [principal_id]
    assert [a.id for a in alert_store.recent_alerts(db_path=world.db)] == [principal_id]
    # The principal's sweep, by id or by age, never closes a reader's copy.
    swept = alert_store.bulk_set_status(
        "dismissed", alert_ids=[principal_id, copy_id], db_path=world.db,
    )
    assert swept == [principal_id]
    copy = alert_store.get_alert(copy_id, db_path=world.db)
    assert copy is not None and copy.status == "unread"


def test_copies_never_crowd_real_cards_off_the_board(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.alerts.lifecycle import list_live_alerts

    real = alert_store.insert_alert(
        source="email", external_id="m1", severity="medium", headline="Real card", body="b", db_path=world.db,
    )
    for n in range(8):
        alert_store.insert_alert(
            source="erpnext", external_id=f"c{n}", severity="medium", headline=f"Copy {n}", body="b",
            topic_tags=[PRIVATE_ALERT_TAG, READERS_ONLY_TAG, f"named:{world.sara}"],
            dedup_key=f"private:erpnext:overdue_receivable:K{n}:readers:{world.sara}", db_path=world.db,
        )
    assert [a.id for a in list_live_alerts(limit=1, db_path=world.db)] == [real]


def test_a_copy_ages_out_like_any_card(world: SimpleNamespace) -> None:
    from openexecutive.alerts.lifecycle import expire_stale_alerts
    from openexecutive.alerts.readers import reader_copies

    (copy_id,) = _send(world, _group("sara@co.com"))
    assert expire_stale_alerts(now=datetime.now(UTC) + timedelta(days=400), db_path=world.db) == 1
    copy = alert_store.get_alert(copy_id, db_path=world.db)
    assert copy is not None and copy.status == "expired"
    assert reader_copies(world.sara) == []


def test_a_named_alerts_triage_never_sees_the_principals_private_alerts(world: SimpleNamespace) -> None:
    alert_store.insert_alert(
        source="email", external_id="m1", severity="high", headline="Private: the CFO is leaving",
        body="b", topic_tags=[PRIVATE_ALERT_TAG], db_path=world.db,
    )
    # A credit card is written wholly by code: triage never runs on it.
    _send(world, {
        "kind": "credit_hold", "key": "Acme:SO-1", "title": "SO-1 is over its credit limit",
        "for_users": ["sara@co.com"],
    })
    assert world.seen_by_triage == []
    # A named kind that is triaged sees none of the principal's private alerts.
    _send(world, {**PRINCIPALS, "for_users": ["sara@co.com"]})
    assert world.seen_by_triage == [[]]


def test_a_repeat_brings_a_dismissed_copy_back(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.alerts.readers import reader_copies
    from openexecutive.api.routes import alerts as alerts_route

    (copy_id,) = _send(world, _group("sara@co.com"))
    alerts_route.ack_alert(  # type: ignore[arg-type]
        copy_id, alerts_route.AckBody(status="dismissed"), _as(monkeypatch, world.sara),
    )
    assert reader_copies(world.sara) == []
    # Next month's event for the same group folds into the open copy.
    monkeypatch.setattr(erpnext_events.time, "strftime", lambda fmt, *a: "2099-01" if fmt == "%Y-%m" else "x")
    _send(world, _group("sara@co.com"))
    assert [a.id for a in reader_copies(world.sara)] == [copy_id]

