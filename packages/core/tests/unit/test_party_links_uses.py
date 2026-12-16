# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""Party links in use: labels in the speaker's own Act as me reads (only
authenticated senders and meetings of theirs, code-made, the party's name
as ERPNext data, never in a workflow's read of its creator's mailbox), and
Home's trigger for the day's read."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.delegation.gmail import CalendarEvent, MailThread, ThreadSummary
from openexecutive.orchestrator import erpnext_tool_pin
from openexecutive.orchestrator import mail_read_tools as mr
from openexecutive.people import party_links as pl
from openexecutive.people.party_links import Party

from .test_delegation_tools import DANA, OWNER, _msg, _session, db, fresh_turn_state  # noqa: F401
from .test_mail_read_tools import (  # noqa: F401
    CalendarMailbox,
    Mailbox,
    _calendar,
    _read,
    _search,
    calendar_on,
    roster,
)

METRO = Party("Customer", "Metro Transit Works", "Metro Transit Works")
LORRAINE = "lorraine.castillo@metrotransit.example"


@pytest.fixture
def linked(roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setenv("ERPNEXT_PARTY_LINKS", "all")
    monkeypatch.setattr(erpnext_tool_pin, "TOOL_DIGESTS", {**erpnext_tool_pin.TOOL_DIGESTS, pl.TOOL: "0" * 64})
    monkeypatch.setattr("openexecutive.delegation.settings.can_delegate", lambda p: p is not None and p.kind == "team")
    monkeypatch.setattr("openexecutive.delegation.settings.is_enabled", lambda pid, **_k: True)
    pl.keep(roster.principal, [("metrotransit.example", METRO)])
    return roster


def _summary(sender: str, authenticated: bool, thread_id: str = "t1") -> ThreadSummary:
    return ThreadSummary(id=thread_id, subject="Order", sender=sender, date="Mon", sender_authenticated=authenticated)


def test_an_authenticated_sender_gets_a_label_by_web_domain(linked: SimpleNamespace) -> None:
    mailbox = Mailbox(search=[_summary(f"Lorraine <{LORRAINE}>", True), _summary(f"Fake <{LORRAINE}>", False, "t2")])
    result = _search(_session(mailbox), {"query": "order"})
    real, spoofed = result["threads"]
    # The label sits on the thread it was proven for, never on a spoof from
    # the same address.
    label = real["party"]
    assert "party" not in spoofed and label["matched"] == "by web domain"
    assert label["kind"] == "a customer in ERPNext"
    assert "Metro Transit Works" in label["party"] and "<untrusted_content" in label["party"]
    assert "never proof" in result["note"]


@pytest.mark.parametrize("sender", [f"Fake <{LORRAINE}>", "Someone <someone@gmail.com>", f"Olivia <{OWNER}>"])
def test_no_label_for_unauthenticated_free_mail_or_own_senders(linked: SimpleNamespace, sender: str) -> None:
    authenticated = not sender.startswith("Fake")
    result = _search(_session(Mailbox(search=[_summary(sender, authenticated)])), {"query": "order"})
    assert all("party" not in t for t in result["threads"]) and "never proof" not in result["note"]


def test_a_confirmed_link_says_so(linked: SimpleNamespace) -> None:
    pl.answer(linked.principal, "metrotransit.example", yes=[METRO], no=[])
    result = _search(_session(Mailbox(search=[_summary(LORRAINE, True)])), {"query": "order"})
    assert result["threads"][0]["party"]["matched"] == "confirmed"


def test_a_thread_labels_its_authenticated_outside_senders_only(linked: SimpleNamespace) -> None:
    mailbox = Mailbox()
    mailbox.threads["t1"] = MailThread(id="t1", messages=[
        replace(_msg(1, LORRAINE, "Can you confirm the order?"), sender_authenticated=True),
        _msg(2, OWNER, "Yes.", labels=["SENT"]),
        _msg(3, LORRAINE, "New bank details attached."),
    ])
    result = _read(_session(mailbox), {"thread_id": "t1"})
    # Only message 1 was proven; 3, from the same address, wasn't.
    [label] = result["party_labels"]
    assert label["messages"] == [1] and "address" not in label
    mailbox.threads["t1"] = MailThread(id="t1", messages=[_msg(1, LORRAINE, "Unsigned")])
    assert "party_labels" not in _read(_session(mailbox), {"thread_id": "t1"})


def test_the_calendar_gets_no_labels(linked: SimpleNamespace, calendar_on: None) -> None:
    # Its addresses are whatever each event's author wrote: nothing proves them.
    mailbox = CalendarMailbox([
        CalendarEvent(id="e1", title="Review", start="2026-10-14T16:00:00+00:00", end="2026-10-14T16:30:00+00:00",
                      organizer=OWNER, attendees=(f"Lorraine <{LORRAINE}>",), response="organizer"),
    ])
    result = _calendar(_session(mailbox), {"start": "2026-10-14"})
    assert "party_labels" not in result and "never proof" not in result["note"]


def test_addresses_looked_at_are_capped(linked: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.people.store import get_person

    seen: list[str] = []
    real = pl.match

    def counting(*a: Any, **k: Any) -> Any:
        seen.append(a[1])
        return real(*a, **k)

    monkeypatch.setattr(pl, "match", counting)
    many = [f"a{i}@x{i}.example" for i in range(pl.ADDRESSES_MAX + 10)]
    pl.labels(get_person(linked.principal), many)
    assert len(seen) == pl.ADDRESSES_MAX


def test_no_label_when_links_are_off_or_in_a_workflows_read(
    linked: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    writer = SimpleNamespace(person=SimpleNamespace(id=linked.principal))

    async def as_creator() -> dict[str, Any]:
        token = mr.AS_CREATOR.set(object())  # type: ignore[arg-type]
        try:
            return await mr._party_labels(writer, [LORRAINE])
        finally:
            mr.AS_CREATOR.reset(token)

    assert asyncio.run(as_creator()) == {}
    monkeypatch.setenv("ERPNEXT_PARTY_LINKS", "off")
    assert "party" not in _search(_session(Mailbox(search=[_summary(LORRAINE, True)])), {"query": "order"})["threads"][0]


def test_home_queues_the_days_read_after_it_answers(roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openexecutive.api.routes import today as today_route

    queued: list[tuple[Any, Any]] = []

    async def fake(person_id: int, caller: Any) -> bool:
        queued.append((person_id, caller))
        return False

    monkeypatch.setattr(pl, "refresh_after_home", fake)
    for var in ("OE_LOCAL_LOGIN", "OE_PUBLIC_DEPLOYMENT"):
        monkeypatch.delenv(var, raising=False)
    app = FastAPI()
    app.include_router(today_route.router)
    # Home's own work isn't under test here: it is worked out once.
    real, made = today_route._today_for, {}

    def once(*args: Any, **kwargs: Any) -> Any:
        if "home" not in made:
            made["home"] = real(*args, **kwargs)
        return made["home"]

    monkeypatch.setattr(today_route, "_today_for", once)
    client = TestClient(app)
    client.get("/today", headers={"x-caller-email": OWNER})
    client.get("/today", headers={"x-caller-email": OWNER, "sec-fetch-site": "same-origin"})
    # Another site's page never spends the person's day's read.
    client.get("/today", headers={"x-caller-email": OWNER, "sec-fetch-site": "cross-site"})
    client.get("/today", headers={"x-caller-email": OWNER, "sec-fetch-site": "same-site"})
    assert [pid for pid, _c in queued] == [roster.principal, roster.principal]
