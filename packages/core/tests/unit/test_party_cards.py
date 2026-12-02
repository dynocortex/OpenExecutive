# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""The party link confirm card (people/party_cards.py) and the People page's
routes (api/routes/party_links.py): asked once per domain, the person's
alone, Yes confirms the parties ticked, No (or Dismiss) wins, ignored it
closes, at most 5 new a day and 10 open, and a count on the people badge."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.memory.decision_ledger import (
    STATUS_AUTO_NO_RESPONSE,
    get_decision_instance,
    list_instances,
)
from openexecutive.orchestrator import erpnext_tool_pin
from openexecutive.people import party_cards as pc
from openexecutive.people import party_links as pl
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store
from openexecutive.people.party_links import Party

from .test_delegation_tools import OWNER, TEAM, db, fresh_turn_state  # noqa: F401

METRO = Party("Customer", "Metro Transit Works", "Metro Transit Works")
B_BUILD = Party("Customer", "Brightline Builders", "Brightline Builders")
B_SUPPLY = Party("Supplier", "Brightline Supply", "Brightline Supply")
LORRAINE = "lorraine.castillo@metrotransit.example"


@pytest.fixture
def linked(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    principal = people_store.upsert_person(full_name="Olivia Owner", is_principal=True, email=OWNER)
    teammate = people_store.upsert_person(full_name="Ben Teammate", role="Ops", email=TEAM)
    contact = people_store.upsert_person(full_name="Lorraine Castillo", kind="contact", email=LORRAINE)
    people_registry.invalidate()
    monkeypatch.setenv("ERPNEXT_PARTY_LINKS", "all")
    monkeypatch.setattr(erpnext_tool_pin, "TOOL_DIGESTS", {**erpnext_tool_pin.TOOL_DIGESTS, pl.TOOL: "0" * 64})
    monkeypatch.setattr("openexecutive.delegation.settings.can_delegate", lambda p: p is not None and p.kind == "team")
    monkeypatch.setattr("openexecutive.delegation.settings.is_enabled", lambda pid, **_k: True)
    monkeypatch.setattr("openexecutive.delegation.verified.caller_refusal",
                        lambda caller, email: None if getattr(caller, "email", None) == email else "not_yours")
    monkeypatch.setattr("openexecutive.audit.log_event", lambda *_a, **_k: None)
    pl.keep(principal, [("metrotransit.example", METRO), ("brightline.example", B_BUILD),
                        ("brightline.example", B_SUPPLY)])
    return SimpleNamespace(principal=principal, teammate=teammate, contact=contact)


def _me(email: str = OWNER) -> SimpleNamespace:
    return SimpleNamespace(kind="user", email=email)


def _person(person_id: int) -> Any:
    return people_store.get_person(person_id)


def _cards(person_id: int) -> list[Any]:
    return pc.open_cards(person_id)


def test_one_card_per_domain_naming_only_a_people_contact(linked: SimpleNamespace) -> None:
    left = pc.offer(linked.principal, [(LORRAINE, "Lorraine Castillo"), ("ap@metrotransit.example", ""),
                                       ("jo@brightline.example", ""), ("x@gmail.com", ""), (OWNER, "")])
    assert left == 2
    by_domain = {pc._payload(c)["domain"]: pc._payload(c) for c in _cards(linked.principal)}
    assert set(by_domain) == {"metrotransit.example", "brightline.example"}
    assert by_domain["metrotransit.example"]["met_through"] == "Lorraine Castillo"
    assert by_domain["brightline.example"]["met_through"] == ""
    assert by_domain["metrotransit.example"]["private"] is True
    assert all("@" not in str(p) for p in by_domain.values())
    # Asked once: never again, whatever becomes of the card.
    assert pc.offer(linked.principal, [(LORRAINE, "")]) == 0


def test_yes_confirms_the_ticked_parties_and_no_wins(linked: SimpleNamespace) -> None:
    pc.offer(linked.principal, [(LORRAINE, ""), ("jo@brightline.example", "")])
    cards = {pc._payload(c)["domain"]: c for c in _cards(linked.principal)}
    pc.answer(cards["metrotransit.example"], _person(linked.principal), _me(), None)
    assert pl.party_for(linked.principal, LORRAINE).source == "confirmed"  # type: ignore[union-attr]
    several = cards["brightline.example"]
    with pytest.raises(pc.AnswerRefused, match="Tick"):
        pc.answer(several, _person(linked.principal), _me(), None)
    supply = [p["party_name"] for p in pc._payload(several)["parties"]].index("Brightline Supply")
    pc.answer(several, _person(linked.principal), _me(), [supply])
    assert pl.party_for(linked.principal, "jo@brightline.example") == pl.Link(
        "Supplier", "Brightline Supply", "Brightline Supply", "confirmed")
    with pytest.raises(pc.AnswerRefused, match="already"):
        pc.answer(get_decision_instance(several.id), _person(linked.principal), _me(), [])


def test_none_of_them_and_dismiss_are_no(linked: SimpleNamespace) -> None:
    pc.offer(linked.principal, [(LORRAINE, ""), ("jo@brightline.example", "")])
    cards = {pc._payload(c)["domain"]: c for c in _cards(linked.principal)}
    pc.answer(cards["brightline.example"], _person(linked.principal), _me(), [])
    assert pl.match(linked.principal, "jo@brightline.example") is None
    pc.answer(cards["metrotransit.example"], _person(linked.principal), _me(), [])
    assert pl.match(linked.principal, LORRAINE) is None


def test_dismiss_only_closes_the_card(linked: SimpleNamespace) -> None:
    pc.offer(linked.principal, [(LORRAINE, "")])
    [card] = _cards(linked.principal)
    pc.dismissed(card)
    assert pl.match(linked.principal, LORRAINE) is not None


def test_only_its_person_proven_theirs_answers_and_never_with_links_off(
    linked: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pc.offer(linked.principal, [(LORRAINE, "")])
    [card] = _cards(linked.principal)
    with pytest.raises(pc.AnswerRefused) as gone:
        pc.answer(card, _person(linked.teammate), _me(TEAM), None)
    assert gone.value.status == 404
    with pytest.raises(pc.AnswerRefused) as not_yours:
        pc.answer(card, _person(linked.principal), _me(TEAM), None)
    assert not_yours.value.status == 403
    monkeypatch.setenv("ERPNEXT_PARTY_LINKS", "off")
    with pytest.raises(pc.AnswerRefused) as off:
        pc.answer(card, _person(linked.principal), _me(), None)
    assert off.value.status == 409
    assert pc.waiting(linked.principal) == 0


def test_limits_and_the_fourteen_days(linked: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    pl.keep(linked.principal, [(f"d{i}.example", Party("Customer", f"C{i}", f"C{i}")) for i in range(12)])
    assert pc.offer(linked.principal, [(f"a@d{i}.example", "") for i in range(12)]) == pc.NEW_PER_DAY
    assert pc.offer(linked.principal, [(f"a@d{i}.example", "") for i in range(12)]) == 0
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(pc, "_made_today", lambda _pid, _now: 0)
    assert pc.offer(linked.principal, [(f"a@d{i}.example", "") for i in range(12)], now=tomorrow) == (
        pc.OPEN_MAX - pc.NEW_PER_DAY)
    assert len(_cards(linked.principal)) == pc.OPEN_MAX
    monkeypatch.setattr(pc, "_live", lambda card, now: False)
    assert pc.expire(linked.principal) == pc.OPEN_MAX
    statuses = {c.status for c in list_instances(pc.DECISION_CLASS, approver_person_id=linked.principal)}
    assert statuses == {STATUS_AUTO_NO_RESPONSE}


def test_the_keepers_pass_counts_received_mail_only_when_authenticated(linked: SimpleNamespace) -> None:
    from openexecutive.people.contact_keeper import Seen, _party_cards

    seen = {
        "nobody@metrotransit.example": Seen(),  # nothing they did: not a correspondent
        # Only on a meeting: its author wrote the address, so no card.
        "guest@metrotransit.example": Seen(met=3),
        "jo@brightline.example": Seen(wrote=1),
    }
    everyone = people_store.list_people(include_contacts=True)
    assert asyncio.run(_party_cards(linked.principal, seen, everyone)) == 1
    assert [pc._payload(c)["domain"] for c in _cards(linked.principal)] == ["brightline.example"]


def test_homes_pass_is_the_principals_contacts_only(linked: SimpleNamespace) -> None:
    assert pc.contacts_candidates(linked.teammate) == []
    assert pc.after_home_read(linked.principal) == 1
    [card] = _cards(linked.principal)
    assert pc._payload(card)["met_through"] == "Lorraine Castillo"


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from openexecutive.api.routes import badges, decisions, party_links

    for var in ("OE_LOCAL_LOGIN", "OE_PUBLIC_DEPLOYMENT"):
        monkeypatch.delenv(var, raising=False)
    app = FastAPI()
    for router in (party_links.router, decisions.router, badges.router):
        app.include_router(router)
    return TestClient(app)


def _as(email: str) -> dict[str, str]:
    return {"x-caller-email": email}


def test_the_people_page_shows_answers_and_forgets_ones_own(
    linked: SimpleNamespace, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openexecutive.api.caller.caller", lambda request: _me(request.headers["x-caller-email"]))
    pc.offer(linked.principal, [(LORRAINE, "Lorraine Castillo")])
    shown = client.get("/party-links", headers=_as(OWNER)).json()
    [card] = shown["cards"]
    assert card["domain"] == "metrotransit.example" and card["met_through"] == "Lorraine Castillo"
    assert client.get("/badges", headers=_as(OWNER)).json()["counts"]["people"] == 1
    # A teammate sees nothing of it, and can't answer it.
    assert client.get("/party-links", headers=_as(TEAM)).json()["cards"] == []
    assert client.get("/badges", headers=_as(TEAM)).json()["counts"]["people"] == 0
    assert client.post(f"/decisions/{card['decision_id']}/approve", json={}, headers=_as(TEAM)).status_code in (403, 404)
    answered = client.post(f"/decisions/{card['decision_id']}/approve", json={}, headers=_as(OWNER))
    assert answered.status_code == 200
    assert pl.party_for(linked.principal, LORRAINE).source == "confirmed"  # type: ignore[union-attr]
    assert client.post("/party-links/forget", headers=_as(OWNER)).status_code == 204
    assert pl.listed(linked.principal) == [] and pl.party_for(linked.principal, LORRAINE) is None
    # Nothing of the answers stays in the ledger.
    assert list_instances(pc.DECISION_CLASS, approver_person_id=linked.principal) == []


def test_a_contacts_link_is_the_principals_and_set_from_their_list(
    linked: SimpleNamespace, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openexecutive.api.caller.caller", lambda request: _me(request.headers["x-caller-email"]))
    got = client.get(f"/people/{linked.contact}/party-link", headers=_as(OWNER)).json()
    assert got["link"]["party_name"] == "Metro Transit Works" and got["source"] == "domain"
    assert {c["party_name"] for c in got["choices"]} == {"Metro Transit Works", "Brightline Builders",
                                                          "Brightline Supply"}
    assert client.get(f"/people/{linked.contact}/party-link", headers=_as(TEAM)).status_code == 404
    put = client.put(f"/people/{linked.contact}/party-link", headers=_as(OWNER),
                     json={"party_type": "Supplier", "party_name": "Brightline Supply"})
    assert put.status_code == 204
    got = client.get(f"/people/{linked.contact}/party-link", headers=_as(OWNER)).json()
    assert (got["link"]["party_name"], got["source"]) == ("Brightline Supply", "confirmed")
    bad = client.put(f"/people/{linked.contact}/party-link", headers=_as(OWNER),
                     json={"party_type": "Customer", "party_name": "Not On The List"})
    assert bad.status_code == 409


def test_every_route_is_404_with_links_off(linked: SimpleNamespace, client: TestClient,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERPNEXT_PARTY_LINKS", "off")
    assert client.get("/party-links", headers=_as(OWNER)).status_code == 404
    assert client.get(f"/people/{linked.contact}/party-link", headers=_as(OWNER)).status_code == 404
    assert client.post("/party-links/forget", headers=_as(OWNER)).status_code == 404


def test_the_card_is_never_in_a_chat_app_or_an_alert() -> None:
    from openexecutive.api.routes.decisions import CHAT_CARD_CLASSES, DECISION_CLASSES

    spec = DECISION_CLASSES[pc.DECISION_CLASS]
    assert spec.approver_only and spec.alert_source is None and not spec.principal_only
    assert pc.DECISION_CLASS not in CHAT_CARD_CLASSES
