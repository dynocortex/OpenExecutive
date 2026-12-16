# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""Who decides, used for cards (integrations/erpnext_card_authority.py and
erpnext_credit.erp_approver): a card's "who submits it" line, worked out once
as its approver looks, and the credit raise's approver passing both People's
gate and ERPNext's rules, never falling back to People alone."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.integrations import erpnext_authority as authority
from openexecutive.integrations import erpnext_card_authority as card_authority
from openexecutive.integrations import erpnext_credit as credit
from openexecutive.integrations import erpnext_drafts as drafts
from openexecutive.people import store as people_store
from openexecutive.people.models import AuthorityScope

from .test_delegation_tools import OWNER, db, fresh_turn_state  # noqa: F401
from .test_erpnext_authority import VECTOR, _answer
from .test_erpnext_drafts import FakeErpnext, erp, roster, signed  # noqa: F401
from .test_erpnext_who_decides import live  # noqa: F401
from .test_watch_jobs import alerts_db  # noqa: F401

COMPANY = VECTOR["call"]["company"]
FACTS = {"company": COMPANY, "amount": 6000.0, "currency": "USD"}
NO = _answer(decides="no", code="no_submit", reason="may not submit Purchase Orders in ERPNext")


def test_the_facts_come_from_erpnexts_check_only_for_a_priced_draft_the_read_takes() -> None:
    fields = {"company": COMPANY, "supplier": "Orion"}
    priced = {"grand_total": 5000.0, "currency": "EUR", "base_grand_total": 6000.0, "company_currency": "USD"}
    assert card_authority.decide_facts("Purchase Order", fields, priced) == FACTS
    same = {"grand_total": 6000.0, "currency": "USD", "company_currency": "USD"}
    assert card_authority.decide_facts("Purchase Order", fields, same) == FACTS
    # No company currency stated: no facts, rather than a document's currency.
    assert card_authority.decide_facts("Purchase Order", fields, {"grand_total": 6000.0, "currency": "USD"}) is None
    assert card_authority.decide_facts("Purchase Order", fields, {**priced, "base_grand_total": float("inf")}) is None
    assert card_authority.decide_facts("ToDo", fields, priced) is None
    assert card_authority.decide_facts("Purchase Order", {}, priced) is None
    assert card_authority.decide_facts("Purchase Order", fields, {"currency": "usd", "grand_total": 1}) is None
    assert card_authority.decide_facts("Purchase Order", fields, {**priced, "base_grand_total": -1}) is None


def _card(person_id: int, facts: dict[str, Any] | None = FACTS) -> int:
    card_id, _new, _view = drafts.propose(
        people_store.get_person(person_id), "Purchase Order", {"company": COMPANY, "supplier": "Orion"},
        {"fields": [], "lines": [], "notes": []}, "why", asked_by="t", session_id=None, fingerprint="a" * 64,
        extra={"decide": facts} if facts else None,
    )
    return card_id


def _notes(person_id: int, erp: FakeErpnext | None = None) -> dict[int, list[str]]:
    person = people_store.get_person(person_id)
    cards = drafts.cards(person)
    asyncio.run(card_authority.annotate(person, cards, None))
    return {c.decision_id: c.notes for c in cards}


def test_off_until_live(erp: FakeErpnext, roster: SimpleNamespace, signed: dict[str, Any], alerts_db: Any) -> None:
    card = _card(roster.principal)
    assert _notes(roster.principal)[card] == []
    assert erp.calls == []


def test_no_line_when_the_approver_may_submit_and_worked_out_once(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any], alerts_db: Any,
) -> None:
    card = _card(live.principal)
    erp.replies.append(_answer())
    assert _notes(live.principal)[card] == []
    calls = len(erp.calls)
    assert _notes(live.principal)[card] == [] and len(erp.calls) == calls
    tool, sent = erp.calls[0]
    assert tool == "erpnext__may_decide" and sent["own"] is True and sent["person"] == OWNER


