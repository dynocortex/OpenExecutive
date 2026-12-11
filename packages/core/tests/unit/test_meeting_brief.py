"""Home's Meetings to prepare (briefing/meeting_brief.py), GET /today's
``meetings_to_prepare`` and GET /today/meetings/{ref}."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.api.caller import Caller
from openexecutive.api.routes import today as today_route
from openexecutive.briefing import meeting_brief
from openexecutive.delegation.gmail import CalendarEvent, parse_google_event
from openexecutive.delegation.outlook import parse_event as parse_outlook_event
from openexecutive.people.models import Person

TZ = ZoneInfo("Europe/Prague")
# 09:00 in Prague on a Wednesday.
NOW = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
DESK_REF = re.compile(r"[A-Za-z0-9_-]{8,32}")

# A fixture meeting whose words must never reach a log or an audit row.
SECRET_TITLE = "Zebra Quokka Merger Talks"
SECRET_ADDRESS = "quill.vantablack@zanzibar-traders.example"
SECRET_DOMAIN = "zanzibar-traders.example"

PRINCIPAL = Person(
    id=1, full_name="Pat Principal", is_principal=True, email="pat@acme.com",
    email_aliases=["pat.home@gmail.com"],
)
TEAMMATE = Person(id=2, full_name="Tess Mate", email="tess@acme.com")
TEAM = {"pat@acme.com": PRINCIPAL, "tess@acme.com": TEAMMATE, "sam@acme-labs.io": Person(id=3, full_name="Sam")}
DOMAINS = frozenset({"acme.com"})


def _iso(hours: float) -> str:
    return (NOW + timedelta(hours=hours)).isoformat()


def _event(
    event_id: str,
    start_h: float,
    *,
    hours: float = 1,
    response: str = "accepted",
    attendees: tuple[str, ...] = ("Olga Out <olga@customer.example>",),
    organizer: str = "Pat Principal <pat@acme.com>",
    title: str = "Quarterly review",
    all_day: bool = False,
) -> CalendarEvent:
    return CalendarEvent(
        id=event_id, title=title, start=_iso(start_h), end=_iso(start_h + hours), all_day=all_day,
        organizer=organizer, attendees=attendees, response=response,
    )


def _inside(address: str) -> bool:
    return address.rpartition("@")[2] in DOMAINS or address in TEAM


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    meeting_brief.reset()
    monkeypatch.setattr(meeting_brief, "_company_tz", lambda: TZ)
    from openexecutive.people import identity

    monkeypatch.setattr(identity, "company_domains", lambda: DOMAINS)
    monkeypatch.setattr(identity, "resolve_email_sender", lambda addr, **_k: TEAM.get((addr or "").lower()))


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    @property
    def text(self) -> str:
        return "\n".join(r.getMessage() for r in self.records)


@pytest.fixture()
def logged(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Every record the module logs, caught on its own logger: an app built
    earlier in the same process (create_app's logging setup) can stop
    records reaching caplog, which would pass a "nothing logged" check by
    seeing nothing at all."""
    handler = _Records()
    module_logger = logging.getLogger(meeting_brief.__name__)
    monkeypatch.setattr(module_logger, "level", logging.DEBUG)
    module_logger.addHandler(handler)
    yield handler
    module_logger.removeHandler(handler)


