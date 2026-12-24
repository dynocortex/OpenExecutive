"""A leaver's cards pass to the account owner (people/leaver_cards.py), who may
read and dismiss them and never approve them (api/routes/decisions.py)."""
from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.alerts import store as alert_store
from openexecutive.api.routes import decisions as decisions_route
from openexecutive.memory import decision_ledger, episodic, session_store
from openexecutive.people import leaver_cards
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store

OWNER = {"x-caller-email": "olivia@co.example"}
BEN = {"x-caller-email": "ben@co.example"}


@pytest.fixture(autouse=True)
def audited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, dict[str, Any]]]]:
    monkeypatch.chdir(tmp_path)
    path = Path("./episodic_memory.db").resolve()
    for module in (episodic, session_store, people_store, alert_store):
        monkeypatch.setattr(module, "DB_PATH", path)
    monkeypatch.setattr(decision_ledger, "_db_path", lambda: path)
    episodic.initialize_db(path)
    people_store.initialize_db(path)
    alert_store.initialize_db(path)
    for var in ("OE_LOCAL_LOGIN", "OE_PUBLIC_DEPLOYMENT", "BACKEND_SHARED_SECRET", "CALLER_ASSERTION_PUBLIC_KEYS"):
        monkeypatch.delenv(var, raising=False)
    rows: list[tuple[str, dict[str, Any]]] = []
    record = lambda event_type, summary, **kw: rows.append((event_type, kw))  # noqa: E731
    monkeypatch.setattr("openexecutive.audit.log_event", record)
    monkeypatch.setattr("openexecutive.audit.logger.log_event", record)
    people_registry.invalidate()
    yield rows
    people_registry.invalidate()


@pytest.fixture
def roster() -> dict[str, int]:
    owner = people_store.upsert_person(full_name="Olivia Owner", is_principal=True, email="olivia@co.example")
    dana = people_store.upsert_person(full_name="Dana Ops", email="dana@co.example")
    ben = people_store.upsert_person(full_name="Ben Teammate", email="ben@co.example")
    people_registry.invalidate()
    return {"owner": owner, "dana": dana, "ben": ben}


@pytest.fixture
def client() -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(decisions_route.router)
    with TestClient(app) as c:
        yield c


def _card(decision_class: str, approver: int, payload: dict[str, Any] | None = None) -> int:
    return decision_ledger.create_decision_instance(
        decision_class=decision_class, department="general", originating_session_id=None,
        proposed_payload=payload or {"person_id": approver, "why": "Restock ITEM-1", "doctype": "Material Request"},
        idempotency_key=None, gate_mode="propose", approver_person_id=approver, confidence=None,
    )


def _get(card_id: int) -> decision_ledger.DecisionInstance:
    card = decision_ledger.get_decision_instance(card_id)
    assert card is not None
    return card


def test_only_the_leavers_waiting_approver_only_cards_pass(roster: dict[str, int]) -> None:
    dana, ben = roster["dana"], roster["ben"]
    draft = _card("erpnext_draft", dana)
    app_action = _card("app_action", dana, {"action": "delete_chat", "card": "Delete the chat Q1"})
    reply = _card("delegation_reply", dana, {"person_id": dana, "draft_body": "Thanks, will do."})
    meeting = _card("meeting_scheduling", dana, {"title": "Sync"})
    bens = _card("erpnext_draft", ben)
    done = _card("erpnext_draft", dana)
    decision_ledger.mark_resolved(done, decision_ledger.STATUS_REJECTED, resolver_person_id=dana)

    people_store.archive_person(dana)

    for card_id in (draft, app_action, reply):
        card = _get(card_id)
        # Passed, and still the leaver's: every list and executor keyed on the
        # approver keeps reading it as theirs.
        assert card.passed_at and card.approver_person_id == dana
    for card_id in (meeting, bens, done):
        assert _get(card_id).passed_at is None


def test_the_principal_sees_a_passed_card_with_who_and_what(roster: dict[str, int], client: TestClient) -> None:
    dana = roster["dana"]
    reply = _card("delegation_reply", dana, {"person_id": dana, "from_name": "Acme", "draft_subject": "Re: order",
                                             "draft_body": "Thanks, will do."})
    people_store.archive_person(dana)
    got = client.get(f"/decisions/{reply}", headers=OWNER)
    assert got.status_code == 200
    body = got.json()
    assert body["passed_from"] == "Dana Ops"
    assert "Re: order" in body["passed_text"] and "Thanks, will do." in body["passed_text"]
    listed = client.get("/decisions", params={"decision_class": "delegation_reply"}, headers=OWNER).json()
    assert [c["id"] for c in listed] == [reply]