def test_the_principal_sees_who_may_with_the_reason_a_teammate_the_name_only(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any], alerts_db: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _card(live.principal)
    # The principal may not; the team in order: Ben no, Nina yes.
    erp.replies.extend([NO, NO, _answer()])
    [line] = _notes(live.principal)[card]
    assert line == card_authority.NEEDS_WITH_REASON.format(name="Nina Petrov", reason=VECTOR["result"]["reason"])
    assert line.startswith("Submitting it in the ERP needs Nina Petrov. The ERP's reason: ")
    monkeypatch.setenv("ERPNEXT_DRAFTS_TEAMMATES", "true")
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    theirs = _card(live.teammate)
    authority._cache.clear()
    erp.replies.extend([NO, _answer()])
    assert _notes(live.teammate)[theirs] == [card_authority.NEEDS.format(name="Nina Petrov")]


def test_nobody_or_an_unread_rule(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any], alerts_db: Any,
) -> None:
    card = _card(live.principal)
    # The rules unread: no line, and asked again on the next look.
    erp.replies.append(json.dumps({"error": "Too many who-decides reads now."}))
    assert _notes(live.principal)[card] == []
    erp.replies.extend([NO, NO, NO])
    assert _notes(live.principal)[card] == [card_authority.NOBODY]


def test_a_card_that_keeps_failing_stops_being_asked(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any], alerts_db: Any,
) -> None:
    card = _card(live.principal)
    # The hour's reads used up passes with time: not counted, asked again.
    for _ in range(card_authority.ATTEMPTS_MAX + 1):
        erp.replies.append(json.dumps({"error": "Too many who-decides reads now."}))
        assert _notes(live.principal)[card] == []
    # An answer this side can't use (another currency) is lasting: counted.
    for _ in range(card_authority.ATTEMPTS_MAX):
        authority._cache.clear()
        erp.replies.append(_answer(currency="EUR"))
        assert _notes(live.principal)[card] == []
    calls = len(erp.calls)
    assert _notes(live.principal)[card] == [] and len(erp.calls) == calls


def test_another_sites_page_never_triggers_the_reads(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any], alerts_db: Any,
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openexecutive.api.routes import erpnext_drafts as drafts_route

    _card(live.principal)
    app = FastAPI()
    app.include_router(drafts_route.router)
    client = TestClient(app)
    for site in ("cross-site", "same-site"):
        client.get("/erpnext/drafts", headers={"x-caller-email": OWNER, "sec-fetch-site": site})
    assert [t for t, _a in erp.calls if t == "erpnext__may_decide"] == []


def test_a_slow_erp_never_holds_the_list(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any], alerts_db: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _card(live.principal)
    monkeypatch.setattr(card_authority, "DEADLINE_S", 0.05)

    async def hang(*_a: Any, **_k: Any) -> Any:
        await asyncio.sleep(5)

    monkeypatch.setattr(card_authority, "_line", hang)
    import time

    started = time.monotonic()
    _notes(live.principal)
    assert time.monotonic() - started < 2


def test_only_the_approvers_own_cards_and_only_verified(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any], alerts_db: Any,
) -> None:
    card = _card(live.principal)
    no_facts = _card(live.principal, facts=None)
    signed["refusal"] = "unsigned"
    assert _notes(live.principal)[card] == [] and erp.calls == []
    signed["refusal"] = None
    erp.replies.append(_answer())
    assert _notes(live.principal)[no_facts] == []
    assert all(sent["own"] for _t, sent in erp.calls)


# --------------------------------------------------------------------------- #
# The credit raise
# --------------------------------------------------------------------------- #


def _credit_holder(roster: SimpleNamespace) -> Any:
    person_id = people_store.upsert_person(full_name="Cara Credit", email="cara@co.example")
    people_store.set_authority_scope(person_id, [AuthorityScope.CUSTOMER_CREDIT])
    return people_store.get_person(person_id)


def _approver(tapper: Any, principal: Any, refuse: frozenset[int] = frozenset()) -> Any:
    """The approver chosen (or why none), each accepted unless in ``refuse``
    (ERPNext's check as them refused: they can't see that customer)."""
    async def accept(person: Any) -> dict[str, Any] | None:
        return None if person.id in refuse else {"ok": True, "as": person.id}

    got = asyncio.run(credit.erp_approver(tapper, principal, COMPANY, "USD", accept))
    if isinstance(got, str):
        return got
    person, checked = got
    assert checked["as"] == person.id
    return person