@pytest.fixture(autouse=True)
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every test's own database: refs read this install's key from it."""
    from openexecutive.audit import logger as audit_logger
    from openexecutive.memory import episodic

    path = tmp_path / "meetings.db"
    monkeypatch.setattr(episodic, "DB_PATH", path)
    monkeypatch.setattr(audit_logger, "_default_logger", audit_logger.AuditLogger(db_path=path))
    return path


# --------------------------------------------------------------------------- #
# Outside attendees
# --------------------------------------------------------------------------- #


def test_outside_is_neither_theirs_a_teammates_nor_the_companys() -> None:
    event = _event("e1", 2, attendees=(
        "Pat at home <pat.home@gmail.com>",      # their own alias
        "Tess Mate <tess@acme.com>",             # a teammate
        "Sam <sam@acme-labs.io>",                # a teammate on another domain
        "Front desk <frontdesk@acme.com>",       # the company's own domain
        "Fred Free <fred1984@gmail.com>",        # free mail: outside
        "Olga Out <olga@customer.example>",      # outside
        "Nameless Guest",                        # a name with no address
        "Room 4 <c_188abc@resource.calendar.google.com>",  # a Google room
        "OLGA@customer.example",                 # the same person again
    ))
    found = meeting_brief.outside_attendees(event, ["pat@acme.com", "pat.home@gmail.com"], _inside)
    assert found == [
        meeting_brief.Attendee(name="Fred Free", email="fred1984@gmail.com"),
        meeting_brief.Attendee(name="Olga Out", email="olga@customer.example"),
    ]


def test_the_organizer_counts_as_an_attendee() -> None:
    event = _event("e1", 2, organizer="Vera Vendor <vera@supplier.example>", attendees=("Pat <pat@acme.com>",))
    found = meeting_brief.outside_attendees(event, ["pat@acme.com"], _inside)
    assert [a.email for a in found] == ["vera@supplier.example"]


def test_default_inside_reads_the_team_and_the_company_domains() -> None:
    inside = meeting_brief.default_inside()
    assert inside("anyone@acme.com")
    assert inside("sam@acme-labs.io")
    assert not inside("olga@customer.example")
    assert not inside("fred1984@gmail.com")


def test_rooms_in_googles_shape_are_left_out() -> None:
    raw = {
        "id": "g1", "summary": "Pricing", "status": "confirmed",
        "start": {"dateTime": _iso(2)}, "end": {"dateTime": _iso(3)},
        "organizer": {"email": "pat@acme.com", "self": True},
        "attendees": [
            {"email": "pat@acme.com", "self": True, "responseStatus": "accepted", "organizer": True},
            {"email": "c_1888abcd@resource.calendar.google.com", "displayName": "Room 4", "resource": True,
             "responseStatus": "accepted"},
            {"email": "olga@customer.example", "displayName": "Olga Out", "responseStatus": "needsAction"},
        ],
    }
    event = parse_google_event(raw)
    assert event is not None and event.response == "organizer"
    rows = meeting_brief.select_meetings([event], person=PRINCIPAL, now=NOW, tz=TZ, inside=_inside)
    assert [(m.outside, [a.email for a in o]) for m, o in rows] == [(1, ["olga@customer.example"])]


def test_rooms_in_outlooks_shape_are_left_out() -> None:
    raw = {
        "id": "AAMkAGI2T/+abc==", "subject": "Pricing", "isAllDay": False,
        "start": {"dateTime": (NOW + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.0000000"), "timeZone": "UTC"},
        "end": {"dateTime": (NOW + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S.0000000"), "timeZone": "UTC"},
        "responseStatus": {"response": "accepted"},
        "organizer": {"emailAddress": {"name": "Vera Vendor", "address": "vera@supplier.example"}},
        "attendees": [
            {"type": "required", "emailAddress": {"name": "Pat Principal", "address": "pat@acme.com"}},
            {"type": "resource", "emailAddress": {"name": "Room 4", "address": "room4@acme.com"}},
            {"type": "required", "emailAddress": {"name": "Pat at home", "address": "pat.home@gmail.com"}},
        ],
    }
    event = parse_outlook_event(raw)
    assert event is not None
    rows = meeting_brief.select_meetings([event], person=PRINCIPAL, now=NOW, tz=TZ, inside=_inside)
    assert [[a.email for a in o] for _, o in rows] == [["vera@supplier.example"]]


def test_a_meeting_with_only_the_company_is_not_listed() -> None:
    event = _event("e1", 2, attendees=("Tess <tess@acme.com>", "Room 4 <c_1@resource.calendar.google.com>"))
    assert meeting_brief.select_meetings([event], person=PRINCIPAL, now=NOW, tz=TZ, inside=_inside) == []


# --------------------------------------------------------------------------- #
# Which meetings
# --------------------------------------------------------------------------- #


def test_declined_unanswered_all_day_and_finished_are_left_out_and_tomorrow_is_in() -> None:
    events = [
        _event("declined", 2, response="declined"),
        _event("unanswered", 2, response="needs_action"),
        _event("no-answer", 2, response=""),
        _event("all-day", 2, all_day=True),
        _event("finished", -3),
        _event("tomorrow", 26),
        _event("day-after", 50),
        _event("in-progress", -0.5),
        _event("tentative", 4, response="tentative"),
        _event("organized", 3, response="organizer"),
    ]
    rows = meeting_brief.select_meetings(events, person=PRINCIPAL, now=NOW, tz=TZ, inside=_inside)
    refs = {meeting_brief.ref_for(1, i): i for i in ("in-progress", "organized", "tentative", "tomorrow")}
    assert [refs[m.ref] for m, _ in rows] == ["in-progress", "organized", "tentative", "tomorrow"]
    assert [m.day for m, _ in rows] == ["2026-12-02", "2026-12-02", "2026-12-02", "2026-12-03"]
    first = rows[0][0]
    assert first.start == "2026-12-02T08:30:00+01:00" and first.end == "2026-12-02T09:30:00+01:00"
    assert first.prepared is False


def test_at_most_eight_soonest_first_and_the_title_is_one_line_of_80() -> None:
    long_title = "Plan\n" + "x" * 200
    events = [_event(f"e{i}", 20 - i, title=long_title) for i in range(10)]
    rows = meeting_brief.select_meetings(events, person=PRINCIPAL, now=NOW, tz=TZ, inside=_inside)
    assert len(rows) == meeting_brief.MAX_MEETINGS == 8
    starts = [m.start for m, _ in rows]
    assert starts == sorted(starts)
    assert all(len(m.title) == 80 and "\n" not in m.title for m, _ in rows)


# --------------------------------------------------------------------------- #
# ref
# --------------------------------------------------------------------------- #


def test_ref_is_stable_opaque_and_the_desks_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    outlook_id = "AAMkAGI2TG93AAA=/+AAAAAAENAACZq0ZUjCRzRbu/F+7Gx2wb"
    ref = meeting_brief.ref_for(1, outlook_id)
    assert ref == meeting_brief.ref_for(1, outlook_id)
    assert ref != meeting_brief.ref_for(2, outlook_id)
    assert outlook_id[:8] not in ref and "/" not in ref and "+" not in ref and "=" not in ref
    monkeypatch.setenv("BACKEND_SHARED_SECRET", "s3cret-for-the-test")
    assert meeting_brief.ref_for(1, outlook_id) == ref  # the server's secret plays no part


@pytest.mark.parametrize("secret", ["", "a-server-secret"])
def test_every_ref_matches_the_desks_pattern(monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
    monkeypatch.setenv("BACKEND_SHARED_SECRET", secret)
    ids = [f"id-{i}" for i in range(500)] + ["", "a/b+c==", "x" * 1000, "ünïcode"]
    for person_id in (1, 2, 99999):
        for event_id in ids:
            assert DESK_REF.fullmatch(meeting_brief.ref_for(person_id, event_id))
    events = [_event(f"e{i}", 2 + i) for i in range(8)]
    for m, _ in meeting_brief.select_meetings(events, person=PRINCIPAL, now=NOW, tz=TZ, inside=_inside):
        assert DESK_REF.fullmatch(m.ref)
        assert DESK_REF.fullmatch(today_route._meeting_item(m).href.rsplit("/", 1)[1])


# --------------------------------------------------------------------------- #
# Whose Home
# --------------------------------------------------------------------------- #


def _request(who: Caller) -> Any:
    return SimpleNamespace(state=SimpleNamespace(caller=who), headers={})


@pytest.fixture()
def gates(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Every check on, for the principal and the teammate; each test turns
    one off."""
    from openexecutive.api import caller as api_caller

    state: dict[str, Any] = {
        "switch": "all", "people": {1: PRINCIPAL, 2: TEAMMATE}, "demo": set(),
        "delegation": {1, 2}, "erp": True, "signing": True, "local": False,
    }
    monkeypatch.setattr(meeting_brief, "switch", lambda: state["switch"])
    monkeypatch.setattr(meeting_brief, "_load_person", lambda pid: state["people"].get(pid))
    monkeypatch.setattr("openexecutive.people.demo.is_demo_person", lambda pid: pid in state["demo"])
    monkeypatch.setattr(meeting_brief, "_delegation_on", lambda p: p.id in state["delegation"])
    monkeypatch.setattr(meeting_brief, "_erp_access_on", lambda: state["erp"])
    monkeypatch.setattr(api_caller, "signing_on", lambda: state["signing"])
    monkeypatch.setattr("openexecutive.utils.deployment.is_local_login", lambda: state["local"])
    return state


