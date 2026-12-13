# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""Separation of duties ``all`` (integrations/erpnext_sod_all.py): a person's
own draft card routed to someone else ERPNext's rules let decide it, checked
as them, the asker told only whom it waits for, approval never the asker's,
and no card with nobody or the rules unread."""
from __future__ import annotations

import asyncio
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
    assert got["waits_for"] == "Ben Teammate" and "Ben" not in got["note"] and "card" not in got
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

    def refusal(person: Any) -> str | None:
        return asyncio.run(sod.approval_refusal(instance, payload, person))

    # Approval reads ERPNext's rules again (cached from the routing here).
    assert refusal(ben) is None
    assert "someone else" in str(refusal(olivia))
    # The rules no longer let Ben decide it.
    authority._cache.clear()
    erp.replies.extend([_answer(decides="no", code="no_submit", reason="may not submit Purchase Orders in ERPNext",
                                doctype="Purchase Order", company="Acme", amount=320.0, currency="EUR")] * 2)
    assert "no longer" in str(refusal(ben))
    update_person(all_on.principal, email="olivia.new@co.example")
    assert "changed" in str(refusal(ben))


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
    assert got["waits_for"] == "Nina Petrov"
    assert len(drafts.open_cards(all_on.nina)) == 1


def test_failed_routes_are_capped_a_turn_and_routed_cards_per_approver(
    erp: FakeErpnext, all_on: SimpleNamespace, signed: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sod, "_failed_turns", {})
    session = _owner_turn(all_on)
    off = json.dumps({"error": "Reading who decides is off on this site."})
    for _ in range(sod.FAILED_PER_TURN):
        erp.replies.extend([ORDER_CHECK, off])
        authority._cache.clear()
        assert sod.RULES_UNREAD in _propose(session, ASK)["error"]
    erp.replies.append(ORDER_CHECK)
    assert sod.NO_MORE_TRIES in _propose(session, ASK)["error"]
    # Routed cards waiting for one approver are capped apart.
    monkeypatch.setattr(sod, "waiting_routed", lambda **k: sod.PER_APPROVER_MAX if "approver_id" in k else 0)
    monkeypatch.setattr(sod, "_failed_turns", {})
    erp.replies.extend([ORDER_CHECK, _yes(), _yes()])
    assert "error" in _propose(_owner_turn(all_on), ASK)


def test_a_job_reviewers_room_never_counts_routed_cards(
    erp: FakeErpnext, all_on: SimpleNamespace, signed: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    cards = [SimpleNamespace(proposed_payload_json=json.dumps({"routed": True}))] * drafts.OPEN_CARDS_MAX
    monkeypatch.setattr(drafts, "open_cards", lambda _pid: cards)
    monkeypatch.setattr(drafts, "job_cards", lambda _job: [])
    assert drafts.job_room("late-deliveries", all_on.teammate) is None


def test_a_card_not_routed_is_never_approved_under_all(
    erp: FakeErpnext, all_on: SimpleNamespace, signed: dict[str, Any],
) -> None:
    from openexecutive.people.store import get_person

    from .test_erpnext_drafts import _approve

    # A card left before the switch (or by any other path), the asker's own.
    card_id, _new, _view = drafts.propose(
        get_person(all_on.principal), "Purchase Order", ORDER_FROM_REQUEST, {"fields": [], "lines": [], "notes": []}, "why", asked_by=OWNER,
        session_id=None, fingerprint="a" * 64,
    )
    with pytest.raises(drafts.ApproveRefused) as refused:
        _approve(get_decision_instance(card_id))
    assert refused.value.code == "not_routed"
    assert erp.calls == []


def test_the_same_draft_waits_once_whoever_approves_it(
    erp: FakeErpnext, all_on: SimpleNamespace, signed: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sod, "_failed_turns", {})
    erp.replies.extend([ORDER_CHECK, _yes(), ORDER_CHECK])
    _propose(_owner_turn(all_on), ASK)
    erp.replies.append(ORDER_CHECK)
    assert sod.ALREADY in _propose(_owner_turn(all_on), ASK)["error"]


@pytest.mark.parametrize(("ask", "said"), [
    ({"why": "Chase", "doctype": "ToDo", "fields": {"description": "Chase Globex", "allocated_to": OWNER}},
     sod.OWN_TODO),
    ({"why": "As they asked", "doctype": "Purchase Invoice", "operation": "update", "name": "ACC-PINV-2026-00031",
      "fields": {"set": {"bill_no": "INV-778"}}}, sod.OWN_CHANGE),
    ({"why": "As they asked", "doctype": "Purchase Invoice", "operation": "comment", "name": "ACC-PINV-2026-00031",
      "fields": {"text": "Supplier's reference 778."}}, sod.OWN_COMMENT),
])
def test_a_card_only_its_asker_could_approve_is_never_left(
    erp: FakeErpnext, all_on: SimpleNamespace, signed: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    ask: dict[str, Any], said: str,
) -> None:
    # The ERP refuses its asker's approval of any of these under `all`, and
    # none is routed: no card, no check, in plain words.
    monkeypatch.setenv("ERPNEXT_DRAFT_UPDATE_DOCTYPES", "Purchase Invoice")
    monkeypatch.setenv("ERPNEXT_DRAFT_COMMENT_DOCTYPES", "Purchase Invoice")
    got = _propose(_owner_turn(all_on), ask)
    assert got["error"] == said
    assert "ERPNext" not in said and "principal" not in said
    assert erp.calls == [] and drafts.open_cards(all_on.principal) == []


def test_own_card_refusal_only_under_all_and_never_for_a_routed_create(
    all_on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert sod.own_card_refusal("Purchase Order", "create") is None
    assert sod.own_card_refusal("Material Request", "create") is None
    assert sod.own_card_refusal("ToDo", "create") == sod.OWN_TODO
    assert sod.own_card_refusal("Purchase Order", "update") == sod.OWN_CHANGE
    assert sod.own_card_refusal("Purchase Order", "comment") == sod.OWN_COMMENT
    for mode in ("agent", "off"):
        monkeypatch.setenv("ERPNEXT_DRAFT_SOD", mode)
        assert all(sod.own_card_refusal(d, o) is None for d, o in (
            ("ToDo", "create"), ("Purchase Order", "update"), ("Purchase Order", "comment")))


def test_a_create_card_still_goes_to_someone_else(
    erp: FakeErpnext, all_on: SimpleNamespace, signed: dict[str, Any],
) -> None:
    erp.replies.extend([ORDER_CHECK, _yes(), ORDER_CHECK])
    assert _propose(_owner_turn(all_on), ASK)["status"] == "waiting_for_someone"


def _teammate_turn(all_on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Any:
    from openexecutive.orchestrator.session import Session

    from .test_erpnext_drafts import pin_turn_delegation

    # Signed in to the web chat, with signed sign-ins on, as the drafts tests' teammate.
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    session = Session(from_web_chat=True, caller_person_id=all_on.nina, web_caller_signed_in=True)
    pin_turn_delegation(session, "order 40 more ITEM-1 for Stores")
    return session


def test_a_teammate_on_leave_is_passed_over_when_someone_else_asks(
    erp: FakeErpnext, all_on: SimpleNamespace, signed: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date, timedelta

    from openexecutive.people.store import get_person, update_person

    audited: list[dict[str, Any]] = []
    monkeypatch.setattr(sod, "_audit", lambda event, summary, details: audited.append(details))
    update_person(all_on.teammate, on_leave_until=date.today() + timedelta(days=1))
    assert sod.on_leave_today(get_person(all_on.teammate))
    # Nina asks; Ben is on leave, so the principal, the next who may, gets it.
    erp.replies.extend([ORDER_CHECK, _yes(), _yes(), ORDER_CHECK])
    got = _propose(_teammate_turn(all_on, monkeypatch), ASK)
    assert got.get("waits_for") == "Olivia Owner", got
    assert [a.get("reason") for a in audited][:1] == ["away"]
    assert all("until" not in str(a) and str(date.today().year) not in str(a) for a in audited)


def test_the_principal_asking_never_passes_over_leave(
    erp: FakeErpnext, all_on: SimpleNamespace, signed: dict[str, Any],
) -> None:
    from datetime import date, timedelta

    from openexecutive.people.store import update_person

    # The principal sets leave, so their own ask doesn't skip on it.
    update_person(all_on.teammate, on_leave_until=date.today() + timedelta(days=1))
    erp.replies.extend([ORDER_CHECK, _yes(), ORDER_CHECK])
    got = _propose(_owner_turn(all_on), ASK)
    assert got["waits_for"] == "Ben Teammate"


def test_only_a_dated_leave_counts_and_unknown_is_there(all_on: SimpleNamespace) -> None:
    from openexecutive.people.store import get_person

    ben = get_person(all_on.teammate)
    assert not sod.on_leave_today(ben)
    assert not sod.on_leave_today(SimpleNamespace())
    # Availability windows alone never count as leave.
    assert not sod.on_leave_today(SimpleNamespace(on_leave_until=None, availability=[object()]))


def test_routing_rows_stay_the_principals_in_a_turn_that_read_the_askers_mail(
    all_on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.audit import logger as audit_logger
    from openexecutive.audit.context import rows_for_person

    # The real log_event, not the fixture's no-op, into the test's audit DB.
    monkeypatch.setattr("openexecutive.audit.log_event", audit_logger.log_event)
    # A turn that read the asker's own mail, and a scope opened for their
    # mailbox: where a plain principal_only row would become theirs.
    monkeypatch.setattr("openexecutive.delegation.settings.turn_touched_delegate_mail", lambda *_a: True)
    with rows_for_person(all_on.nina):
        sod._audit("erpnext_draft_routed_check", "Checked person's draft as the approver chosen for it",
                   {"asker_id": all_on.nina, "approver_person_id": all_on.teammate, "accepted": False})
    import sqlite3

    with sqlite3.connect(str(audit_logger.get_audit_logger()._db_path)) as conn:
        rows = conn.execute(
            "SELECT private_to_principal, private_to_person FROM audit_log WHERE event_type = ?",
            ("erpnext_draft_routed_check",),
        ).fetchall()
    [(to_principal, to_person)] = rows
    # Private, and nobody's own row: the principal's alone, not Nina's.
    assert to_principal == 1 and to_person is None
