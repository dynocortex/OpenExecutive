# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""Stalled approvals, the person's own side: a calendar out-of-office counts
as away only with their own switch (delegation/calendar_away.py), and a
reader may take an approval on themselves with "I'll take it"
(integrations/erpnext_cover.py): a ToDo for them alone, checked as them,
on their own card, once per approval, closed when the approval no longer
waits or they no longer may act on it."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from openexecutive.delegation import calendar_away
from openexecutive.delegation.gmail import CalendarEvent, parse_google_event
from openexecutive.delegation.outlook import parse_event
from openexecutive.integrations import erpnext_cover
from openexecutive.integrations import erpnext_drafts as drafts
from openexecutive.orchestrator import erpnext_tool_pin
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store
from openexecutive.watch import settings as watch_settings
from openexecutive.watch import takes
from openexecutive.watch.jobs import stalled_approvals as sa
from openexecutive.watch.registry import WatchJob

from ._log_capture import recording
from .test_delegation_tools import db, fresh_turn_state  # noqa: F401
from .test_erpnext_drafts import FakeErpnext, erp, roster  # noqa: F401
from .test_watch_collections import signing  # noqa: F401
from .test_watch_jobs import _alerts, alerts_db, model, triage  # noqa: F401
from .test_watch_stalled_approvals import (  # noqa: F401
    DAY,
    DIGEST,
    HOURS,
    MORGAN,
    NOW,
    SETTINGS,
    TEAM,
    TODAY,
    VECTOR,
    _item,
    _mine,
    _reply,
    _result,
    _run,
    _run_at,
    chat,
    job_on,
    readers_on,
    team,
)

