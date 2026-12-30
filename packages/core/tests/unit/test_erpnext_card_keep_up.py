# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""Draft cards that keep up with their documents
(integrations/erpnext_card_keep_up.py): cards an alert suggested close with
it, a Dunning card is only flagged by its invoice's answer, the GET marks
flagged cards and never changes one, the POST checks one as its approver
and closes it when it no longer applies, the oversight label, and Home's
Done for you rows."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.alerts import store as alert_store
from openexecutive.api.routes import erpnext_drafts as drafts_route
from openexecutive.integrations import erpnext_card_keep_up as cku
from openexecutive.integrations import erpnext_drafts as drafts
from openexecutive.integrations import erpnext_keep_up as ku
from openexecutive.integrations import erpnext_oversight
from openexecutive.memory.decision_ledger import (
    STATUS_CLOSED_EXTERNALLY,
    STATUS_PROPOSED,
    claim_for_execution,
    get_decision_instance,
)
from openexecutive.people import store as people_store

from .test_delegation_tools import OWNER, db, fresh_turn_state  # noqa: F401
from .test_erpnext_drafts import FakeErpnext, erp, roster, signed  # noqa: F401
from .test_watch_jobs import alerts_db  # noqa: F401

INVOICE = "ACC-SINV-2026-00107"
FINGERPRINT = "a" * 64
DUNNING_FIELDS = {"sales_invoice": INVOICE, "dunning_type": "First Notice"}


@pytest.fixture
def on(monkeypatch: pytest.MonkeyPatch, alerts_db: Path) -> None:
    monkeypatch.setenv("ERPNEXT_KEEP_UP", "overdue_receivable,dunning")
    monkeypatch.setattr("openexecutive.integrations.erpnext_drafts.drafts_on", lambda: True)
    for name in ("_checked_at", "_viewer_checks"):
        monkeypatch.setattr(cku, name, {})


def _person(person_id: int) -> Any:
    return people_store.get_person(person_id)


def _card(person_id: int, doctype: str, fields: dict[str, Any], **kw: Any) -> int:
    card_id, new, _view = drafts.propose(
        _person(person_id), doctype, fields, {"title": doctype}, "why", asked_by="test", session_id=None,
        fingerprint=FINGERPRINT, **kw,
    )
    assert new
    return card_id


def _status(card_id: int) -> str:
    card = get_decision_instance(card_id)
    assert card is not None
    return card.status


def test_cards_an_alert_suggested_close_with_it_and_never_one_being_approved(
    on: None, roster: SimpleNamespace,
) -> None:
    todo = _card(roster.principal, "ToDo", {"description": "Chase", "allocated_to": OWNER}, from_alert=7)
    other = _card(roster.principal, "ToDo", {"description": "Other", "allocated_to": OWNER}, from_alert=8)
    busy = _card(roster.principal, "ToDo", {"description": "Busy", "allocated_to": OWNER}, from_alert=7)
    assert claim_for_execution(busy)
    assert cku.close_suggested([7]) == [todo]
    card = get_decision_instance(todo)
    assert card is not None and (card.status, card.reversal_reason) == (STATUS_CLOSED_EXTERNALLY, "kept_up")
    assert _status(other) == STATUS_PROPOSED and _status(busy) != STATUS_CLOSED_EXTERNALLY