def test_a_covered_verified_person_has_the_list(gates: dict[str, Any]) -> None:
    assert meeting_brief.home_person(1, _request(Caller("user", "pat@acme.com"))) == PRINCIPAL
    assert meeting_brief.home_person(2, _request(Caller("user", "tess@acme.com"))) == TEAMMATE


def test_the_principal_on_local_login_has_it(gates: dict[str, Any]) -> None:
    gates.update(signing=False, local=True)
    assert meeting_brief.home_person(1, _request(Caller("open", ""))) == PRINCIPAL
    gates.update(signing=True)
    assert meeting_brief.home_person(1, _request(Caller("operator", ""))) == PRINCIPAL


def test_a_teammate_on_local_login_is_refused(gates: dict[str, Any]) -> None:
    gates.update(signing=True, local=True)
    assert meeting_brief.home_person(2, _request(Caller("operator", ""))) is None
    gates.update(signing=False)
    assert meeting_brief.home_person(2, _request(Caller("open", "tess@acme.com"))) is None
    assert meeting_brief.home_person(2, _request(Caller("open", ""))) is None


def test_someone_else_signed_in_is_refused(gates: dict[str, Any]) -> None:
    assert meeting_brief.home_person(2, _request(Caller("user", "pat@acme.com"))) is None
    assert meeting_brief.home_person(1, _request(Caller("service", ""))) is None


def test_never_a_demo_person(gates: dict[str, Any]) -> None:
    gates["demo"].add(2)
    assert meeting_brief.home_person(2, _request(Caller("user", "tess@acme.com"))) is None
    demo = TEAMMATE.model_copy(update={"demo": True})
    gates["demo"].clear()
    gates["people"][2] = demo
    assert meeting_brief.home_person(2, _request(Caller("user", "tess@acme.com"))) is None


@pytest.mark.parametrize("off", ["switch", "principal_only", "delegation", "erp", "archived", "contact", "no_email"])
def test_each_check_turns_it_off(gates: dict[str, Any], off: str) -> None:
    who = _request(Caller("user", "tess@acme.com"))
    if off == "switch":
        gates["switch"] = ""
    elif off == "principal_only":
        gates["switch"] = "principal"
    elif off == "delegation":
        gates["delegation"].discard(2)
    elif off == "erp":
        gates["erp"] = False
    elif off == "archived":
        gates["people"][2] = TEAMMATE.model_copy(update={"archived": True})
    elif off == "contact":
        gates["people"][2] = TEAMMATE.model_copy(update={"kind": "contact"})
    elif off == "no_email":
        gates["people"][2] = TEAMMATE.model_copy(update={"email": None})
    assert meeting_brief.home_person(2, who) is None