ACTION = VECTOR["result"]["waiting"][0]["action"]
CHECKED = {"ok": True, "doctype": "ToDo", "docstatus": 0, "summary": {}}
CREATED = {"ok": True, "doctype": "ToDo", "name": "todo0001", "docstatus": 0, "already_created": False}
DAY_END = datetime(2026, 12, 2, 18, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fresh_answers() -> Any:
    calendar_away.forget()
    yield
    calendar_away.forget()


# --------------------------------------------------------------------------- #
# The calendar's own out-of-office mark
# --------------------------------------------------------------------------- #


def test_only_the_providers_own_out_of_office_mark_is_read() -> None:
    google = {"id": "e1", "summary": "Anything", "start": {"dateTime": "2026-12-02T08:00:00Z"},
              "end": {"dateTime": "2026-12-02T19:00:00Z"}}
    assert parse_google_event({**google, "eventType": "outOfOffice"}).out_of_office is True  # type: ignore[union-attr]
    assert parse_google_event({**google, "eventType": "default"}).out_of_office is False  # type: ignore[union-attr]
    assert parse_google_event({**google, "summary": "Out of office"}).out_of_office is False  # type: ignore[union-attr]
    outlook = {"id": "e2", "subject": "Anything", "start": {"dateTime": "2026-12-02T08:00:00"},
               "end": {"dateTime": "2026-12-02T19:00:00"}}
    assert parse_event({**outlook, "showAs": "oof"}).out_of_office is True  # type: ignore[union-attr]
    assert parse_event({**outlook, "showAs": "busy", "subject": "OOO"}).out_of_office is False  # type: ignore[union-attr]


class _Titleless:
    """An event whose title can't be read: covers never asks for it."""

    def __init__(self, **kw: Any) -> None:
        self.__dict__.update(kw)

    @property
    def title(self) -> str:
        raise AssertionError("an event's title was read")


def _covers(**kw: Any) -> bool:
    event = _Titleless(**{"out_of_office": True, "all_day": False, **kw})
    return calendar_away.covers(event, now=NOW, day_end=DAY_END, today=TODAY, zone=UTC)


def test_an_out_of_office_counts_only_covering_now_to_the_end_of_working_hours() -> None:
    assert _covers(start="2026-12-02T08:00:00+00:00", end="2026-12-02T18:00:00+00:00")
    assert _covers(start="2026-12-01T08:00:00+00:00", end="2026-12-04T18:00:00+00:00")
    # Ends before the working day does: back later today.
    assert not _covers(start="2026-12-02T08:00:00+00:00", end="2026-12-02T15:00:00+00:00")
    # Starts after now.
    assert not _covers(start="2026-12-02T11:00:00+00:00", end="2026-12-02T18:00:00+00:00")
    # All day, today within it.
    assert _covers(start="2026-12-02", end="2026-12-03", all_day=True)
    assert not _covers(start="2026-12-03", end="2026-12-04", all_day=True)
    # A meeting all day long is never out-of-office.
    assert not _covers(start="2026-12-02T08:00:00+00:00", end="2026-12-02T19:00:00+00:00", out_of_office=False)


class _Mailbox:
    def __init__(self, events: list[Any] | None = None, *, fail: BaseException | None = None, slow: bool = False):
        self.events, self.fail, self.slow, self.calls = events or [], fail, slow, 0

    async def list_events(self, start: datetime, end: datetime, *, max_results: int = 100) -> list[Any]:
        self.calls += 1
        if self.slow:
            await asyncio.sleep(5)
        if self.fail is not None:
            raise self.fail
        return self.events


OOO = CalendarEvent(id="x", title="Dentist, then the Lisbon trip", start="2026-12-02T08:00:00+00:00",
                    end="2026-12-05T18:00:00+00:00", out_of_office=True)


@pytest.fixture
def mailboxes(monkeypatch: pytest.MonkeyPatch) -> dict[str, _Mailbox]:
    boxes: dict[str, _Mailbox] = {}
    monkeypatch.setattr("openexecutive.delegation.gmail.gmail_for", lambda email: boxes[email])
    return boxes


def _who(pid: int, email: str) -> SimpleNamespace:
    return SimpleNamespace(id=pid, email=email)


def test_reads_need_the_switch_keep_the_answer_an_hour_and_stop_at_twenty(
    mailboxes: dict[str, _Mailbox], monkeypatch: pytest.MonkeyPatch,
) -> None:
    switched = {2}
    monkeypatch.setattr(calendar_away, "on", lambda pid: pid in switched)
    mailboxes["a@x.example"] = _Mailbox([OOO])
    mailboxes["b@x.example"] = _Mailbox([OOO])
    people = [_who(2, "a@x.example"), _who(3, "b@x.example")]
    assert asyncio.run(calendar_away.refresh(people, now=NOW, zone=UTC, hours=HOURS)) == 1
    assert (mailboxes["a@x.example"].calls, mailboxes["b@x.example"].calls) == (1, 0)
    assert calendar_away.away_now(people, TODAY) == {2}
    # Kept: no second read within the hour.
    asyncio.run(calendar_away.refresh(people, now=NOW, zone=UTC, hours=HOURS))
    assert mailboxes["a@x.example"].calls == 1
    # Off is off: the kept answer no longer counts.
    switched.clear()
    assert calendar_away.away_now(people, TODAY) == set()
    # At most twenty a run.
    switched.update(range(100, 130))
    many = [_who(n, f"p{n}@x.example") for n in range(100, 130)]
    for p in many:
        mailboxes[p.email] = _Mailbox()
    assert asyncio.run(calendar_away.refresh(many, now=NOW, zone=UTC, hours=HOURS)) == calendar_away.READS_PER_RUN


def test_a_failed_or_slow_read_is_not_away_and_logs_only_the_errors_type(
    mailboxes: dict[str, _Mailbox], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(calendar_away, "READ_TIMEOUT_S", 0.05)
    mailboxes["a@x.example"] = _Mailbox(fail=RuntimeError("token for a@x.example refused: Lisbon"))
    mailboxes["b@x.example"] = _Mailbox([OOO], slow=True)
    with recording(caplog, "openexecutive"):
        for email in mailboxes:
            assert asyncio.run(calendar_away.read_away(_who(2, email), now=NOW, zone=UTC, hours=HOURS)) is False  # noqa: E501
    text = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.INFO)
    assert "RuntimeError" in text and "TimeoutError" in text
    assert "a@x.example" not in text and "Lisbon" not in text


def test_the_switch_counts_only_with_read_my_calendar_and_act_as_me_on_an_install_that_offers_it(
    db: Path, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = roster.teammate
    calendar_away.set_enabled(pid, True, updated_by="test")
    flags = {"calendar": True, "act": True}
    monkeypatch.setattr("openexecutive.delegation.calendar.enabled", lambda _p, **_k: flags["calendar"])
    monkeypatch.setattr("openexecutive.delegation.settings.is_enabled", lambda _p, **_k: flags["act"])
    assert not calendar_away.on(pid)
    monkeypatch.setenv("ERPNEXT_APPROVALS_CALENDAR", "true")
    assert calendar_away.on(pid)
    for off in ("calendar", "act"):
        flags[off] = False
        assert not calendar_away.on(pid)
        flags[off] = True


def test_read_my_calendar_off_turns_the_switch_off(db: Path, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.api.routes import delegation as route

    monkeypatch.setattr(route, "_audit", lambda *_a, **_k: None)
    calendar_away.set_enabled(roster.teammate, True, updated_by="test")
    route._set_calendar(roster.teammate, False)
    assert not calendar_away.stored(roster.teammate)


def test_the_job_counts_a_calendar_out_of_office_as_unavailable_never_saying_why(
    readers_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    chat: list[tuple[int, str]], mailboxes: dict[str, _Mailbox], monkeypatch: pytest.MonkeyPatch,
) -> None:
    people_store.upsert_person(full_name="Morgan Hale", email="morgan@aurora.example", person_id=team.morgan)
    people_registry.invalidate()
    watch_settings.save(readers_on, enabled=True, settings={**SETTINGS, "wait_days": 15}, reviewer_person_id=None,
                        set_reviewer=False, configured_by_person_id=team.principal, now=NOW)
    monkeypatch.setenv("ERPNEXT_APPROVALS_CALENDAR", "true")
    monkeypatch.setattr(calendar_away, "on", lambda pid: pid == team.morgan)
    mailboxes["morgan@aurora.example"] = _Mailbox([OOO])
    erp.replies.append(_reply())
    _run()
    [ellens] = _mine(team.ellen)
    assert "Assigned to Morgan Hale, who is unavailable. You may act on it." in ellens.body
    assert "Dentist" not in ellens.body and "Lisbon" not in ellens.body
    # Turned off: the next run doesn't count it.
    monkeypatch.setattr(calendar_away, "on", lambda pid: False)
    erp.replies.append(_reply())
    _run_at(DAY, "14:00", 14)
    assert _mine(team.ellen) == []


# --------------------------------------------------------------------------- #
# "I'll take it"
# --------------------------------------------------------------------------- #


@pytest.fixture
def takes_on(readers_on: WatchJob, monkeypatch: pytest.MonkeyPatch) -> WatchJob:
    monkeypatch.setenv("ERPNEXT_DRAFT_DOCTYPES", "ToDo, Material Request")
    monkeypatch.setattr("openexecutive.delegation.verified.caller_refusal", lambda caller, email: None)
    monkeypatch.setattr("openexecutive.memory.workspace_settings.get_user_timezone", lambda *_a: UTC)
    monkeypatch.setattr(erpnext_cover, "_today", lambda: TODAY)
    monkeypatch.setattr(erpnext_tool_pin, "DECLARE_WAITING", {n: erpnext_tool_pin.TOOL_DIGESTS[n] for n in ("draft_check", "draft_todo")})
    monkeypatch.setattr("openexecutive.api.caller.caller", lambda _request: None)
    return readers_on


def _as(monkeypatch: pytest.MonkeyPatch, person: int) -> object:
    monkeypatch.setattr("openexecutive.api.routes.chat._resolve_caller_person_id", lambda _r: person)
    return SimpleNamespace(headers={}, state=SimpleNamespace())


def _take(alert_id: int, row: str) -> Any:
    from openexecutive.api.routes import alerts as alerts_route

    return asyncio.run(alerts_route.take_row(alert_id, row, object()))  # type: ignore[arg-type]


def _card(decision_id: int) -> Any:
    from openexecutive.memory.decision_ledger import get_decision_instance

    return get_decision_instance(decision_id)


def test_a_cover_reader_takes_it_on_with_a_todo_for_them_alone_once(
    takes_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    chat: list[tuple[int, str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.api.routes import today

    erp.replies.append(_reply())
    _run()
    [ellens] = _mine(team.ellen)
    [row] = today._reader_rows(ellens, team.ellen) or []
    assert (row.row, row.take, row.card_id) == (DIGEST, True, None)
    _as(monkeypatch, team.ellen)
    erp.replies.append(json.dumps(CHECKED))
    taken = _take(ellens.id, DIGEST)
    assert taken.new
    name, sent = erp.calls[-1]
    assert name == "erpnext__draft_check" and sent["waiting"] == ACTION
    assert sent["fields"] == {
        "description": "Cover the approval of Purchase Order PUR-ORD-2026-00912",
        "allocated_to": "ellen@aurora.example", "date": "2026-12-02",
        "reference_type": "Purchase Order", "reference_name": "PUR-ORD-2026-00912",
    }
    card = _card(taken.decision_id)
    assert card.approver_person_id == team.ellen
    assert drafts._payload(card)["cover"] == {
        "job": sa.JOB_ID, "notice": ellens.dedup_key[len("private:"):], "row": DIGEST, "waiting": ACTION,
    }
    # A second tap opens the same card, with no second check.
    calls = len(erp.calls)
    again = _take(ellens.id, DIGEST)
    assert (again.decision_id, again.new, len(erp.calls)) == (taken.decision_id, False, calls)
    [row] = today._reader_rows(ellens, team.ellen) or []
    assert (row.take, row.card_id) == (True, taken.decision_id)


def test_only_a_cover_reader_on_their_own_notice_gets_the_button_or_the_route(
    takes_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    chat: list[tuple[int, str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.api.routes import today

    erp.replies.append(_reply())
    _run()
    [ellens], [ninas] = _mine(team.ellen), _mine(team.nina)
    # The requester's row is never one to take.
    assert [r.take for r in today._reader_rows(ninas, team.nina) or []] == [False]
    _as(monkeypatch, team.nina)
    with pytest.raises(HTTPException) as refused:
        _take(ninas.id, DIGEST)
    assert refused.value.status_code == 404
    # Nobody else reaches Ellen's notice, the principal included.
    for who in (team.nina, team.principal, team.morgan):
        _as(monkeypatch, who)
        with pytest.raises(HTTPException) as refused:
            _take(ellens.id, DIGEST)
        assert refused.value.status_code == 404
    calls = [c for c, _a in erp.calls if c == "erpnext__draft_check"]
    assert calls == []


def test_no_button_without_todo_drafts_or_teammates_drafts(
    takes_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    chat: list[tuple[int, str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.api.routes import today

    erp.replies.append(_reply())
    _run()
    [ellens] = _mine(team.ellen)
    for env, value in (("ERPNEXT_DRAFT_DOCTYPES", "Material Request"), ("ERPNEXT_DRAFTS_TEAMMATES", "false")):
        with monkeypatch.context() as patched:
            patched.setenv(env, value)
            [row] = today._reader_rows(ellens, team.ellen) or []
            assert row.take is False
            _as(patched, team.ellen)
            with pytest.raises(HTTPException) as refused:
                _take(ellens.id, DIGEST)
            assert refused.value.status_code == 409


def _taken_card(erp: FakeErpnext, team: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Any:
    erp.replies.append(_reply())
    _run()
    [ellens] = _mine(team.ellen)
    _as(monkeypatch, team.ellen)
    erp.replies.append(json.dumps(CHECKED))
    return _card(_take(ellens.id, DIGEST).decision_id)


def _approve(card: Any) -> Any:
    return asyncio.run(drafts.approve(card, caller=None, resolver=card.approver_person_id))


def test_approving_makes_the_todo_with_its_approval_then_the_others_hear_once_who_took_it(
    takes_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    chat: list[tuple[int, str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _taken_card(erp, team, monkeypatch)
    erp.replies.append(json.dumps(CREATED))
    made = _approve(card)
    assert made["name"] == "todo0001"
    name, sent = erp.calls[-1]
    assert name == "erpnext__draft_todo" and sent["waiting"] == ACTION
    assert takes.untold(sa.JOB_ID) == [(DIGEST, team.ellen)]
    # The next run: ERPNext now names Ellen as assigned, from the ToDo's
    # time, so it no longer stalls; Nina, who asked, hears once who took it.
    taken_item = _item("PUR-ORD-2026-00912", action=ACTION, assigned_since="2026-12-02 10:30:00", people=[
        {"email": "nina@aurora.example", "part": "requester"},
        {"email": "ellen@aurora.example", "part": "assigned", "role": "Purchase Manager"},
    ])
    erp.replies.append(_reply(_result(waiting=[taken_item])))
    _run_at(DAY, "14:00", 14)
    [ninas] = _mine(team.nina)
    assert "Stalled: Ellen Brooks took it." in ninas.body
    assert _mine(team.ellen) == [] and takes.untold(sa.JOB_ID) == []
    # Once: the run after, it's gone.
    erp.replies.append(_reply(_result(waiting=[taken_item])))
    _run_at("2026-12-03", "09:00", 9)
    assert _mine(team.nina) == []


def test_an_approval_no_longer_waiting_closes_the_card_with_that_reason(
    takes_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    chat: list[tuple[int, str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _taken_card(erp, team, monkeypatch)
    erp.replies.append(json.dumps({"error": erpnext_cover.NO_LONGER_WAITING}))
    with pytest.raises(drafts.ApproveRefused) as refused:
        _approve(card)
    assert (refused.value.code, refused.value.message) == ("no_longer_waiting", "This approval is no longer waiting.")
    closed = _card(card.id)
    assert closed.status == "failed"
    assert json.loads(closed.final_payload_json)["closed_code"] == erpnext_cover.CLOSED_NOT_WAITING
    assert takes.untold(sa.JOB_ID) == []


def test_a_taker_no_longer_among_who_may_act_has_the_card_closed_at_approval(
    takes_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    chat: list[tuple[int, str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _taken_card(erp, team, monkeypatch)
    # The next read no longer names Ellen as one who may act.
    erp.replies.append(_reply(_result(waiting=[_item("PUR-ORD-2026-00912", action=ACTION, people=[
        {"email": "nina@aurora.example", "part": "requester"},
        {"email": "morgan@aurora.example", "part": "assigned", "role": "Purchase Manager"},
    ])])))
    _run_at(DAY, "14:00", 14)
    calls = len(erp.calls)
    with pytest.raises(drafts.ApproveRefused) as refused:
        _approve(card)
    assert refused.value.code == "not_a_cover" and len(erp.calls) == calls
    assert _card(card.id).status == "closed_externally"


def test_the_takes_table_is_wiped_with_a_blank_slot_and_an_archived_person(db: Path, roster: SimpleNamespace) -> None:
    from openexecutive.clients.slots import _BLANK_WIPE_TABLES

    tables = list(_BLANK_WIPE_TABLES)
    assert tables.index(takes.TABLE) < tables.index("people")
    assert tables.index("delegation_calendar_away") < tables.index("people")
    takes.record(sa.JOB_ID, DIGEST, roster.teammate)
    takes.record(sa.JOB_ID, "f" * 64, roster.principal)
    assert people_store.archive_person(roster.teammate)
    assert takes.untold(sa.JOB_ID) == [("f" * 64, roster.principal)]


# --------------------------------------------------------------------------- #
# The review's rules
# --------------------------------------------------------------------------- #


def test_no_button_until_the_pinned_draft_tools_declare_waiting(
    takes_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    chat: list[tuple[int, str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.api.routes import today

    erp.replies.append(_reply())
    _run()
    [ellens] = _mine(team.ellen)
    real = dict(erpnext_tool_pin.TOOL_DIGESTS)
    for pinned in (
        {}, {"draft_todo": real["draft_todo"]}, {"draft_check": real["draft_check"]},
        # Both named, one with a digest that isn't the one pinned.
        {"draft_check": real["draft_check"], "draft_todo": "0" * 64},
    ):
        monkeypatch.setattr(erpnext_tool_pin, "DECLARE_WAITING", pinned)
        [row] = today._reader_rows(ellens, team.ellen) or []
        assert row.take is False
        _as(monkeypatch, team.ellen)
        with pytest.raises(HTTPException) as refused:
            _take(ellens.id, DIGEST)
        assert refused.value.status_code == 409
    monkeypatch.setattr(erpnext_tool_pin, "DECLARE_WAITING", {n: erpnext_tool_pin.TOOL_DIGESTS[n] for n in ("draft_check", "draft_todo")})
    [row] = today._reader_rows(ellens, team.ellen) or []
    assert row.take is True


def test_who_took_it_reaches_only_readers_this_read_still_names(
    takes_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    chat: list[tuple[int, str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _taken_card(erp, team, monkeypatch)
    erp.replies.append(json.dumps(CREATED))
    _approve(card)
    # The next read no longer names Nina on it: she never hears who took it.
    erp.replies.append(_reply(_result(waiting=[_item("PUR-ORD-2026-00912", action=ACTION,
                                                     assigned_since="2026-12-02 10:30:00", people=[
        {"email": "ellen@aurora.example", "part": "assigned", "role": "Purchase Manager"},
    ])])))
    _run_at(DAY, "14:00", 14)
    assert all("took it" not in a.body for a in _alerts())
    assert takes.untold(sa.JOB_ID) == []


def test_a_cover_is_checked_again_at_approval_as_the_take_route_checks_it(
    takes_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    chat: list[tuple[int, str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _taken_card(erp, team, monkeypatch)
    [ellens] = _mine(team.ellen)
    key = ellens.dedup_key[len("private:"):]
    # A stale notice: no run stamped it for three working days.
    conn = watch_settings.connect()
    try:
        conn.execute("UPDATE watch_notice_runs SET stamped_at = ? WHERE key = ?",
                     ((NOW - timedelta(days=3)).isoformat(), key))
    finally:
        conn.close()
    calls = len(erp.calls)
    with pytest.raises(drafts.ApproveRefused) as refused:
        _approve(card)
    assert refused.value.code == "not_a_cover" and len(erp.calls) == calls
    assert _card(card.id).status == "closed_externally"


def test_a_cover_card_is_closed_when_the_job_is_off(
    takes_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    chat: list[tuple[int, str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _taken_card(erp, team, monkeypatch)
    watch_settings.save(takes_on, enabled=False, settings=dict(SETTINGS), reviewer_person_id=None,
                        set_reviewer=False, configured_by_person_id=team.principal, now=NOW)
    with pytest.raises(drafts.ApproveRefused) as refused:
        _approve(card)
    assert refused.value.code == "not_a_cover"
    assert _card(card.id).status == "closed_externally"


def test_a_card_being_carried_out_is_neither_closed_nor_audited_as_closed(
    takes_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    chat: list[tuple[int, str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.audit import logger as audit_logger
    from openexecutive.memory.decision_ledger import claim_for_execution

    card = _taken_card(erp, team, monkeypatch)
    watch_settings.save(takes_on, enabled=False, settings=dict(SETTINGS), reviewer_person_id=None,
                        set_reviewer=False, configured_by_person_id=team.principal, now=NOW)
    # Another process claimed it meanwhile.
    assert claim_for_execution(card.id, resolver_person_id=team.ellen)
    with pytest.raises(drafts.ApproveRefused) as refused:
        erpnext_cover.approval_refusal(card, drafts._payload(card), people_store.get_person(team.ellen))
    # Never "nothing was made and the card is closed": it is being made.
    assert (refused.value.code, refused.value.message) == ("already_handled", "That card is already being made.")
    assert _card(card.id).status == "executing"
    assert list(audit_logger.get_audit_logger().query(event_type="erpnext_cover_closed")) == []


def test_a_requester_is_never_told_someone_is_unavailable_from_their_calendar_alone(
    readers_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    chat: list[tuple[int, str]], mailboxes: dict[str, _Mailbox], monkeypatch: pytest.MonkeyPatch,
) -> None:
    people_store.upsert_person(full_name="Morgan Hale", email="morgan@aurora.example", person_id=team.morgan)
    people_registry.invalidate()
    monkeypatch.setenv("ERPNEXT_APPROVALS_CALENDAR", "true")
    monkeypatch.setattr(calendar_away, "on", lambda pid: pid == team.morgan)
    mailboxes["morgan@aurora.example"] = _Mailbox([OOO])
    # Not yet too long: only the calendar stalls it. Ellen, who may act, and
    # the principal hear Morgan is unavailable; Nina, who asked, nothing.
    watch_settings.save(readers_on, enabled=True, settings={**SETTINGS, "wait_days": 15}, reviewer_person_id=None,
                        set_reviewer=False, configured_by_person_id=team.principal, now=NOW)
    erp.replies.append(_reply())
    _run()
    [ellens] = _mine(team.ellen)
    assert "who is unavailable" in ellens.body
    [principals] = [a for a in _alerts() if a.routed_to_person_id == team.principal]
    assert "unavailable" in principals.body
    assert _mine(team.nina) == []
    # Too long as well: Nina hears how long it has waited, never "unavailable".
    watch_settings.save(readers_on, enabled=True, settings=dict(SETTINGS), reviewer_person_id=None,
                        set_reviewer=False, configured_by_person_id=team.principal, now=NOW)
    erp.replies.append(_reply())
    _run_at(DAY, "14:00", 14)
    [ninas] = _mine(team.nina)
    assert "Stalled: Waiting 5 working days. Ellen Brooks may act on it too." in ninas.body
    assert "unavailable" not in ninas.body


def test_the_shipped_pin_declares_no_tool_takes_waiting_yet() -> None:
    assert erpnext_tool_pin.DECLARE_WAITING == {}
    assert erpnext_cover.waiting_pinned() is False


def test_the_pin_gate_off_at_approval_closes_the_card(
    takes_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any], model: SimpleNamespace,
    chat: list[tuple[int, str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _taken_card(erp, team, monkeypatch)
    monkeypatch.setattr(erpnext_tool_pin, "DECLARE_WAITING", {})
    calls = len(erp.calls)
    with pytest.raises(drafts.ApproveRefused) as refused:
        _approve(card)
    assert refused.value.code == "not_a_cover" and len(erp.calls) == calls
    assert _card(card.id).status == "closed_externally"


def test_a_requesters_rows_keep_the_order_peoples_view_gives_them() -> None:
    req = {"email": "nina@aurora.example", "part": "requester"}
    po1 = _item("PO-1", opened="2026-11-24 09:00:00", assigned_since=None, people=[
        req, {"email": "morgan@aurora.example", "part": "assigned", "role": "Purchase Manager"},
        {"email": "ellen@aurora.example", "part": "may_act", "role": "Purchase Manager"},
    ])
    po2 = _item("PO-2", opened="2026-11-19 09:00:00", assigned_since=None, people=[
        req, {"email": "ellen@aurora.example", "part": "assigned", "role": "Purchase Manager"},
    ])
    result = _result(waiting=[po1, po2])

    def asked(calendar: frozenset[int]) -> list[str]:
        specs = sa.build((result,), SETTINGS, TODAY, roster=TEAM, now=NOW, zone=UTC, hours=HOURS,
                         readers_on=True, calendar_away=calendar)
        [ninas] = [s for s in specs if s.reader == TEAM[2].id and s.summary == sa.ASKED_TITLE]
        return [r.summary for r in ninas.items]

    # Morgan out by his calendar only: those who may act see PO-1 first, but
    # the requester's order is the one with no out-of-office at all.
    with_calendar = asked(frozenset({MORGAN.id}))
    assert with_calendar == asked(frozenset()) == ["Purchase Order PO-2", "Purchase Order PO-1"]
    specs = sa.build((result,), SETTINGS, TODAY, roster=TEAM, now=NOW, zone=UTC, hours=HOURS, readers_on=True,
                     calendar_away=frozenset({MORGAN.id}))
    assert [r.summary for r in specs[0].items][0] == "Purchase Order PO-1"
