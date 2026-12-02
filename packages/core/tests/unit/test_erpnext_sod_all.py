# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""Separation of duties ``all`` (integrations/erpnext_sod_all.py): a person's
own draft card routed to someone else ERPNext's rules let decide it, checked
as them, the asker told only whom it waits for, approval never the asker's,
and no card with nobody or the rules unread."""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.integrations import erpnext_authority as authority
from openexecutive.integrations import erpnext_drafts as drafts
from openexecutive.integrations import erpnext_sod_all as sod
from openexecutive.memory.decision_ledger import get_decision_instance

from .test_delegation_tools import OWNER, TEAM, db, fresh_turn_state  # noqa: F401
from .test_erpnext_authority import _answer
from .test_erpnext_drafts import (  # noqa: F401
    CHECKED_ORDER,
    ORDER_FROM_REQUEST,
    FakeErpnext,
    _owner_turn,
    _propose,
    erp,
    roster,
    signed,
)
from .test_erpnext_who_decides import live  # noqa: F401
from .test_watch_jobs import alerts_db  # noqa: F401

ASK = {"why": "Order for the line", "doctype": "Purchase Order", "fields": ORDER_FROM_REQUEST}
ORDER_CHECK = json.dumps({**CHECKED_ORDER, "fingerprint": "a" * 64})


def _yes() -> str:
    return _answer(doctype="Purchase Order", company="Acme", amount=320.0, currency="EUR")


@pytest.fixture
def all_on(live: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, alerts_db: Any) -> SimpleNamespace:
    monkeypatch.setenv("ERPNEXT_DRAFT_SOD", "all")
    monkeypatch.setenv("ERPNEXT_DRAFTS_TEAMMATES", "true")
    monkeypatch.setenv("ERPNEXT_DRAFT_DOCTYPES", "ToDo, Material Request, Purchase Order")
    return live


def test_all_needs_role_reads_and_leaves_todo_out(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.config import get_settings

    monkeypatch.setenv("ERPNEXT_DRAFT_SOD", "all")
    monkeypatch.delenv("ERPNEXT_ROLE_READS", raising=False)
    with pytest.raises(ValueError, match="ERPNEXT_ROLE_READS"):
        get_settings()
    monkeypatch.setenv("ERPNEXT_ROLE_READS", "true")
    assert sod.routes("Purchase Order", "create")
    assert not sod.routes("ToDo", "create") and not sod.routes("Purchase Order", "update")


def test_the_card_goes_to_someone_else_checked_as_them(
    erp: FakeErpnext, all_on: SimpleNamespace, signed: dict[str, Any],
) -> None:
    # The principal asks; the team in order: Ben may (own), and ERPNext
    # checks the draft as Ben.
    erp.replies.extend([ORDER_CHECK, _yes(), ORDER_CHECK])
    got = _propose(_owner_turn(all_on), ASK)
    assert got["status"] == "waiting_for_someone"
    assert "Ben Teammate" in got["note"] and "card" not in got
    tools = [name for name, _sent in erp.calls]
    assert tools == ["erpnext__draft_check", "erpnext__may_decide", "erpnext__draft_check"]
    assert erp.claims(0)["sub"] == OWNER and erp.claims(2)["sub"] == TEAM
    [card] = [c for c in drafts.open_cards(all_on.teammate)]
    payload = drafts._payload(card)
    assert payload["routed"] is True and payload["asked_by"] == OWNER
    assert (payload["asked_by_person_id"], payload["approver_person_id"]) == (all_on.principal, all_on.teammate)
    assert payload["why"].startswith("Purchase Order for Initech, 320.00 EUR, asked for by Olivia Owner")
    assert drafts.open_cards(all_on.principal) == []


def test_approval_is_never_the_askers_and_only_while_both_are_the_same(
    erp: FakeErpnext, all_on: SimpleNamespace, signed: dict[str, Any],
) -> None:
    from openexecutive.people.store import get_person, update_person

    erp.replies.extend([ORDER_CHECK, _yes(), ORDER_CHECK])
    _propose(_owner_turn(all_on), ASK)
    [card] = drafts.open_cards(all_on.teammate)
    instance = get_decision_instance(card.id)
    payload = drafts._payload(card)
    ben, olivia = get_person(all_on.teammate), get_person(all_on.principal)
    assert sod.approval_refusal(instance, payload, ben) is None
    assert "someone else" in str(sod.approval_refusal(instance, payload, olivia))
    update_person(all_on.principal, email="olivia.new@co.example")
    assert "changed" in str(sod.approval_refusal(instance, payload, ben))


@pytest.mark.parametrize(("replies", "words"), [
    ([_answer(decides="no", code="no_submit", reason="may not submit Purchase Orders in ERPNext",
              doctype="Purchase Order", company="Acme", amount=320.0, currency="EUR")] * 6, sod.NOBODY),
    ([json.dumps({"error": "Reading who decides is off on this site."})], sod.RULES_UNREAD),
])
def test_nobody_or_the_rules_unread_leaves_no_card(
    erp: FakeErpnext, all_on: SimpleNamespace, signed: dict[str, Any], replies: list[str], words: str,
) -> None:
    authority._cache.clear()
    erp.replies.extend([ORDER_CHECK, *replies])
    got = _propose(_owner_turn(all_on), ASK)
    assert words in got["error"]
    assert drafts.open_cards(all_on.teammate) == [] and drafts.open_cards(all_on.principal) == []


def test_one_erpnext_refuses_as_approver_is_skipped(
    erp: FakeErpnext, all_on: SimpleNamespace, signed: dict[str, Any],
) -> None:
    # Ben may by the rules but ERPNext's check as Ben refuses; Nina may and passes.
    erp.replies.extend([ORDER_CHECK, _yes(), json.dumps({"error": "Not permitted"}), _yes(), ORDER_CHECK])
    got = _propose(_owner_turn(all_on), ASK)
    assert "Nina Petrov" in got["note"]
    assert len(drafts.open_cards(all_on.nina)) == 1


def test_a_todo_stays_the_askers(erp: FakeErpnext, all_on: SimpleNamespace, signed: dict[str, Any]) -> None:
    todo = {"description": "Chase Globex", "allocated_to": OWNER}
    erp.replies.append(json.dumps({"ok": True, "doctype": "ToDo", "summary": todo}))
    got = _propose(_owner_turn(all_on), {"why": "Chase", "doctype": "ToDo", "fields": todo})
    assert got["status"] == "waiting_for_approval"
    assert [name for name, _s in erp.calls] == ["erpnext__draft_check"]