def test_the_raise_goes_to_someone_who_passes_both_gates(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ERPNEXT_DRAFTS_TEAMMATES", "true")
    cara = _credit_holder(live)
    principal = people_store.get_person(live.principal)
    # Cara taps: she passes People's gate and ERPNext's: hers.
    erp.replies.append(_answer(doctype="Customer", action="raise_credit", amount=None, code="credit_role",
                               reason="holds Credit Manager, the role that may raise credit limits here"))
    assert _approver(cara, principal).id == cara.id
    assert erp.calls[-1][1]["action"] == "raise_credit" and "amount" not in erp.calls[-1][1]
    # ERPNext says no to Cara: the next one who passes both, the principal.
    authority._cache.clear()
    erp.replies.extend([
        _answer(doctype="Customer", action="raise_credit", amount=None, decides="no", code="credit_needs_role",
                reason="raising a credit limit needs Credit Manager"),
        _answer(doctype="Customer", action="raise_credit", amount=None, code="credit_role",
                reason="holds Credit Manager, the role that may raise credit limits here"),
    ])
    assert _approver(cara, principal).id == principal.id


def test_nobody_or_rules_unread_leaves_no_card_never_people_alone(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ERPNEXT_DRAFTS_TEAMMATES", "true")
    cara = _credit_holder(live)
    principal = people_store.get_person(live.principal)
    no = _answer(doctype="Customer", action="raise_credit", amount=None, decides="no", code="credit_needs_role",
                 reason="raising a credit limit needs Credit Manager")
    erp.replies.extend([no, no])
    assert _approver(cara, principal) == credit.NOBODY_BOTH
    authority._cache.clear()
    erp.replies.append(json.dumps({"error": "Reading who decides is off on this site."}))
    assert _approver(cara, principal) == credit.RULES_UNREAD


def test_with_separation_of_duties_the_principals_raise_goes_to_someone_else(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ERPNEXT_DRAFTS_TEAMMATES", "true")
    monkeypatch.setattr(credit, "_sod", lambda: True)
    cara = _credit_holder(live)
    principal = people_store.get_person(live.principal)
    erp.replies.append(_answer(doctype="Customer", action="raise_credit", amount=None, code="credit_role",
                               reason="holds Credit Manager, the role that may raise credit limits here"))
    assert _approver(principal, principal).id == cara.id


def test_someone_erpnexts_check_refuses_is_skipped_never_shown_the_tappers_read(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ERPNEXT_DRAFTS_TEAMMATES", "true")
    monkeypatch.setattr(credit, "_sod", lambda: True)
    cara = _credit_holder(live)
    principal = people_store.get_person(live.principal)
    yes = _answer(doctype="Customer", action="raise_credit", amount=None, code="credit_role",
                  reason="holds Credit Manager, the role that may raise credit limits here")
    dan_id = people_store.upsert_person(full_name="Dan Credit", email="dan.credit@co.example")
    people_store.set_authority_scope(dan_id, [AuthorityScope.CUSTOMER_CREDIT])
    # The principal taps; Cara can't see the customer in ERPNext: Dan gets it.
    erp.replies.extend([yes, yes])
    assert _approver(principal, principal, refuse=frozenset({cara.id})).id == dan_id


def test_the_approver_check_row_is_the_principals_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """How a colleague's check of a raise went isn't the tapper's to read:
    the row is private to the principal in any scope (``principal_only_always``),
    even a turn that read the tapper's own mail, as a routed draft's check is."""
    rows: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr("openexecutive.audit.log_event", lambda kind, _s, **k: rows.append((kind, k)))
    credit._check_row("Checked a raise as the approver chosen for it: refused", {"person_id": 1, "accepted": False})
    assert [(kind, k["private"], k["principal_only_always"]) for kind, k in rows] == [
        ("erpnext_credit_approver_checked", True, True),
    ]
    from pathlib import Path

    source = Path(credit.__file__).read_text(encoding="utf-8")
    # The only writer of that row.
    assert source.count('"erpnext_credit_approver_checked"') == 1