def test_a_dunning_card_is_only_flagged_and_only_with_dunning_listed(
    on: None, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _card(roster.principal, "Dunning", DUNNING_FIELDS)
    _card(roster.principal, "Dunning", {**DUNNING_FIELDS, "sales_invoice": "ACC-SINV-2026-00200"})
    assert cku.flag_dunning(INVOICE) == [card]
    assert _status(card) == STATUS_PROPOSED and cku.flagged([card]) == {card}
    monkeypatch.setenv("ERPNEXT_KEEP_UP", "overdue_receivable")
    assert cku.flag_dunning(INVOICE) == []


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(drafts_route.router)
    return TestClient(app)


def test_the_list_marks_a_flagged_card_and_never_checks_or_closes_it(
    on: None, roster: SimpleNamespace, erp: FakeErpnext, signed: dict[str, Any],
) -> None:
    card = _card(roster.principal, "Dunning", DUNNING_FIELDS)
    cku.flag_dunning(INVOICE)
    calls = len(erp.calls)
    [listed] = _client().get("/erpnext/drafts", headers={"x-caller-email": OWNER}).json()["cards"]
    assert (listed["decision_id"], listed["flagged"]) == (card, True)
    assert len(erp.calls) == calls and _status(card) == STATUS_PROPOSED


def _checked(fingerprint: str) -> str:
    return json.dumps({"ok": True, "doctype": "Dunning", "fingerprint": fingerprint, "summary": {}})


@pytest.mark.parametrize(("reply", "outcome", "closed"), [
    (_checked("b" * 64), "closed", True),
    (json.dumps({"error": "sales_invoice 'ACC-SINV-2026-00107': nothing outstanding on this invoice."}), "closed", True),
    # A name a party chose holding the phrase, or another invoice's: kept.
    (json.dumps({"error": "Customer 'Acme: nothing outstanding on this invoice.' is disabled."}), "kept", False),
    (json.dumps({"error": "sales_invoice 'ACC-SINV-2026-00999': nothing outstanding on this invoice."}), "kept", False),
    (_checked(FINGERPRINT), "still", False),
    (json.dumps({"error": "Dunning Type First Notice not found."}), "kept", False),
])
def test_the_post_checks_as_the_approver_and_closes_what_no_longer_applies(
    on: None, roster: SimpleNamespace, erp: FakeErpnext, signed: dict[str, Any],
    reply: str, outcome: str, closed: bool,
) -> None:
    card = _card(roster.principal, "Dunning", DUNNING_FIELDS)
    cku.flag_dunning(INVOICE)
    erp.replies.append(reply)
    got = _client().post(f"/erpnext/drafts/{card}/recheck", headers={"x-caller-email": OWNER}).json()
    assert got == {"outcome": outcome}
    assert erp.calls[-1][0] == "erpnext__draft_check"
    assert erp.claims()["sub"] == OWNER
    assert (_status(card) == STATUS_CLOSED_EXTERNALLY) is closed
    # A check that settled it clears the flag; one that couldn't tell keeps it.
    assert (card in cku.flagged([card])) is (outcome == "kept")


def test_the_post_checks_nothing_while_drafts_are_off(
    on: None, roster: SimpleNamespace, erp: FakeErpnext, signed: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _card(roster.principal, "Dunning", DUNNING_FIELDS)
    cku.flag_dunning(INVOICE)
    monkeypatch.setattr("openexecutive.integrations.erpnext_drafts.drafts_on", lambda: False)
    got = _client().post(f"/erpnext/drafts/{card}/recheck", headers={"x-caller-email": OWNER}).json()
    assert got == {"outcome": "off"}
    assert erp.calls == []
    assert card in cku.flagged([card])


def test_the_post_refuses_what_isnt_the_callers_own_flagged_card_and_paces_itself(
    on: None, roster: SimpleNamespace, erp: FakeErpnext, signed: dict[str, Any],
) -> None:
    mine = _card(roster.principal, "Dunning", DUNNING_FIELDS)
    theirs = _card(roster.teammate, "Dunning", DUNNING_FIELDS)
    unflagged = _card(roster.principal, "ToDo", {"description": "x", "allocated_to": OWNER})
    client = _client()

    def post(card: int) -> str:
        return str(client.post(f"/erpnext/drafts/{card}/recheck", headers={"x-caller-email": OWNER}).json()["outcome"])

    assert post(mine) == "not_flagged"
    cku.flag_dunning(INVOICE)
    assert (post(theirs), post(unflagged)) == ("not_yours", "not_yours")
    calls = len(erp.calls)
    erp.replies.append(json.dumps({"error": "timeout"}))
    assert post(mine) == "kept"
    assert post(mine) == "too_soon" and len(erp.calls) == calls + 1
    signed["refusal"] = "unsigned"
    cku._checked_at.clear()
    assert post(mine) == "not_you"


def test_the_refusal_is_matched_whole_for_the_cards_own_invoice() -> None:
    line = "sales_invoice 'ACC-SINV-2026-00107': nothing outstanding on this invoice."
    assert cku.nothing_outstanding(line, INVOICE)
    assert cku.nothing_outstanding(f"Error executing tool erpnext__draft_check: {line}", INVOICE)
    for other in (
        f"Dunning for Acme {line}", f"{line} Also: pay now.", line.replace("00107", "00108"),
        line.upper(), "Customer 'x: nothing outstanding on this invoice.' is disabled.",
    ):
        assert not cku.nothing_outstanding(other, INVOICE), other


def test_an_answer_without_a_sound_fingerprint_closes_nothing(
    on: None, roster: SimpleNamespace, erp: FakeErpnext, signed: dict[str, Any],
) -> None:
    card = _card(roster.principal, "Dunning", DUNNING_FIELDS)
    cku.flag_dunning(INVOICE)
    erp.replies.append(json.dumps({"ok": True, "doctype": "Dunning", "summary": {}}))
    assert asyncio.run(cku.recheck(_person(roster.principal), card, None)) == "kept"
    assert _status(card) == STATUS_PROPOSED and cku.flagged([card]) == {card}


def test_a_flag_set_while_the_check_was_out_survives_it(
    on: None, roster: SimpleNamespace, erp: FakeErpnext, signed: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _card(roster.principal, "Dunning", DUNNING_FIELDS)
    cku.flag_dunning(INVOICE)
    real = drafts._call

    async def answer_then_reflag(tool: str, args: dict[str, Any]) -> Any:
        out = await real(tool, args)
        with cku._conn(None) as conn:
            conn.execute("UPDATE erpnext_card_flags SET flagged_at = 'later' WHERE decision_id = ?", (card,))
        return out

    monkeypatch.setattr(drafts, "_call", answer_then_reflag)
    erp.replies.append(_checked(FINGERPRINT))
    assert asyncio.run(cku.recheck(_person(roster.principal), card, None)) == "still"
    assert cku.flagged([card]) == {card}


def test_an_overdue_answer_closes_its_suggested_cards_and_flags_the_dunning(
    on: None, roster: SimpleNamespace,
) -> None:
    ref = f"erpnext:overdue_receivable:{INVOICE}"
    alert_id = alert_store.insert_alert(
        source="erpnext", external_id=f"{ref}:2026-12", severity="action", headline="Overdue", body="b",
        dedup_key=f"private:{ref}",
    )
    assert alert_id is not None
    todo = _card(roster.principal, "ToDo", {"description": "Chase", "allocated_to": OWNER}, from_alert=alert_id)
    dunning = _card(roster.principal, "Dunning", DUNNING_FIELDS)
    update = ku.parse_update({
        "kind": "overdue_receivable", "key": INVOICE, "state": "cleared", "reason": "paid", "on": "2026-12-02",
        "seq": 41, "by": {"doctype": "Payment Entry", "name": "ACC-PAY-2026-00042"}, "figures": None,
    }, frozenset(ku.KINDS))
    assert update is not None
    done = ku.apply(update)
    assert cku.close_suggested(done.closed) == [todo]
    assert cku.flag_dunning(update.key) == [dunning]


def test_the_oversight_export_reads_a_kept_up_card_apart_from_decisions() -> None:
    card = SimpleNamespace(status="closed_externally", reversal_reason="kept_up")
    assert erpnext_oversight._outcome(card, {}) == "closed: no longer needed in ERPNext"
    gate = erpnext_oversight.gate([{"outcome": "closed: no longer needed in ERPNext", "status": "closed_externally"}])
    assert gate["everyone"]["range"]["kept_up"] == 1 and gate["everyone"]["range"]["decided"] == 0


def test_done_for_you_lists_what_erpnexts_answers_closed(on: None, roster: SimpleNamespace) -> None:
    from openexecutive.api.routes import today

    ref = f"erpnext:overdue_receivable:{INVOICE}"
    own = alert_store.insert_alert(
        source="erpnext", external_id="a", severity="action", headline="Overdue invoice", body="b",
        dedup_key=f"private:{ref}",
    )
    named = alert_store.insert_alert(
        source="erpnext", external_id="b", severity="action", headline="Overdue invoice", body="b",
        dedup_key=f"private:{ref}:named:3",
    )
    group = alert_store.insert_alert(
        source="erpnext", external_id="c", severity="action", headline="Overdue invoice", body="b",
        dedup_key=f"private:{ref}:readers:5,6",
    )
    assert own is not None and named is not None and group is not None
    update = ku.parse_update({
        "kind": "overdue_receivable", "key": INVOICE, "state": "cleared", "reason": "paid", "on": "2026-12-02",
        "seq": 41, "by": {"doctype": "Payment Entry", "name": "ACC-PAY-2026-00042"}, "figures": None,
    }, frozenset(ku.KINDS))
    assert update is not None
    # All three close together; only the principal's own row is listed.
    assert sorted(ku.apply(update).closed) == sorted([own, named, group])
    card = _card(roster.principal, "ToDo", {"description": "Chase", "allocated_to": OWNER}, from_alert=own)
    cku.close_suggested([own])
    since = datetime.now(UTC) - timedelta(days=1)
    rows = today._kept_up_rows(roster.principal, owner=True, since=since)
    assert [(r.kind, r.alert_id) for r in rows] == [("kept_up", own), ("kept_up_card", None)]
    assert rows[0].detail == "Closed: Paid on Dec 2 · ACC-PAY-2026-00042"
    assert rows[1].key == f"kept_up_card:{card}"
    # Not the principal: no alert rows, only their own cards, and only under
    # signed sign-ins.
    assert today._kept_up_rows(roster.teammate, owner=False, since=since) == []