def test_the_switch_reads_principal_or_all_and_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    for raw, want in (("", ""), ("principal", "principal"), (" ALL ", "all"), ("yes", ""), ("1", "")):
        monkeypatch.setenv("MEETING_BRIEF", raw)
        assert meeting_brief.switch() == want


def test_the_real_checks_need_act_as_me_and_read_my_calendar(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openexecutive.delegation import calendar
    from openexecutive.delegation import settings as delegation_settings

    assert meeting_brief._delegation_on(PRINCIPAL) is False
    delegation_settings.set_enabled(1, True, updated_by="test", db_path=db)
    assert meeting_brief._delegation_on(PRINCIPAL) is False  # Read my calendar still off
    calendar.set_enabled(1, True, updated_by="test", db_path=db)
    assert meeting_brief._delegation_on(PRINCIPAL) is True
    monkeypatch.setattr(delegation_settings, "team_members_enabled", lambda **_k: False)
    calendar.set_enabled(2, True, updated_by="test", db_path=db)
    delegation_settings.set_enabled(2, True, updated_by="test", db_path=db)
    assert meeting_brief._delegation_on(TEAMMATE) is False  # the owner hasn't let teammates have it


# --------------------------------------------------------------------------- #
# GET /today and the page's read
# --------------------------------------------------------------------------- #


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(today_route.router)
    return TestClient(app)


def _stub_reads(monkeypatch: pytest.MonkeyPatch, events: list[CalendarEvent]) -> list[int]:
    calls: list[int] = []

    async def _read(person: Person, now: datetime, tz: Any) -> list[CalendarEvent]:
        calls.append(person.id or 0)
        return events

    monkeypatch.setattr(meeting_brief, "_read_window", _read)
    return calls


def test_meetings_to_prepare_comes_from_the_held_list_and_queues_a_read(
    gates: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import BackgroundTasks

    who = _request(Caller("user", "tess@acme.com"))
    tasks = BackgroundTasks()
    assert today_route._meetings_to_prepare(2, who, tasks) == []  # a miss shows nothing
    assert [t.func for t in tasks.tasks] == [meeting_brief.refresh]
    row = meeting_brief.Meeting(
        ref="AbCdEfGhIjKlMnOpQrStUv", day="2099-01-01", start="2099-01-01T10:00:00+01:00",
        end="2099-01-01T11:00:00+01:00", title="Review", outside=2,
    )
    meeting_brief._cache[2] = (meeting_brief.time.monotonic(), "tess@acme.com", (row,))
    again = BackgroundTasks()
    items = today_route._meetings_to_prepare(2, who, again)
    assert again.tasks == []  # at most once in 15 minutes
    assert [i.model_dump() for i in items] == [{
        "ref": row.ref, "day": row.day, "start": row.start, "end": row.end, "title": "Review",
        "outside": 2, "prepared": False, "href": f"/briefing/prepare/{row.ref}", "brief_href": None,
    }]
    # Someone else asking gets nothing, and queues nothing.
    other = BackgroundTasks()
    assert today_route._meetings_to_prepare(2, _request(Caller("user", "pat@acme.com")), other) == []
    assert other.tasks == []


def test_get_today_always_has_the_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.test_today_route import _setup_isolated_db

    _setup_isolated_db(tmp_path / "today.db", monkeypatch)
    monkeypatch.setattr(today_route, "_attach_narrative", lambda *a, **k: None)
    body = _client().get("/today").json()
    assert body["meetings_to_prepare"] == []


@pytest.fixture()
def queued(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """GET /today for the principal with a narrative to rewrite and a list
    to read, every queued job replaced by one that notes it ran, and the
    tasks object _today_for was handed."""
    from openexecutive.people import store as people_store
    from tests.unit.test_today_route import _seed_live_action_alert, _setup_isolated_db

    db = tmp_path / "queue.db"
    _setup_isolated_db(db, monkeypatch)
    people_store.upsert_person(full_name="Pat Principal", is_principal=True, email="pat@acme.com", db_path=db)
    _seed_live_action_alert(db)
    ran: dict[str, Any] = {"jobs": [], "tasks": None}

    def _job(name: str) -> Any:
        async def _run(*_a: object, **_k: object) -> None:
            ran["jobs"].append(name)

        return _run

    monkeypatch.setattr(meeting_brief, "home_person", lambda pid, request: PRINCIPAL)
    monkeypatch.setattr(meeting_brief, "refresh", _job("meetings"))
    monkeypatch.setattr(today_route, "_regen_briefing_narrative", _job("narrative"))
    monkeypatch.setattr(today_route, "_regen_stale_insights", _job("insights"))
    monkeypatch.setattr(today_route, "refresh_principal_narrative", _job("settle"))
    monkeypatch.setattr(today_route, "_view_settled_at", None)
    monkeypatch.setattr(today_route, "_regen_pending", set())
    monkeypatch.setattr(today_route, "_regen_failed_at", {})
    real = today_route._today_for

    def _spy(caller: Any, tasks: Any, *a: Any) -> Any:
        ran["tasks"] = tasks
        return real(caller, tasks, *a)

    monkeypatch.setattr(today_route, "_today_for", _spy)
    return ran


def test_a_cross_site_get_of_today_queues_nothing(queued: dict[str, Any]) -> None:
    res = _client().get("/today", headers={"sec-fetch-site": "cross-site"})
    assert res.status_code == 200 and "meetings_to_prepare" in res.json()
    assert queued["jobs"] == []
    assert isinstance(queued["tasks"], today_route._NoQueue)


@pytest.mark.parametrize("headers", [
    {"sec-fetch-site": "same-origin"},
    {"sec-fetch-site": "none"},
    {},
    {"sec-fetch-site": "cross-site", "x-caller-surface": "host"},
], ids=["same-origin", "typed-address", "no-header", "host-surface"])
def test_own_pages_and_the_host_still_queue_the_read(queued: dict[str, Any], headers: dict[str, str]) -> None:
    res = _client().get("/today", headers=headers)
    assert res.status_code == 200
    assert "meetings" in queued["jobs"] and "narrative" in queued["jobs"]
    assert not isinstance(queued["tasks"], today_route._NoQueue)


def test_the_guard_reads_the_apps_own_fetch_sites() -> None:
    from openexecutive.api import main

    assert today_route._own_page_fetch_sites() is main._OWN_PAGE_FETCH_SITES


async def test_the_scheduler_tick_never_reads_a_calendar_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gates: dict[str, Any]
) -> None:
    """Every switch on, and the list held: the tick's build of Home has no
    meetings in it and reads no calendar for them."""
    from openexecutive.briefing import live_signals, waiting_on
    from openexecutive.people import store as people_store
    from tests.unit.test_today_route import _setup_isolated_db

    db = tmp_path / "tick.db"
    _setup_isolated_db(db, monkeypatch)
    people_store.upsert_person(full_name="Pat Principal", is_principal=True, email="pat@acme.com", db_path=db)
    reads = _stub_reads(monkeypatch, [_event("e1", 2)])
    refreshed: list[int] = []

    async def _refresh(person_id: int) -> None:
        refreshed.append(person_id)

    monkeypatch.setattr(meeting_brief, "refresh", _refresh)

    async def _nothing(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(live_signals, "refresh_calendar", _nothing)
    monkeypatch.setattr(live_signals, "settle_principal_drafts", _nothing)
    monkeypatch.setattr(waiting_on, "refresh", _nothing)
    monkeypatch.setattr(today_route, "_regen_briefing_narrative", _nothing)
    built: list[Any] = []
    real_build = today_route._build_today

    def _spy_build(*a: Any, **k: Any) -> Any:
        snapshot = real_build(*a, **k)
        built.append(snapshot)
        return snapshot

    monkeypatch.setattr(today_route, "_build_today", _spy_build)
    row = meeting_brief.Meeting(
        ref="AbCdEfGhIjKlMnOpQrStUv", day="2099-01-01", start="2099-01-01T10:00:00+01:00",
        end="2099-01-01T11:00:00+01:00", title="Review", outside=1,
    )
    meeting_brief._cache[1] = (meeting_brief.time.monotonic(), "pat@acme.com", (row,))

    await today_route.refresh_principal_narrative()

    assert built and all(b.meetings_to_prepare == [] for b in built)
    assert reads == [] and refreshed == []


async def test_the_offered_row_holds_a_count_alone_once_a_day(
    db: Path, monkeypatch: pytest.MonkeyPatch, logged: Any, gates: dict[str, Any]
) -> None:
    events = [
        _event("secret", 2, title=SECRET_TITLE, attendees=(f"Quill Vantablack <{SECRET_ADDRESS}>",)),
        _event("other", 5),
    ]
    _stub_reads(monkeypatch, events)
    monkeypatch.setattr(meeting_brief, "_load_person", lambda pid: {1: PRINCIPAL, 2: TEAMMATE}[pid])
    monkeypatch.setattr(meeting_brief, "_now", lambda: NOW)

    before = _table_counts(db)
    await meeting_brief.refresh(2)
    meeting_brief.reset()
    await meeting_brief.refresh(2)  # a second read the same day writes nothing more
    after = _table_counts(db)

    assert [m.title for m in meeting_brief.rows_for(TEAMMATE, NOW)] == [SECRET_TITLE, "Quarterly review"]
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM audit_log")]
    conn.close()
    assert [r["event_type"] for r in rows] == ["meeting_brief_offered"]
    assert json.loads(rows[0]["details_json"]) == {"listed": 2}
    assert rows[0]["private_to_person"] == 2
    # The only writes: that row, the day it was written, and the install's
    # ref key, made once the first time any ref is.
    changed = {t for t in set(before) | set(after) if before.get(t) != after.get(t)}
    assert changed <= {"audit_log", "meeting_brief_days", "meeting_brief_key", "sqlite_sequence"}
    assert after["audit_log"] == 1 and after["meeting_brief_days"] == 1 and after["meeting_brief_key"] == 1

    held = json.dumps(rows) + json.dumps(meeting_brief._cache, default=repr)
    assert "listed 2 meeting(s)" in logged.text  # the capture works
    text = logged.text
    for secret in (SECRET_TITLE, SECRET_ADDRESS, SECRET_DOMAIN, "Quill", "Vantablack"):
        assert secret not in json.dumps(rows)
        assert secret not in text
    # What is held in memory has the title, but no attendee.
    assert SECRET_ADDRESS not in held and "Quill" not in held


def test_the_offered_row_is_the_principals_alone(db: Path) -> None:
    assert meeting_brief.note_offered(PRINCIPAL, 3, NOW) is True
    assert meeting_brief.note_offered(PRINCIPAL, 4, NOW) is False
    assert meeting_brief.note_offered(PRINCIPAL, 1, NOW + timedelta(days=1)) is True
    conn = sqlite3.connect(str(db))
    rows = conn.execute("SELECT details_json, private_to_principal, private_to_person FROM audit_log").fetchall()
    conn.close()
    assert rows == [('{"listed": 3}', 1, None), ('{"listed": 1}', 1, None)]


async def test_a_failed_read_logs_its_type_alone(
    monkeypatch: pytest.MonkeyPatch, logged: Any, gates: dict[str, Any]
) -> None:
    monkeypatch.setattr(meeting_brief, "_load_person", lambda pid: TEAMMATE)

    async def _boom(*_a: object) -> list[Any]:
        raise meeting_brief.CalendarUnavailable("TimeoutError")

    monkeypatch.setattr(meeting_brief, "_read_window", _boom)
    await meeting_brief.refresh(2)
    assert meeting_brief.rows_for(TEAMMATE) == []
    assert "TimeoutError" in logged.text and "tess" not in logged.text


def _table_counts(db: Path) -> dict[str, int]:
    if not db.exists():
        return {}
    conn = sqlite3.connect(str(db))
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return {n: conn.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in names}  # noqa: S608
    finally:
        conn.close()


@pytest.fixture()
def page(gates: dict[str, Any], db: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """The page's read as the principal on local login."""
    from openexecutive.api.routes import chat as chat_route

    gates.update(signing=False, local=True)
    monkeypatch.setattr(chat_route, "_resolve_caller_person_id", lambda _r: 1)
    monkeypatch.setattr(meeting_brief, "_now", lambda: NOW)
    return _client()


def test_the_page_reads_one_meeting_with_who_is_outside_and_writes_nothing(
    page: TestClient, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = [_event("e1", 2, attendees=(
        "Olga Out <olga@customer.example>", "Tess <tess@acme.com>", "fred1984@gmail.com",
    ))]
    reads = _stub_reads(monkeypatch, events)
    ref = meeting_brief.ref_for(1, "e1")
    before = _table_counts(db)
    res = page.get(f"/today/meetings/{ref}")
    assert res.status_code == 200, res.text
    assert res.json() == {
        "meeting": {
            "ref": ref, "day": "2026-12-02", "start": "2026-12-02T11:00:00+01:00",
            "end": "2026-12-02T12:00:00+01:00", "title": "Quarterly review", "outside": 2,
            "prepared": False, "href": f"/briefing/prepare/{ref}", "brief_href": None,
        },
        "attendees": [
            {"name": "Olga Out", "email": "olga@customer.example"},
            {"name": "", "email": "fred1984@gmail.com"},
        ],
        "parties": [],
    }
    assert reads == [1]
    assert _table_counts(db) == before


def test_the_page_finds_a_meeting_past_the_listed_eight(page: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_reads(monkeypatch, [_event(f"e{i}", 2 + i) for i in range(10)])
    assert page.get(f"/today/meetings/{meeting_brief.ref_for(1, 'e9')}").status_code == 200


@pytest.mark.parametrize("case", ["gone", "someone_elses", "not_a_ref", "declined", "off", "from_host"])
def test_the_page_answers_404(
    page: TestClient, gates: dict[str, Any], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _stub_reads(monkeypatch, [_event("e1", 2), _event("no", 3, response="declined")])
    ref = meeting_brief.ref_for(1, "e1")
    headers: dict[str, str] = {}
    if case == "gone":
        ref = meeting_brief.ref_for(1, "deleted-event")
    elif case == "someone_elses":
        ref = meeting_brief.ref_for(2, "e1")
    elif case == "not_a_ref":
        ref = "abc"
    elif case == "declined":
        ref = meeting_brief.ref_for(1, "no")
    elif case == "off":
        gates["switch"] = ""
    elif case == "from_host":
        headers["x-caller-surface"] = "host"
    res = page.get(f"/today/meetings/{ref}", headers=headers)
    assert res.status_code == 404
    assert res.json()["detail"]["code"] == "gone"


def test_the_page_refuses_a_teammate_on_local_login(page: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.api.routes import chat as chat_route

    _stub_reads(monkeypatch, [_event("e1", 2)])
    monkeypatch.setattr(chat_route, "_resolve_caller_person_id", lambda _r: 2)
    res = page.get(f"/today/meetings/{meeting_brief.ref_for(2, 'e1')}", headers={"x-caller-email": "tess@acme.com"})
    assert res.status_code == 404


def test_a_calendar_that_cant_be_read_is_a_503_and_unconnected_a_404(
    page: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    reason = {"code": "TimeoutError"}

    async def _fail(*_a: object) -> list[Any]:
        raise meeting_brief.CalendarUnavailable(reason["code"])

    monkeypatch.setattr(meeting_brief, "_read_window", _fail)
    ref = meeting_brief.ref_for(1, "e1")
    assert page.get(f"/today/meetings/{ref}").status_code == 503
    reason["code"] = meeting_brief.NOT_CONNECTED
    assert page.get(f"/today/meetings/{ref}").status_code == 404


async def test_the_read_needs_the_mailbox_open_as_theirs(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.delegation import calendar, gmail

    asked: list[Any] = []

    async def _status(email: str, *, gmail: Any = None, notify: bool = True) -> str:
        assert notify is False
        return "error"

    async def _events(*a: Any, **k: Any) -> list[Any]:
        asked.append(a)
        return []

    monkeypatch.setattr(gmail, "gmail_for", lambda email: object())
    monkeypatch.setattr(gmail, "gmail_status", _status)
    monkeypatch.setattr(calendar, "events_for", _events)
    with pytest.raises(meeting_brief.CalendarUnavailable, match=meeting_brief.NOT_CONNECTED):
        await meeting_brief._read_window(PRINCIPAL, NOW, TZ)
    assert asked == []


# --------------------------------------------------------------------------- #
# What is held, and for whom
# --------------------------------------------------------------------------- #


def _hold(person_id: int, email: str, *, age: float = 0) -> meeting_brief.Meeting:
    row = meeting_brief.Meeting(
        ref="AbCdEfGhIjKlMnOpQrStUv", day="2099-01-01", start="2099-01-01T10:00:00+01:00",
        end="2099-01-01T11:00:00+01:00", title="Review", outside=1,
    )
    meeting_brief._cache[person_id] = (meeting_brief.time.monotonic() - age, email, (row,))
    return row


def test_a_list_read_for_another_address_is_not_served() -> None:
    _hold(2, "tess@acme.com")
    assert len(meeting_brief.rows_for(TEAMMATE)) == 1
    repointed = TEAMMATE.model_copy(update={"email": "someone.else@acme.com"})
    assert meeting_brief.rows_for(repointed) == []
    _hold(2, "tess@acme.com")
    assert meeting_brief.rows_for(TEAMMATE.model_copy(update={"email": " Tess@ACME.com "})) != []


def test_a_list_past_its_age_is_dropped() -> None:
    _hold(2, "tess@acme.com", age=meeting_brief._HARD_MAX_AGE_SECONDS + 1)
    assert meeting_brief.rows_for(TEAMMATE) == []
    assert 2 not in meeting_brief._cache


def test_a_refused_load_drops_the_held_list(gates: dict[str, Any]) -> None:
    _hold(2, "tess@acme.com")
    meeting_brief._queued[2] = meeting_brief.time.monotonic()
    assert meeting_brief.home_person(2, _request(Caller("user", "tess@acme.com"))) == TEAMMATE
    assert 2 in meeting_brief._cache
    gates["delegation"].discard(2)
    assert meeting_brief.home_person(2, _request(Caller("user", "tess@acme.com"))) is None
    assert 2 not in meeting_brief._cache and 2 not in meeting_brief._queued


def test_turning_act_as_me_or_read_my_calendar_off_drops_it(db: Path) -> None:
    from openexecutive.delegation import calendar
    from openexecutive.delegation import settings as delegation_settings

    _hold(2, "tess@acme.com")
    calendar.set_enabled(2, True, updated_by="test", db_path=db)
    assert 2 in meeting_brief._cache
    calendar.set_enabled(2, False, updated_by="test", db_path=db)
    assert 2 not in meeting_brief._cache
    _hold(2, "tess@acme.com")
    delegation_settings.set_enabled(2, False, updated_by="test", db_path=db)
    assert 2 not in meeting_brief._cache


@pytest.mark.parametrize("secret", ["", "the-same-server-secret"])
def test_refs_are_stable_per_install_and_differ_between_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    from openexecutive.memory import episodic

    monkeypatch.setenv("BACKEND_SHARED_SECRET", secret)
    monkeypatch.setattr(episodic, "DB_PATH", tmp_path / "one.db")
    first = meeting_brief.ref_for(1, "e1")
    meeting_brief.reset()  # a restart reads the same key back
    assert meeting_brief.ref_for(1, "e1") == first
    monkeypatch.setattr(episodic, "DB_PATH", tmp_path / "two.db")
    assert meeting_brief.ref_for(1, "e1") != first
    monkeypatch.setattr(episodic, "DB_PATH", tmp_path / "one.db")
    assert meeting_brief.ref_for(1, "e1") == first


def test_the_key_is_the_installs_random_one(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import base64
    import hashlib
    import hmac

    monkeypatch.setenv("BACKEND_SHARED_SECRET", "a-server-secret")
    ref = meeting_brief.ref_for(1, "e1")
    conn = sqlite3.connect(str(db))
    (key,) = conn.execute("SELECT key FROM meeting_brief_key").fetchone()
    conn.close()
    assert len(key) == 32
    want = base64.urlsafe_b64encode(hmac.new(key, b"1:e1", hashlib.sha256).digest()).decode()[:22]
    assert ref == want
    for guess in (b"a-server-secret", hmac.new(b"a-server-secret", b"meeting-brief-ref", hashlib.sha256).digest()):
        assert ref != base64.urlsafe_b64encode(hmac.new(guess, b"1:e1", hashlib.sha256).digest()).decode()[:22]


def test_a_key_that_cant_be_made_is_a_404_on_the_page(
    page: TestClient, monkeypatch: pytest.MonkeyPatch, logged: Any
) -> None:
    _stub_reads(monkeypatch, [_event("e1", 2)])
    ref = meeting_brief.ref_for(1, "e1")
    meeting_brief.reset()

    def _locked(*_a: object, **_k: object) -> bytes:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(meeting_brief, "_install_key", _locked)
    today_logger = logging.getLogger(today_route.__name__)
    seen = _Records()
    today_logger.addHandler(seen)
    monkeypatch.setattr(today_logger, "level", logging.DEBUG)
    try:
        res = page.get(f"/today/meetings/{ref}")
    finally:
        today_logger.removeHandler(seen)
    assert res.status_code == 404 and res.json()["detail"]["code"] == "gone"
    assert "OperationalError" in seen.text and "locked" not in seen.text


def test_a_mismatched_address_drops_the_entry() -> None:
    _hold(2, "tess@acme.com")
    assert meeting_brief.rows_for(TEAMMATE.model_copy(update={"email": "new.holder@acme.com"})) == []
    assert 2 not in meeting_brief._cache
    assert meeting_brief.rows_for(TEAMMATE) == []  # gone for the old address too


@pytest.mark.parametrize("off", ["delegation", "switch", "repointed"])
async def test_a_read_finished_after_a_switch_went_off_keeps_nothing(
    gates: dict[str, Any], monkeypatch: pytest.MonkeyPatch, off: str
) -> None:
    monkeypatch.setattr(meeting_brief, "_now", lambda: NOW)

    async def _read(person: Person, now: datetime, tz: Any) -> list[CalendarEvent]:
        # Turned off while the calendar was being read.
        if off == "delegation":
            gates["delegation"].discard(2)
        elif off == "switch":
            gates["switch"] = ""
        else:
            gates["people"][2] = TEAMMATE.model_copy(update={"email": "new.holder@acme.com"})
        return [_event("e1", 2)]

    monkeypatch.setattr(meeting_brief, "_read_window", _read)
    await meeting_brief.refresh(2)
    assert 2 not in meeting_brief._cache


async def test_a_read_for_someone_already_off_reads_nothing(
    gates: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = _stub_reads(monkeypatch, [_event("e1", 2)])
    gates["erp"] = False
    await meeting_brief.refresh(2)
    assert reads == [] and 2 not in meeting_brief._cache


async def test_the_reads_record_no_sign_in_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.delegation import gmail, sign_in_notice

    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(sign_in_notice, "record", lambda email, status: recorded.append((email, status)))

    async def _broken(address: str, *, gmail: Any = None) -> str:
        return "auth_error"

    monkeypatch.setattr(gmail, "_gmail_status", _broken)
    client = gmail.DelegateGmail.__new__(gmail.DelegateGmail)  # a real client's type, never opened
    monkeypatch.setattr(gmail, "gmail_for", lambda email: client)
    with pytest.raises(meeting_brief.CalendarUnavailable):
        await meeting_brief._read_window(PRINCIPAL, NOW, TZ)
    assert recorded == []
    # Any other caller still records it.
    await gmail.gmail_status("pat@acme.com", gmail=client)
    assert recorded == [("pat@acme.com", "auth_error")]


# --------------------------------------------------------------------------- #
# The published shape
# --------------------------------------------------------------------------- #


def test_meeting_item_is_published_as_agreed() -> None:
    from openexecutive.api.main import create_app

    spec = create_app().openapi()
    schemas = spec["components"]["schemas"]
    item = schemas["MeetingItem"]
    assert item["type"] == "object"
    assert set(item["required"]) == {"ref", "day", "start", "end", "title", "outside", "prepared", "href"}
    assert {k: v.get("type") for k, v in item["properties"].items()} == {
        "ref": "string", "day": "string", "start": "string", "end": "string", "title": "string",
        "outside": "integer", "prepared": "boolean", "href": "string", "brief_href": None,
    }
    # Added after the first release, and optional: a prepared row's conversation.
    assert {t.get("type") for t in item["properties"]["brief_href"]["anyOf"]} == {"string", "null"}
    today = schemas["TodayResponse"]["properties"]["meetings_to_prepare"]
    assert today["type"] == "array" and today["items"]["$ref"].endswith("/MeetingItem")
    detail = spec["paths"]["/today/meetings/{ref}"]["get"]["responses"]["200"]["content"]["application/json"]
    assert detail["schema"]["$ref"].endswith("/MeetingDetail")