def test_an_erpnext_passed_card_reads_its_kind_and_why(roster: dict[str, int], client: TestClient) -> None:
    draft = _card("erpnext_draft", roster["dana"])
    people_store.archive_person(roster["dana"])
    text = client.get(f"/decisions/{draft}", headers=OWNER).json()["passed_text"]
    assert text == "An ERPNext draft they asked for\nRestock ITEM-1\nMaterial Request"


@pytest.mark.parametrize("decision_class", ["app_action", "delegation_reply", "erpnext_draft", "erpnext_rule"])
def test_nobody_approves_a_passed_card_and_the_principal_dismisses_it(
    roster: dict[str, int], client: TestClient, decision_class: str,
) -> None:
    card_id = _card(decision_class, roster["dana"], {"person_id": roster["dana"], "action": "delete_chat",
                                                     "card": "Delete the chat Q1", "why": "x"})
    people_store.archive_person(roster["dana"])
    refused = client.post(f"/decisions/{card_id}/approve", json={}, headers=OWNER)
    assert refused.status_code == 409
    assert "someone who has left" in refused.json()["detail"]
    assert _get(card_id).status == decision_ledger.STATUS_PROPOSED
    # A rule card's own check looks for its approver, who has left: the
    # principal check stands in for it.
    dismissed = client.post(f"/decisions/{card_id}/reject", json={"reason": ""}, headers=OWNER)
    assert dismissed.status_code == 200, dismissed.text
    card = _get(card_id)
    assert card.status == decision_ledger.STATUS_REJECTED and card.resolver_person_id == roster["owner"]


def test_a_teammate_never_sees_a_passed_card(roster: dict[str, int], client: TestClient) -> None:
    card_id = _card("erpnext_draft", roster["dana"])
    people_store.archive_person(roster["dana"])
    assert client.get(f"/decisions/{card_id}", headers=BEN).status_code == 404
    assert client.post(f"/decisions/{card_id}/reject", json={"reason": ""}, headers=BEN).status_code == 404
    assert client.get("/decisions", params={"decision_class": "erpnext_draft"}, headers=BEN).json() == []


def test_a_teammates_card_that_was_not_passed_stays_hidden_from_the_principal(
    roster: dict[str, int], client: TestClient,
) -> None:
    card_id = _card("erpnext_draft", roster["ben"])
    assert client.get(f"/decisions/{card_id}", headers=OWNER).status_code == 404
    assert client.get("/decisions", params={"decision_class": "erpnext_draft"}, headers=OWNER).json() == []


def test_a_passed_card_tapped_in_a_chat_app_is_refused(roster: dict[str, int]) -> None:
    import asyncio

    from fastapi import HTTPException

    card_id = _card("app_action", roster["dana"], {"action": "delete_chat", "card": "Delete the chat Q1"})
    people_store.archive_person(roster["dana"])
    # The leaver is archived: whoever taps, nothing is carried out.
    for who in (roster["dana"], roster["owner"]):
        with pytest.raises(HTTPException):
            asyncio.run(decisions_route.resolve_in_chat(card_id, people_store.get_person(who), approve=True))
    assert _get(card_id).status == decision_ledger.STATUS_PROPOSED


def test_the_principal_gets_one_private_home_notice_and_an_audit_row(
    roster: dict[str, int], audited: list[tuple[str, dict[str, Any]]],
) -> None:
    draft = _card("erpnext_draft", roster["dana"])
    reply = _card("delegation_reply", roster["dana"], {"person_id": roster["dana"]})
    people_store.archive_person(roster["dana"])
    alert = alert_store.get_alert_by_external(leaver_cards.SOURCE, f"person:{roster['dana']}")
    assert alert is not None and alert.routed_to_person_id == roster["owner"]
    assert alert.headline == "2 cards waiting on Dana Ops passed to you"
    assert f"- An ERPNext draft they asked for: [open it](/cards/{draft})" in alert.body
    assert f"- A reply to send from their mailbox: [open it](/cards/{reply})" in alert.body
    assert "private" in " ".join(alert.topic_tags)
    (row,) = [kw for event, kw in audited if event == "cards_passed_to_principal"]
    assert row["principal_only"] is True
    assert row["details"]["cards"] == sorted(
        [{"id": draft, "class": "erpnext_draft"}, {"id": reply, "class": "delegation_reply"}], key=lambda c: c["id"],
    )
    # Ids and kinds only, never what the card says.
    assert "Restock" not in json.dumps(row)


def test_nothing_passes_and_no_notice_without_cards(roster: dict[str, int]) -> None:
    people_store.archive_person(roster["dana"])
    assert alert_store.get_alert_by_external(leaver_cards.SOURCE, f"person:{roster['dana']}") is None


def test_the_passed_classes_are_the_approver_only_ones() -> None:
    classes = leaver_cards.passed_classes()
    assert {"delegation_reply", "delegation_actions", "delegation_invite", "app_action", "erpnext_draft",
            "erpnext_rule"} <= set(classes)
    assert "meeting_scheduling" not in classes and "department_action" not in classes
