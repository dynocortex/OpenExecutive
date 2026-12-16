# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""Promises from customers and suppliers (integrations/erpnext_promises.py):
the record and its checks against ERPNext as the owner, the code marker
that lets those reads through (erpnext_caller.promise_check_as and the
gateway's check), the rules, the order of checks, the owner's own close,
expiry, retention, forget, archive, the wipe lists, the demo reset, the
routes and the audit."""
from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.api.caller import HOST_SURFACE, Caller
from openexecutive.integrations import erpnext_promises as ep
from openexecutive.orchestrator import erpnext_caller, mcp_gateway
from openexecutive.orchestrator.erpnext_caller import ASSERTION_ARG, PromiseReadRefused
from openexecutive.orchestrator.schedule_tools import set_session
from openexecutive.orchestrator.session import Session
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store

from .test_delegation_tools import OWNER, TEAM, db, fresh_turn_state  # noqa: F401
from .test_erpnext_drafts import FakeErpnext, erp, extension, roster  # noqa: F401
from .test_watch_collections import signing  # noqa: F401

TODAY = date(2026, 12, 2)  # a Wednesday
INV = "ACC-SINV-2026-00107"
PO = "PUR-ORD-2026-00031"
CUSTOMER = "Metro Transit Works"
SUPPLIER = "Bolt Supply Co"
COMPANY = "Aurora Components (Demo)"


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.t += timedelta(milliseconds=1)
        return self.t


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(ep, "_utcnow", c)
    monkeypatch.setattr(ep, "_today", lambda: TODAY)
    return c


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, Any]]]:
    rows: list[tuple[str, str, dict[str, Any]]] = []

    def log(event: str, summary: str, **kw: Any) -> None:
        rows.append((event, summary, kw))

    monkeypatch.setattr("openexecutive.audit.log_event", log)
    return rows


@pytest.fixture
def on(erp: FakeErpnext, roster: SimpleNamespace, clock: Clock, audited: list[Any],
       monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Promises on for the principal, ERPNext connected with per-person access,
    on local login (the principal's requests verified as theirs)."""
    monkeypatch.setenv("ERPNEXT_PROMISES", "principal")
    monkeypatch.setenv("OE_LOCAL_LOGIN", "1")
    monkeypatch.delenv("ERPNEXT_PROMISE_GRACE_DAYS", raising=False)
    roster.erp, roster.clock, roster.audited = erp, clock, audited
    roster.owner = people_store.get_person(roster.principal)
    roster.mate = people_store.get_person(roster.teammate)
    roster.caller = Caller("open", OWNER)
    roster.mate_caller = Caller("user", TEAM)
    return roster


def _invoice(name: str = INV, *, customer: str = CUSTOMER, company: str = COMPANY, outstanding: float = 8320.0,
             status: str = "Submitted", payments: list[dict[str, Any]] | None = None, currency: str = "USD",
             company_currency: str = "USD", is_return: int = 0) -> str:
    return json.dumps({
        "doctype": "Sales Invoice", "name": name, "status": status, "company": company,
        "company_currency": company_currency, "document_currency": currency,
        "record": {
            "customer": customer, "company": company, "outstanding_amount": outstanding, "is_return": is_return,
            "status": "Overdue", "contact_person": "Jane Doe-Metro", "contact_email": "jane@metro.example",
            "modified": "2026-12-03 10:00:00",
        },
        "history": {"payments": payments if payments is not None else [], "notes": ["company currency"]},
    })


def _pay(day: str, amount: float, voucher: str = "ACC-PAY-2026-00042", kind: str = "Payment Entry") -> dict[str, Any]:
    return {"posting_date": day, "voucher_type": kind, "voucher_no": voucher, "amount": amount}


def _order(name: str = PO, *, supplier: str = SUPPLIER, company: str = COMPANY, status: str = "To Receive and Bill",
           docstatus: str = "Submitted", items: list[tuple[str, float, float]] | None = None,
           per_received: float = 0.0) -> str:
    rows = items if items is not None else [("BOLT-M8", 100, 0), ("NUT-M8", 50, 0)]
    return json.dumps({
        "doctype": "Purchase Order", "name": name, "status": docstatus, "company": company,
        "document_currency": "USD",
        "record": {"supplier": supplier, "company": company, "status": status, "per_received": per_received,
                   "contact_person": "Sam Seller",
                   "items": [{"item_code": i, "qty": q, "received_qty": r} for i, q, r in rows]},
    })


def _receipts(*rows: tuple[str, str, str], order: str = PO) -> str:
    return json.dumps({"doctype": "Purchase Receipt", "rows": [
        {"name": n, "posting_date": d, "purchase_order": order, "item_code": i} for n, d, i in rows
    ]})


def _error(text: str) -> str:
    return json.dumps({"error": text})


def _terms(**kw: Any) -> ep.Terms:
    base: dict[str, Any] = {"doctype": "Sales Invoice", "name": INV, "maker": "customer", "by": "2026-12-05",
                            "source": "speaker", "amount": 8320.0}
    base.update(kw)
    return ep.Terms(**base)


def _po_terms(**kw: Any) -> ep.Terms:
    base: dict[str, Any] = {"doctype": "Purchase Order", "name": PO, "maker": "supplier", "by": "2026-12-05",
                            "source": "card", "items": ("BOLT-M8",)}
    base.update(kw)
    return ep.Terms(**base)


def _record(on: SimpleNamespace, reply: str, terms: ep.Terms | None = None, person: Any = None,
            caller: Any = None) -> ep.Promise:
    on.erp.replies.append(reply)
    return asyncio.run(ep.record(person or on.owner, caller or on.caller, terms or _terms()))


def _check(on: SimpleNamespace, *replies: str, promise_id: int | None = None, person: Any = None,
           caller: Any = None) -> ep.CheckResult:
    on.erp.replies.extend(replies)
    return asyncio.run(ep.check(person or on.owner, caller or on.caller, promise_id=promise_id))


def _plain(sent: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in sent.items() if k != ASSERTION_ARG}


def _seed(owner: int, name: str, *, by: str = "2026-12-05", made_on: str = "2026-11-20", flag_seq: int = 0,
          checked_at: str | None = None, closed_at: str | None = None, state: str = "open", quote: str | None = None,
          doctype: str = "Sales Invoice") -> int:
    person = people_store.get_person(owner)
    email = ep.email_of(person)
    with ep._conn(immediate=True) as conn:
        cursor = conn.execute(
            f"INSERT INTO {ep.PROMISES_TABLE} (owner, owner_email, maker, party, doctype, name, company, currency,"
            " amount, outstanding_when_made, by_day, made_on, source, state, flag_seq, checked_at, closed_at, quote,"
            " created_at) VALUES (?, ?, 'customer', ?, ?, ?, ?, 'USD', 100, 100, ?, ?, 'speaker', ?, ?, ?, ?, ?, ?)",
            (owner, email, CUSTOMER, doctype, name, COMPANY, by, made_on, state, flag_seq, checked_at, closed_at,
             quote, "2026-11-20T09:00:00.000000+00:00"),
        )
        return int(cursor.lastrowid or 0)


def _rows() -> list[dict[str, Any]]:
    with ep._conn() as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {ep.PROMISES_TABLE} ORDER BY id")]


# --------------------------------------------------------------------------- #
# Recording
# --------------------------------------------------------------------------- #


def test_a_promise_to_pay_is_read_as_its_owner_and_keeps_only_its_terms(on: SimpleNamespace) -> None:
    promise = _record(on, _invoice(), _terms(quote="We'll pay 107 by Friday"))
    [(tool, sent)] = on.erp.calls
    assert tool == "erpnext__get_record" and _plain(sent) == {"doctype": "Sales Invoice", "name": INV,
                                                               "child_rows": False}
    claims = on.erp.claims(0)
    assert (claims["kind"], claims["sub"], claims["tool"]) == ("user", OWNER, "get_record")
    assert "purpose" not in claims
    assert (promise.party, promise.company, promise.currency, promise.amount, promise.outstanding_when_made) == (
        CUSTOMER, COMPANY, "USD", 8320.0, 8320.0)
    assert (promise.state, promise.by, promise.made_on, promise.source, promise.held) == (
        "open", "2026-12-05", "2026-12-02", "speaker", False)
    # The rest of ERPNext's answer (its contact person) is never kept.
    stored = json.dumps(_rows())
    assert "Jane" not in stored and "jane@" not in stored and "Overdue" not in stored
    [(event, _summary, kw)] = [a for a in on.audited if a[0].startswith("promise_")]
    assert event == "promise_recorded" and kw["private_to_person"] == on.principal and kw["private"] is True
    assert kw["details"] == {"promise": promise.id, "maker": "customer", "doctype": "Sales Invoice",
                             "source": "speaker"}


@pytest.mark.parametrize(("reply", "code"), [
    (_error("Sales Invoice 'ACC-SINV-2026-00107' was not found"), "not_found"),
    (_error(f"Permission denied: the asker's own access doesn't include Sales Invoice '{INV}'"), "not_found"),
    (_invoice(status="Draft"), "not_submitted"),
    (_invoice(status="Cancelled"), "not_submitted"),
    (_invoice(is_return=1), "return"),
    (_invoice(outstanding=0), "nothing_outstanding"),
    (_invoice(outstanding=100), "more_than_outstanding"),
    ('{"ok": true}', "check_failed"),
])
def test_recording_refuses_what_the_invoice_doesnt_support(on: SimpleNamespace, reply: str, code: str) -> None:
    with pytest.raises(ep.PromiseRefused) as refused:
        _record(on, reply)
    assert refused.value.code == code and refused.value.message.endswith(".")
    assert _rows() == []


def test_the_party_named_must_be_the_documents_by_its_erpnext_name(on: SimpleNamespace) -> None:
    with pytest.raises(ep.PromiseRefused, match="isn't Metro Transit's") as refused:
        _record(on, _invoice(), _terms(party="Metro Transit"))
    assert refused.value.code == "party"
    assert _record(on, _invoice(), _terms(party=CUSTOMER)).party == CUSTOMER


@pytest.mark.parametrize("by", ["2026-11-01", "2027-02-01", "soon"])
def test_a_date_outside_the_window_is_refused_before_any_read(on: SimpleNamespace, by: str) -> None:
    with pytest.raises(ep.PromiseRefused):
        asyncio.run(ep.record(on.owner, on.caller, _terms(by=by)))
    assert on.erp.calls == []


@pytest.mark.parametrize("terms", [
    _terms(maker="supplier"), _terms(doctype="Purchase Order"), _terms(amount=0), _terms(amount=-1.0),
    _terms(items=("X",)), _po_terms(items=("A", "A")), _po_terms(amount=5.0),
    _terms(source="phone"), _terms(quote="x" * 401),
])
def test_terms_that_dont_fit_are_refused_before_any_read(on: SimpleNamespace, terms: ep.Terms) -> None:
    with pytest.raises(ep.PromiseRefused):
        asyncio.run(ep.record(on.owner, on.caller, terms))
    assert on.erp.calls == []


@pytest.mark.parametrize(("reply", "code"), [
    (_order(status="Completed", per_received=100), "received"),
    (_order(status="To Bill"), "received"),
    (_order(status="Closed"), "closed"),
    (_order(status="On Hold"), "on_hold"),
    (_order(items=[("NUT-M8", 5, 0)]), "item"),
    (_order(items=[("BOLT-M8", 5, 5)]), "item_received"),
    (_order(supplier="Other Co"), None),
])
def test_recording_refuses_what_the_order_doesnt_support(on: SimpleNamespace, reply: str, code: str | None) -> None:
    terms = _po_terms(party=SUPPLIER) if code is None else _po_terms()
    with pytest.raises(ep.PromiseRefused) as refused:
        _record(on, reply, terms)
    assert refused.value.code == (code or "party")


def test_a_promise_to_deliver_keeps_what_was_still_to_receive_of_each_line(on: SimpleNamespace) -> None:
    promise = _record(on, _order(items=[("BOLT-M8", 100, 40), ("NUT-M8", 50, 0)]),
                      _po_terms(items=("BOLT-M8", "NUT-M8")))
    assert [(line.item, line.qty) for line in promise.lines] == [("BOLT-M8", 60.0), ("NUT-M8", 50.0)]
    assert (promise.amount, promise.party, promise.maker) == (None, SUPPLIER, "supplier")
    assert _plain(on.erp.calls[0][1]) == {"doctype": "Purchase Order", "name": PO, "child_rows": 200}
    assert "Sam Seller" not in json.dumps(_rows())


def test_one_open_promise_per_owner_per_document(on: SimpleNamespace) -> None:
    _record(on, _invoice())
    with pytest.raises(ep.PromiseRefused) as refused:
        asyncio.run(ep.record(on.owner, on.caller, _terms(amount=10.0)))
    assert refused.value.code == "already_open"
    with pytest.raises(sqlite3.IntegrityError):
        _seed(on.principal, INV)


def test_ten_a_day_and_twenty_five_open_per_owner(on: SimpleNamespace) -> None:
    for i in range(ep.DAY_CAP):
        _record(on, _invoice(f"SINV-{i}"), _terms(name=f"SINV-{i}"))
    with pytest.raises(ep.PromiseRefused) as refused:
        asyncio.run(ep.record(on.owner, on.caller, _terms(name="SINV-X")))
    assert refused.value.code == "day_cap"
    with ep._conn(immediate=True) as conn:
        conn.execute(f"UPDATE {ep.PROMISES_TABLE} SET made_on = '2026-11-30'")
    for i in range(ep.OPEN_CAP - ep.DAY_CAP):
        _seed(on.principal, f"OLD-{i}")
    with pytest.raises(ep.PromiseRefused) as refused:
        asyncio.run(ep.record(on.owner, on.caller, _terms(name="SINV-Y")))
    assert refused.value.code == "open_cap"


def test_a_past_date_is_checked_at_once_from_the_same_read(on: SimpleNamespace) -> None:
    promise = _record(on, _invoice(), _terms(by="2026-11-27"))
    assert len(on.erp.calls) == 1
    assert (promise.state, promise.reason, promise.checked_at is not None) == ("missed", "missed", True)


def test_a_demo_person_or_someone_off_the_switch_never_records(on: SimpleNamespace,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ep.PromiseRefused, match="aren't turned on"):
        asyncio.run(ep.record(on.mate, on.mate_caller, _terms()))
    with people_store._get_conn() as conn:
        conn.execute("UPDATE people SET directory_demo = 1 WHERE id = ?", (on.principal,))
    with pytest.raises(ep.PromiseRefused, match="demo"):
        asyncio.run(ep.record(people_store.get_person(on.principal), on.caller, _terms()))
    monkeypatch.setenv("ERPNEXT_PROMISES", "off")
    with pytest.raises(ep.PromiseRefused):
        asyncio.run(ep.record(on.owner, on.caller, _terms()))
    assert on.erp.calls == []


# --------------------------------------------------------------------------- #
# The marker and the gateway
# --------------------------------------------------------------------------- #

ARGS = {"doctype": "Sales Invoice", "name": INV, "child_rows": False}


PRINCIPAL_CALLER = Caller("open", OWNER)


def _marked(person: Any, caller: Any = PRINCIPAL_CALLER, *, tool: str = "erpnext__get_record",
            args: dict[str, Any] | None = None) -> Any:
    return erpnext_caller.promise_check_as(args or ARGS, person, tool=tool, caller=caller)


def test_the_marker_refuses_a_turn_another_marker_and_another_tool(on: SimpleNamespace) -> None:
    with set_session(Session(from_web_chat=True, caller_person_id=on.principal)),             pytest.raises(PromiseReadRefused, match="promise-read-in-turn"), _marked(on.owner):
        pass
    with erpnext_caller.draft_check_as({}, OWNER),             pytest.raises(PromiseReadRefused, match="promise-read-with-other-marker"), _marked(on.owner):
        pass
    with _marked(on.owner),             pytest.raises(PromiseReadRefused, match="promise-read-with-other-marker"), _marked(on.owner):
        pass
    with pytest.raises(PromiseReadRefused, match="promise-read-tool"), _marked(on.owner, tool="erpnext__run_report"):
        pass


def test_the_marker_refuses_whoever_isnt_an_active_team_member_with_an_email(
    on: SimpleNamespace, signing: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ERPNEXT_PROMISES", "all")
    contact = people_store.upsert_person(full_name="Cleo Contact", email="cleo@other.example", kind="contact")
    no_email = people_store.upsert_person(full_name="Nia NoEmail")
    people_registry.invalidate()
    for pid, code in ((contact, "promise-read-person"), (no_email, "promise-read-no-email")):
        with pytest.raises(PromiseReadRefused, match=code), _marked(people_store.get_person(pid)):
            pass
    people_store.suspend_person(on.teammate, by="principal")
    with pytest.raises(PromiseReadRefused, match="promise-read-person"), \
            _marked(people_store.get_person(on.teammate), on.mate_caller):
        pass
    with people_store._get_conn() as conn:
        conn.execute("UPDATE people SET directory_demo = 1 WHERE id = ?", (on.principal,))
    with pytest.raises(PromiseReadRefused, match="promise-read-demo"), _marked(people_store.get_person(on.principal)):
        pass


def test_the_marker_needs_the_key_and_the_switch(on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERPNEXT_CALLER_PRIVATE_KEY", "")
    with pytest.raises(PromiseReadRefused, match="promise-read-needs-keys"), _marked(on.owner):
        pass
    monkeypatch.setenv("ERPNEXT_PROMISES", "off")
    with pytest.raises(PromiseReadRefused, match="promise-read-off"), _marked(on.owner):
        pass


def test_a_teammate_only_under_all_signed_and_as_their_own_user(
    on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(PromiseReadRefused, match="promise-read-off"), _marked(on.mate, on.mate_caller):
        pass
    monkeypatch.setenv("ERPNEXT_PROMISES", "all")
    # Signed sign-ins off: local login's open mode passes any email.
    with pytest.raises(PromiseReadRefused, match="promise-read-unsigned"), _marked(on.mate, on.mate_caller):
        pass
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    for wrong in (SimpleNamespace(kind="operator", email=""), SimpleNamespace(kind="user", email=OWNER),
                  SimpleNamespace(kind="open", email=TEAM), None):
        with pytest.raises(PromiseReadRefused, match="promise-read-unsigned"), _marked(on.mate, wrong):
            pass
    on.erp.replies.append(_invoice())
    promise = asyncio.run(ep.record(on.mate, on.mate_caller, _terms()))
    assert promise.owner == on.teammate
    claims = on.erp.claims(0)
    assert (claims["kind"], claims["sub"]) == ("user", TEAM)


def test_under_the_marker_only_its_one_read_goes_through_once(on: SimpleNamespace) -> None:
    gateway = mcp_gateway.get_active_gateway()
    assert gateway is not None

    async def go(*calls: tuple[str, dict[str, Any]]) -> list[str]:
        out = []
        with _marked(on.owner):
            for tool, args in calls:
                out.append(await gateway.call_tool({"name": tool, "arguments": args}))
        return out

    refused = asyncio.run(go(
        ("erpnext__get_record", {**ARGS, "child_rows": 5}),
        ("erpnext__list_records", ARGS),
        ("erpnext__run_report", {"report_name": "x"}),
        ("erpnext__draft_check", {"doctype": "ToDo", "fields": {}}),
    ))
    assert all("error" in json.loads(r) for r in refused) and on.erp.calls == []
    on.erp.replies.extend([_invoice(), _invoice()])
    first, second = asyncio.run(go(("erpnext__get_record", ARGS), ("erpnext__get_record", ARGS)))
    assert "record" in json.loads(first) and "error" in json.loads(second)
    assert len(on.erp.calls) == 1


def test_outside_the_marker_a_code_read_is_refused_and_a_change_since_is_seen(
    on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = mcp_gateway.get_active_gateway()
    assert gateway is not None
    # No turn and no marker: nobody to ask as.
    alone = asyncio.run(gateway.call_tool({"name": "erpnext__get_record", "arguments": ARGS}))
    assert "error" in json.loads(alone)

    async def go() -> str:
        with _marked(on.owner):
            # The switch goes off after the marker was set: the gateway checks again.
            monkeypatch.setenv("ERPNEXT_PROMISES", "off")
            return await gateway.call_tool({"name": "erpnext__get_record", "arguments": ARGS})

    assert "error" in json.loads(asyncio.run(go()))
    assert on.erp.calls == []


def test_other_markers_refuse_to_nest_inside_a_promise_read(on: SimpleNamespace) -> None:
    with _marked(on.owner):
        assert erpnext_caller.other_marker_bound()
        assert not erpnext_caller.bound_besides_promise_read()
        with pytest.raises(erpnext_caller.WatchRefused, match="home-read-with-other-marker"), \
                erpnext_caller.proposed_rules_as({}, on.owner):
            pass
    assert erpnext_caller.promise_read() is None


# --------------------------------------------------------------------------- #
# The rules
# --------------------------------------------------------------------------- #


def _promise(**kw: Any) -> ep.Promise:
    base: dict[str, Any] = dict(
        id=1, owner=1, owner_email=OWNER, maker="customer", party=CUSTOMER, doctype="Sales Invoice", name=INV, company=COMPANY,
        currency="USD", amount=8320.0, outstanding_when_made=8320.0, lines=(), by="2026-12-05",
        made_on="2026-12-01", source="speaker", quote=None, message_id=None, state="open", reason="",
        outcome_day=None, outcome_doc=None, outcome_doc_type=None, note="", closed_by=None, replaced_by=None, flag_seq=0,
        checked_seq=0, checked_at=None, read_at=None, held=False, created_at="", closed_at=None,
    )
    base.update(kw)
    return ep.Promise(**base)


def _ok(text: str, doctype: str = "Sales Invoice", name: str = INV) -> ep.Read:
    return ep._classify(text, doctype, name)


def _pay_rule(reply: str, today: date = TODAY, grace: int = 1, **kw: Any) -> ep.Outcome | None:
    return ep.outcome_to_pay(_promise(**kw), _ok(reply), today, grace)


def test_kept_on_time_and_kept_late_by_posting_date() -> None:
    kept = _pay_rule(_invoice(outstanding=0, payments=[_pay("2026-12-04", 8320.0)]))
    assert kept is not None and (kept.state, kept.day, kept.doc) == ("kept", "2026-12-04", "ACC-PAY-2026-00042")
    assert kept.note == "Kept: paid 2026-12-04 (ACC-PAY-2026-00042)."
    late = _pay_rule(_invoice(outstanding=0, payments=[_pay("2026-12-08", 8320.0)]), date(2026, 12, 9))
    assert late is not None and (late.state, late.day) == ("kept_late", "2026-12-08")
    assert late.note == "Kept late: paid 2026-12-08 (ACC-PAY-2026-00042), 3 days after 2026-12-05."


def test_kept_when_the_amount_came_in_even_with_more_still_owed() -> None:
    kept = _pay_rule(_invoice(outstanding=5000.0, payments=[_pay("2026-12-01", 1000.0, "P1"),
                                                             _pay("2026-12-03", 3000.0, "P2")]),
                     amount=3000.0, outstanding_when_made=8000.0)
    assert kept is not None and (kept.state, kept.doc) == ("kept", "P2")


def test_part_paid_is_a_note_and_stays_open() -> None:
    part = _pay_rule(_invoice(outstanding=5120.0, payments=[_pay("2026-12-04", 3200.0)]))
    assert part is not None and (part.state, part.reason) == ("open", "not_yet")
    assert part.note == "Part paid: 3,200.00 USD of 8,320.00 USD (2026-12-04)."


def test_credited_canceled_and_gone() -> None:
    credit = _pay_rule(_invoice(outstanding=0, payments=[_pay("2026-12-03", 8320.0, "ACC-SINV-2026-00131",
                                                               "Sales Invoice")]))
    assert credit is not None and (credit.state, credit.doc) == ("credited", "ACC-SINV-2026-00131")
    canceled = _pay_rule(_invoice(status="Cancelled"))
    assert canceled is not None and (canceled.state, canceled.day) == ("canceled", "2026-12-03")
    for reply, reason in (
        (_error(f"Sales Invoice '{INV}' was not found"), "not_found"),
        (_error(f"Permission denied: the asker's own access doesn't include Sales Invoice '{INV}'"), "no_access"),
        (_invoice(customer="Metro Transit Works Ltd"), "changed"),
        (_invoice(company="Other Co"), "changed"),
    ):
        gone = _pay_rule(reply)
        assert gone is not None and (gone.state, gone.reason) == ("gone", reason)
    # A read that failed tells nothing.
    assert _pay_rule('{"ok": true}') is None
    assert _pay_rule("Error: timed out") is None


def test_missed_only_a_working_day_after_its_date(monkeypatch: pytest.MonkeyPatch) -> None:
    unpaid = _invoice()
    by_friday = {"by": "2026-12-04"}
    for today, state in ((date(2026, 12, 4), "open"), (date(2026, 12, 5), "open"), (date(2026, 12, 6), "open"),
                         (date(2026, 12, 7), "missed")):
        found = _pay_rule(unpaid, today, **by_friday)
        assert found is not None and found.state == state, today
    two_days = _pay_rule(unpaid, date(2026, 12, 7), 2, **by_friday)
    assert two_days is not None and two_days.state == "open"
    none = _pay_rule(unpaid, date(2026, 12, 5), 0, **by_friday)
    assert none is not None and none.state == "missed"
    assert ep.add_working_days(date(2026, 12, 4), 1) == date(2026, 12, 7)


def test_a_journal_entry_counts_as_a_payment_and_another_currency_takes_the_latest_entry() -> None:
    journal = _pay_rule(_invoice(outstanding=0, payments=[_pay("2026-12-02", 8320.0, "ACC-JV-2026-00007",
                                                                "Journal Entry")]))
    assert journal is not None and (journal.state, journal.doc) == ("kept", "ACC-JV-2026-00007")
    # In EUR on a USD company: the ledger's amounts are in USD, so the day is the latest entry's.
    euro = _pay_rule(_invoice(outstanding=0, currency="EUR", payments=[
        _pay("2026-12-01", 9000.0, "P1"), _pay("2026-12-06", 50.0, "P2")]), date(2026, 12, 7), currency="EUR")
    assert euro is not None and (euro.state, euro.day, euro.doc) == ("kept_late", "2026-12-06", "P2")


def _deliver_rule(order: str, receipts: str | None = None, today: date = TODAY, **kw: Any) -> ep.Outcome | None:
    promise = _promise(maker="supplier", party=SUPPLIER, doctype="Purchase Order", name=PO, amount=None,
                       outstanding_when_made=None, lines=(ep.Line("BOLT-M8", 100.0), ep.Line("NUT-M8", 50.0)), **kw)
    return ep.outcome_to_deliver(promise, _ok(order, "Purchase Order", PO), today, 1,
                                 ep._classify(receipts) if receipts else None)


def test_deliveries_by_line() -> None:
    full = _order(items=[("BOLT-M8", 100, 100), ("NUT-M8", 50, 50), ("WASHER", 10, 0)])
    needs = _deliver_rule(full)
    assert needs is not None and needs.needs_receipts
    kept = _deliver_rule(full, _receipts(("MAT-PRE-1", "2026-12-03", "BOLT-M8"), ("MAT-PRE-2", "2026-12-04", "NUT-M8"),
                                         ("MAT-PRE-3", "2026-12-09", "WASHER")))
    assert kept is not None and (kept.state, kept.day, kept.doc) == ("kept", "2026-12-04", "MAT-PRE-2")
    late = _deliver_rule(full, _receipts(("MAT-PRE-2", "2026-12-08", "NUT-M8")), date(2026, 12, 9))
    assert late is not None and (late.state, late.day) == ("kept_late", "2026-12-08")
    part = _deliver_rule(_order(items=[("BOLT-M8", 100, 100), ("NUT-M8", 50, 10)]))
    assert part is not None and part.state == "open" and part.note.startswith("Part received: 1 of 2 lines")
    closed = _deliver_rule(_order(status="Closed"))
    assert closed is not None and (closed.state, closed.reason) == ("canceled", "order_closed")
    canceled = _deliver_rule(_order(docstatus="Cancelled"))
    assert canceled is not None and canceled.state == "canceled"
    gone = _deliver_rule(_order(items=[("BOLT-M8", 100, 0)]))
    assert gone is not None and (gone.state, gone.reason) == ("gone", "changed")
    missed = _deliver_rule(_order(), today=date(2026, 12, 7), by="2026-12-04")
    assert missed is not None and missed.state == "missed"
    # Completed by status counts as received, with the receipts' day.
    billed = _deliver_rule(_order(status="To Bill", items=[("BOLT-M8", 100, 90), ("NUT-M8", 50, 50)]),
                           _receipts(("MAT-PRE-9", "2026-12-02", "BOLT-M8")))
    assert billed is not None and billed.state == "kept"


def test_a_delivery_check_reads_the_order_then_its_receipts_as_the_owner(on: SimpleNamespace) -> None:
    promise = _record(on, _order(), _po_terms(items=("BOLT-M8",)))
    on.clock.t += timedelta(minutes=2)
    ep.flag(10, doctype="Purchase Order", name=PO)
    result = _check(on, _order(items=[("BOLT-M8", 100, 100), ("NUT-M8", 50, 0)]),
                    _receipts(("MAT-PRE-7", "2026-12-03", "BOLT-M8")))
    assert result.reads == 2 and result.applied == {promise.id: "closed"}
    tool, sent = on.erp.calls[-1]
    assert tool == "erpnext__list_records" and _plain(sent) == ep._receipts_args(PO)
    assert on.erp.claims(-1)["sub"] == OWNER
    kept = ep.get(promise.id, on.principal, OWNER)
    assert kept is not None and (kept.state, kept.outcome_doc, kept.closed_by) == ("kept", "MAT-PRE-7", "code")


# --------------------------------------------------------------------------- #
# Checks: order, budget, held, reopen
# --------------------------------------------------------------------------- #


def test_a_check_closes_a_flagged_promise_once_paid(on: SimpleNamespace) -> None:
    promise = _record(on, _invoice())
    on.clock.t += timedelta(minutes=2)
    # Not flagged, not past its date: nothing to read.
    assert _check(on).reads == 0
    assert ep.flag(18342, doctype="Sales Invoice", company=COMPANY) == 1
    result = _check(on, _invoice(outstanding=0, payments=[_pay("2026-12-02", 8320.0)]))
    assert result.applied == {promise.id: "closed"}
    closed = ep.get(promise.id, on.principal, OWNER)
    assert closed is not None and (closed.state, closed.checked_seq, closed.outcome_day) == (
        "kept", 18342, "2026-12-02")
    [event] = [a for a in on.audited if a[0] == "promise_closed"]
    assert event[2]["details"] == {"promise": promise.id, "state": "kept", "reason": "paid", "day": "2026-12-02",
                                   "doc_type": "Payment Entry", "by": "check"}


def test_an_older_or_replayed_flag_changes_nothing(on: SimpleNamespace) -> None:
    pid = _seed(on.principal, INV, flag_seq=50)
    assert ep.flag(50, doctype="Sales Invoice", name=INV) == 0
    assert ep.flag(49, doctype="Sales Invoice", name=INV) == 0
    assert ep.flag(51, doctype="Sales Invoice", name=INV) == 1
    assert ep.flag(52, doctype="Purchase Order", name=INV) == 0
    found = ep.get(pid, on.principal, OWNER)
    assert found is not None and found.flag_seq == 51


def test_a_check_that_read_earlier_never_overwrites_one_that_read_later(on: SimpleNamespace) -> None:
    pid = _seed(on.principal, INV)
    later = ep.Outcome("open", "not_yet", note="Part paid")
    earlier = ep.Outcome("kept", "paid", day="2026-12-01", doc="P0")
    assert ep._apply(pid, later, "2026-12-02T10:00:00.000002+00:00", 0) == "unchanged"
    assert ep._apply(pid, earlier, "2026-12-02T10:00:00.000001+00:00", 0) == "stale"
    found = ep.get(pid, on.principal, OWNER)
    assert found is not None and found.state == "open" and found.note == "Part paid"


def test_a_flag_raised_during_a_check_keeps_the_promise_flagged(on: SimpleNamespace) -> None:
    pid = _seed(on.principal, INV, flag_seq=5)

    real = ep._read

    async def read_then_flag(*args: Any, **kw: Any) -> ep.Read:
        ep.flag(6, doctype="Sales Invoice", company=COMPANY)
        return await real(*args, **kw)

    on.erp.replies.append(_invoice())
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ep, "_read", read_then_flag)
        asyncio.run(ep.check(on.owner, on.caller))
    found = ep.get(pid, on.principal, OWNER)
    assert found is not None and (found.flag_seq, found.checked_seq) == (6, 5)


def test_three_reads_a_request_flagged_first_and_each_once_a_minute(on: SimpleNamespace) -> None:
    due = [_seed(on.principal, f"DUE-{i}", by="2026-11-30") for i in range(2)]
    flagged = [_seed(on.principal, f"FLAG-{i}", by="2026-12-20", flag_seq=3) for i in range(2)]
    first = _check(on, *(_invoice(n) for n in ("FLAG-0", "FLAG-1", "DUE-0")))
    assert first.reads == 3
    assert [_plain(s)["name"] for _t, s in on.erp.calls] == ["FLAG-0", "FLAG-1", "DUE-0"]
    assert set(first.applied) == {*flagged, due[0]}
    # Right after: only the one not read yet; the others wait a minute.
    second = _check(on, _invoice("DUE-1"))
    assert second.reads == 1 and set(second.applied) == {due[1]}
    on.clock.t += timedelta(minutes=2)
    # Checked within six hours and not flagged: nothing to read.
    assert _check(on).reads == 0


def test_a_hand_close_holds_against_a_later_flag_and_check(on: SimpleNamespace) -> None:
    promise = _record(on, _invoice())
    closed = ep.close(on.owner, promise.id, "not_needed")
    assert (closed.state, closed.reason, closed.held, closed.closed_by) == (
        "closed_by_owner", "not_needed", True, "owner")
    assert ep.flag(99, doctype="Sales Invoice", name=INV) == 0
    on.clock.t += timedelta(minutes=2)
    assert _check(on).reads == 0
    assert _check(on, promise_id=promise.id).reads == 0
    found = ep.get(promise.id, on.principal, OWNER)
    assert found is not None and (found.state, found.held) == ("closed_by_owner", True)


def test_a_hand_reopen_is_open_and_held_and_a_check_only_notes(on: SimpleNamespace) -> None:
    promise = _record(on, _invoice())
    ep.close(on.owner, promise.id, "error")
    reopened = ep.reopen(on.owner, promise.id)
    assert (reopened.state, reopened.held, reopened.closed_at) == ("open", True, None)
    on.clock.t += timedelta(minutes=2)
    ep.flag(7, doctype="Sales Invoice", name=INV)
    result = _check(on, _invoice(outstanding=0, payments=[_pay("2026-12-02", 8320.0)]))
    assert result.applied == {promise.id: "noted"}
    noted = ep.get(promise.id, on.principal, OWNER)
    assert noted is not None and noted.state == "open" and noted.note.startswith("ERP: Kept: paid 2026-12-02")


def test_this_code_reopens_its_own_kept_close_when_the_payment_goes(on: SimpleNamespace) -> None:
    promise = _record(on, _invoice())
    on.clock.t += timedelta(minutes=2)
    ep.flag(1, doctype="Sales Invoice", name=INV)
    _check(on, _invoice(outstanding=0, payments=[_pay("2026-12-02", 8320.0)]))
    # The payment is canceled: its notice flags the kept promise.
    on.clock.t += timedelta(minutes=2)
    assert ep.flag(2, doctype="Payment Entry", company=COMPANY) == 0
    assert ep.flag(2, doctype="Sales Invoice", company=COMPANY) == 1
    result = _check(on, _invoice(outstanding=8320.0, payments=[]))
    assert result.applied == {promise.id: "reopened"}
    again = ep.get(promise.id, on.principal, OWNER)
    assert again is not None and (again.state, again.closed_at, again.held) == ("open", None, False)
    assert again.note == "ACC-PAY-2026-00042 was canceled, so the promise is open again."
    assert [a[0] for a in on.audited if a[0] == "promise_reopened"] == ["promise_reopened"]


def test_never_a_close_its_owner_made(on: SimpleNamespace) -> None:
    promise = _record(on, _invoice())
    ep.close(on.owner, promise.id, "kept")
    on.clock.t += timedelta(minutes=2)
    assert ep.flag(3, doctype="Sales Invoice", name=INV) == 0
    assert _check(on).reads == 0
    found = ep.get(promise.id, on.principal, OWNER)
    assert found is not None and found.state == "closed_by_owner"


def test_a_missed_promise_paid_later_closes_as_kept_late(on: SimpleNamespace) -> None:
    promise = _record(on, _invoice(), _terms(by="2026-11-27"))
    assert promise.state == "missed"
    on.clock.t += timedelta(minutes=2)
    ep.flag(4, doctype="Sales Invoice", name=INV)
    _check(on, _invoice(outstanding=0, payments=[_pay("2026-12-02", 8320.0)]))
    found = ep.get(promise.id, on.principal, OWNER)
    assert found is not None and (found.state, found.outcome_day) == ("kept_late", "2026-12-02")


def test_new_date_records_a_replacement_and_closes_this_one(on: SimpleNamespace) -> None:
    promise = _record(on, _invoice())
    old = ep.close(on.owner, promise.id, "new_date", new_by="2026-12-12")
    assert (old.state, old.held) == ("replaced", True) and old.replaced_by is not None
    new = ep.get(old.replaced_by, on.principal, OWNER)
    assert new is not None and (new.state, new.by, new.amount, new.name) == ("open", "2026-12-12", 8320.0, INV)
    with pytest.raises(ep.PromiseRefused):
        ep.reopen(on.owner, promise.id)
    with pytest.raises(ep.PromiseRefused):
        ep.close(on.owner, new.id, "new_date", new_by="2027-06-01")
    assert len(on.erp.calls) == 1


# --------------------------------------------------------------------------- #
# Expiry, retention, forget, archive, wipe lists, the demo reset
# --------------------------------------------------------------------------- #


def test_expiry_and_retention(on: SimpleNamespace) -> None:
    never = _seed(on.principal, "A", by="2026-10-20")
    unkept = _seed(on.principal, "B", by="2026-10-20", checked_at="2026-10-25T09:00:00.000000+00:00")
    young = _seed(on.principal, "C", by="2026-11-20")
    quoted = _seed(on.principal, "D", state="kept", closed_at="2026-10-01T00:00:00.000000+00:00", quote="We'll pay")
    old = _seed(on.principal, "E", state="kept", closed_at="2025-11-01T00:00:00.000000+00:00")
    with ep._conn(immediate=True) as conn:
        conn.execute(f"INSERT INTO {ep.PROPOSALS_TABLE} (owner, payload, state, created_at, closed_at)"
                     " VALUES (?, '{}', 'closed', 'x', '2026-10-01T00:00:00+00:00')", (on.principal,))
        conn.execute(f"INSERT INTO {ep.PROPOSALS_TABLE} (owner, payload, state, created_at)"
                     " VALUES (?, '{}', 'waiting', 'x')", (on.principal,))
    counts = ep.sweep(datetime(2026, 12, 2, tzinfo=UTC), today=TODAY)
    assert counts == {"missed": 1, "expired": 1, "quotes": 1, "promises": 1, "proposals": 1, "archived": 0, "cards": 0}
    states = {r["id"]: (r["state"], r["reason"], r["closed_at"] is not None) for r in _rows()}
    assert states[never] == ("expired", "never_checked", True)
    assert states[unkept] == ("missed", "expired_unkept", True)
    assert states[young] == ("open", "", False)
    assert old not in states
    assert next(r for r in _rows() if r["id"] == quoted)["quote"] is None
    assert not any(a[2]["details"].get("party") for a in on.audited)


def test_forget_deletes_the_owners_own_and_counts(on: SimpleNamespace) -> None:
    _seed(on.principal, "A")
    _seed(on.teammate, "B")
    with ep._conn(immediate=True) as conn:
        conn.execute(f"INSERT INTO {ep.PROPOSALS_TABLE} (owner, payload, created_at) VALUES (?, '{{}}', 'x')",
                     (on.principal,))
    assert ep.forget(on.principal) == {"promises": 1, "proposals": 1}
    assert [r["owner"] for r in _rows()] == [on.teammate]
    [event] = [a for a in on.audited if a[0] == "promise_forgotten"]
    assert event[2]["details"] == {"promises": 1, "proposals": 1}


def test_archiving_a_person_deletes_their_promises(on: SimpleNamespace) -> None:
    _seed(on.teammate, "A")
    _seed(on.principal, "B")
    assert people_store.archive_person(on.teammate)
    assert [r["owner"] for r in _rows()] == [on.principal]


def test_both_tables_are_on_every_wipe_list() -> None:
    import inspect

    from openexecutive.cli.fixture_loader import reset_all_state
    from openexecutive.clients.slots import _BLANK_WIPE_TABLES

    assert set(ep.TABLES) <= set(_BLANK_WIPE_TABLES)
    assert _BLANK_WIPE_TABLES.index(ep.PROMISES_TABLE) < _BLANK_WIPE_TABLES.index("people")
    assert "*PROMISE_TABLES" in inspect.getsource(reset_all_state)


def test_the_demo_reset_closes_the_demo_companys_open_promises(on: SimpleNamespace, db: Path) -> None:
    from openexecutive.cli import demo_reset

    mine = _seed(on.principal, "A")
    kept = _seed(on.principal, "B", state="kept", closed_at="2026-12-01T00:00:00+00:00")
    with ep._conn(immediate=True) as conn:
        conn.execute(f"UPDATE {ep.PROMISES_TABLE} SET company = 'Real Co' WHERE id = ?", (kept,))
    other = _seed(on.principal, "C")
    with ep._conn(immediate=True) as conn:
        conn.execute(f"UPDATE {ep.PROMISES_TABLE} SET company = 'Real Co' WHERE id = ?", (other,))
    assert ep.close_for_company(COMPANY, db) == 1
    assert ep.close_for_company("", db) == 0
    states = {r["id"]: (r["state"], r["reason"]) for r in _rows()}
    assert states == {mine: ("gone", "demo_reset"), kept: ("kept", ""), other: ("open", "")}
    assert "close_for_company" in Path(demo_reset.__file__).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #


@pytest.fixture
def client(on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from openexecutive.api.routes import promises as route

    # The real check (delegation.verified.caller_refusal), on local login:
    # the API answers this computer only, and a request naming no one is the
    # principal. A test caller header stands in for a signed one.
    monkeypatch.delenv("OE_PUBLIC_DEPLOYMENT", raising=False)
    app = FastAPI()

    @app.middleware("http")
    async def signed(request: Any, call_next: Any) -> Any:
        raw = request.headers.get("x-test-caller")
        if raw:
            kind, email, surface = (raw.split("|") + ["", ""])[:3]
            request.state.caller = Caller(kind, email, surface)  # type: ignore[arg-type]
        return await call_next(request)

    app.include_router(route.router)
    return TestClient(app)


ME = {"x-caller-email": OWNER}
MATE = {"x-caller-email": TEAM}
BODY = {"doctype": "Sales Invoice", "name": INV, "maker": "customer", "by": "2026-12-05", "source": "speaker",
        "amount": 8320.0}


def _db_dump(path: Path) -> list[Any]:
    conn = sqlite3.connect(str(path))
    try:
        return [tuple(r) for r in conn.execute(f"SELECT * FROM {ep.PROMISES_TABLE} ORDER BY id")]
    finally:
        conn.close()


def test_the_routes_record_list_check_close_reopen_and_forget(on: SimpleNamespace, client: TestClient,
                                                             db: Path) -> None:
    on.erp.replies.append(_invoice())
    made = client.post("/promises/record", json=BODY, headers=ME)
    assert made.status_code == 200, made.text
    pid = made.json()["id"]
    before = _db_dump(db)
    listed = client.get("/promises", headers=ME).json()
    assert listed["enabled"] is True and [p["id"] for p in listed["promises"]] == [pid]
    # No GET writes, and no GET reads ERPNext.
    assert _db_dump(db) == before and len(on.erp.calls) == 1
    on.clock.t += timedelta(minutes=2)
    on.erp.replies.append(_invoice(outstanding=4000.0, payments=[_pay("2026-12-02", 4320.0)]))
    checked = client.post("/promises/check", json={"id": pid}, headers=ME).json()
    assert checked["reads"] == 1 and checked["promises"][0]["note"].startswith("Part paid")
    closed = client.post(f"/promises/{pid}/close", json={"outcome": "kept"}, headers=ME).json()
    assert (closed["state"], closed["held"], closed["open"]) == ("closed_by_owner", True, False)
    assert client.post(f"/promises/{pid}/reopen", headers=ME).json()["state"] == "open"
    assert client.post("/promises/forget", headers=ME).json() == {"promises": 1, "proposals": 0}
    assert client.get("/promises", headers=ME).json()["promises"] == []


def test_anyone_but_the_owner_gets_404(on: SimpleNamespace, client: TestClient,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERPNEXT_PROMISES", "all")
    mates = _seed(on.teammate, "THEIRS")
    # The principal, on a teammate's promise.
    for path in (f"/promises/{mates}/close", f"/promises/{mates}/reopen"):
        assert client.post(path, json={"outcome": "kept"}, headers=ME).status_code == 404
    assert client.post("/promises/check", json={"id": mates}, headers=ME).status_code == 404
    assert client.get("/promises", headers=ME).json()["promises"] == []
    # A caller the API can't prove is the person, and someone not on the roster.
    # A teammate under local login's open mode: their email is the request's word only.
    assert client.get("/promises", headers=MATE).status_code == 404
    assert client.get("/promises", headers={"x-caller-email": "stranger@else.example"}).status_code == 404
    found = ep.get(mates, on.teammate, TEAM)
    assert found is not None and found.state == "open"


def test_with_the_switch_off_only_list_and_forget_answer(on: SimpleNamespace, client: TestClient,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    pid = _seed(on.principal, INV)
    monkeypatch.setenv("ERPNEXT_PROMISES", "off")
    assert client.post("/promises/record", json=BODY, headers=ME).status_code == 404
    assert client.post("/promises/check", headers=ME).status_code == 404
    assert client.post(f"/promises/{pid}/close", json={"outcome": "kept"}, headers=ME).status_code == 404
    assert client.post(f"/promises/{pid}/reopen", headers=ME).status_code == 404
    listed = client.get("/promises", headers=ME).json()
    assert listed["enabled"] is False and [p["id"] for p in listed["promises"]] == [pid]
    assert client.post("/promises/forget", headers=ME).json()["promises"] == 1
    assert on.erp.calls == []


def test_a_refusal_is_a_plain_sentence(on: SimpleNamespace, client: TestClient) -> None:
    on.erp.replies.append(_invoice(outstanding=0))
    refused = client.post("/promises/record", json=BODY, headers=ME)
    assert refused.status_code == 409
    assert refused.json()["detail"] == {"code": "nothing_outstanding",
                                        "message": f"Nothing is outstanding on {INV}."}
    # Mail isn't a source a route takes yet.
    assert client.post("/promises/record", json={**BODY, "source": "mail"}, headers=ME).status_code == 422


def test_no_promise_route_is_on_the_host_list() -> None:
    host_list = Path(__file__).resolve().parents[4] / "packages" / "ui" / "src" / "lib" / "host-list.json"
    assert "promises" not in host_list.read_text(encoding="utf-8")


def test_the_app_mounts_the_routes() -> None:
    from openexecutive.api import main

    paths = {getattr(r, "path", "") for r in main.app.routes}
    assert {"/promises", "/promises/record", "/promises/check", "/promises/forget",
            "/promises/{promise_id}/close", "/promises/{promise_id}/reopen"} <= paths


# --------------------------------------------------------------------------- #
# Audit and import guard
# --------------------------------------------------------------------------- #


def test_no_audit_row_holds_a_party_a_quote_or_an_amount(on: SimpleNamespace) -> None:
    promise = _record(on, _invoice(), _terms(quote="Metro will wire it Friday"))
    ep.close(on.owner, promise.id, "new_date", new_by="2026-12-10")
    rows = [a for a in on.audited if a[0].startswith("promise_")]
    assert {a[0] for a in rows} == {"promise_recorded", "promise_closed"}
    text = json.dumps([(e, s, kw.get("details")) for e, s, kw in rows])
    for secret in (CUSTOMER, "Metro", "wire it", "8320", "8,320"):
        assert secret not in text
    assert all(kw["private_to_person"] == on.principal for _e, _s, kw in rows)


def test_the_promise_events_are_never_posted_from_outside() -> None:
    from openexecutive.api.routes.audit import CODE_ONLY_EVENT_TYPES
    from openexecutive.audit.logger import EVENT_TYPES

    events = {"promise_recorded", "promise_refused", "promise_checked", "promise_closed", "promise_reopened",
              "promise_forgotten"}
    assert events <= set(EVENT_TYPES) and events <= CODE_ONLY_EVENT_TYPES


_PKG = Path(ep.__file__).resolve().parents[1]
# Whatever rates, scores, chases or alerts on parties: alerts, watch jobs
# (collections, late deliveries), credit, briefs, scoring.
_GUARDED = (
    [p for d in ("alerts", "watch", "briefing", "monitoring") for p in (_PKG / d).rglob("*.py")]
    # The nudge engine and open loops: what is chased, unattended.
    + [_PKG / "attunement" / "open_loops.py", _PKG / "scheduler" / "nudge_engine.py"]
    + [p for pattern in ("*alert*", "*credit*", "*collection*", "*scor*", "*dunning*", "*rank*")
       for p in _PKG.rglob(f"{pattern}.py")]
)


def test_no_alert_scoring_or_collections_module_imports_promises() -> None:
    assert any(p.name == "collections.py" for p in _GUARDED)
    assert all(p.exists() for p in _GUARDED)
    for path in sorted(set(_GUARDED)):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(f"{node.module}.{a.name}" for a in node.names)]
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                names = [node.value]
            assert not any("erpnext_promise" in n for n in names), path


def test_the_switch_reads_off_principal_and_all(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import ValidationError

    from openexecutive.config import get_settings

    for raw, mode in (("", "off"), ("# later", "off"), ("Principal", "principal"), ("ALL", "all")):
        monkeypatch.setenv("ERPNEXT_PROMISES", raw)
        assert get_settings().erpnext_promises == mode
    monkeypatch.setenv("ERPNEXT_PROMISES", "everyone")
    with pytest.raises(ValidationError):
        get_settings()
    monkeypatch.delenv("ERPNEXT_PROMISES")
    assert get_settings().erpnext_promises == "off" and get_settings().erpnext_promise_grace_days == 1


# --------------------------------------------------------------------------- #
# Hardening: attempts, structured answers, caller evidence, email, archive
# --------------------------------------------------------------------------- #


def test_record_attempts_are_capped_a_day_refused_or_not_and_forget_keeps_the_count(on: SimpleNamespace) -> None:
    for _ in range(ep.ATTEMPT_CAP):
        with pytest.raises(ep.PromiseRefused):
            asyncio.run(ep.record(on.owner, on.caller, _terms(by="soon")))
    ep.forget(on.principal)
    for _ in range(3):
        with pytest.raises(ep.PromiseRefused) as refused:
            _record(on, _invoice())
        assert refused.value.code == "attempts" and on.erp.calls == []
    # Only the first try past the cap leaves a row.
    rows = [a for a in on.audited if a[0] == "promise_refused"]
    assert len(rows) == ep.ATTEMPT_CAP + 1
    assert {json.dumps(r[2]["details"]) for r in rows} == {'{"reason": "bad_date"}', '{"reason": "attempts"}'}
    assert all(r[2]["private_to_person"] == on.principal for r in rows)


@pytest.mark.parametrize(("said", "kind"), [
    (_error(f"Sales Invoice '{INV}' was not found"), "not_found"),
    (f"Error executing tool get_record: Sales Invoice '{INV}' was not found", "not_found"),
    (_error(f"Permission denied: this ERPNext user cannot read Sales Invoice '{INV}'"), "no_access"),
    (_error(f"Permission denied: the asker's own access doesn't include Sales Invoice '{INV}'"), "no_access"),
    # Not ERPNext's answer about exactly this document: a failed read.
    (_error("Sales Invoice 'ACC-SINV-2026-00999' was not found"), "failed"),
    (_error(f"Purchase Order '{INV}' was not found"), "failed"),
    (_error(f"Report not found; also Sales Invoice '{INV}' was not found"), "failed"),
    (_error("Permission denied"), "failed"),
    (_error("the gateway timed out: not found"), "failed"),
    ("Internal server error", "failed"),
])
def test_gone_only_on_erpnexts_own_answer_naming_the_document(said: str, kind: str) -> None:
    assert ep._classify(said, "Sales Invoice", INV).kind == kind
    # Without the document it is about (a receipts list), never gone.
    assert ep._classify(said).kind in ("failed", "refused")


def test_a_failed_read_changes_nothing(on: SimpleNamespace) -> None:
    pid = _seed(on.principal, INV, flag_seq=3)
    _check(on, _error("Report not found"))
    found = ep.get(pid, on.principal, OWNER)
    assert found is not None and (found.state, found.checked_at, found.checked_seq) == ("open", None, 0)


def test_the_marker_reads_only_the_three_doctypes(on: SimpleNamespace) -> None:
    for doctype in ("Customer", "Contact", "Sales Order", ""):
        with pytest.raises(PromiseReadRefused, match="promise-read-tool"), \
                _marked(on.owner, args={**ARGS, "doctype": doctype}):
            pass
    for doctype in ("Sales Invoice", "Purchase Order", "Purchase Receipt"):
        with _marked(on.owner, args={**ARGS, "doctype": doctype}):
            pass


def test_the_gateway_reads_only_the_three_doctypes_even_under_a_marker(on: SimpleNamespace) -> None:
    gateway = mcp_gateway.get_active_gateway()
    assert gateway is not None
    args = {"doctype": "Customer", "name": "Metro"}
    marker = erpnext_caller.PromiseRead(
        "erpnext__get_record", erpnext_caller.arguments_digest(args), erpnext_caller.ErpnextCaller("user", OWNER),
        on.principal, api_kind="open", api_email=OWNER, api_caller=on.caller,
    )
    token = erpnext_caller._promise_read.set(marker)
    try:
        said = asyncio.run(gateway.call_tool({"name": "erpnext__get_record", "arguments": args}))
    finally:
        erpnext_caller._promise_read.reset(token)
    assert "error" in json.loads(said) and on.erp.calls == []


def test_the_marker_needs_the_owners_verified_caller_the_principal_included(
    on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for caller in (None, Caller("open", TEAM), Caller("service", "")):
        with pytest.raises(PromiseReadRefused, match="promise-read-unverified"), _marked(on.owner, caller):
            pass
    # Signing off and no local login: whoever holds the shared secret.
    monkeypatch.delenv("OE_LOCAL_LOGIN")
    with pytest.raises(PromiseReadRefused, match="promise-read-unverified"), _marked(on.owner):
        pass
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    with _marked(on.owner, Caller("user", OWNER)):
        pass
    with pytest.raises(PromiseReadRefused, match="promise-read-unverified"), _marked(on.owner, Caller("user", TEAM)):
        pass


def test_the_gateway_verifies_the_caller_again_when_it_signs(
    on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = mcp_gateway.get_active_gateway()
    assert gateway is not None

    async def go() -> str:
        with _marked(on.owner):
            monkeypatch.delenv("OE_LOCAL_LOGIN")
            return await gateway.call_tool({"name": "erpnext__get_record", "arguments": ARGS})

    assert "error" in json.loads(asyncio.run(go())) and on.erp.calls == []


def test_a_changed_email_hides_and_stops_its_promises(on: SimpleNamespace, client: TestClient) -> None:
    promise = _record(on, _invoice())
    with people_store._get_conn() as conn:
        conn.execute("UPDATE people SET email = ? WHERE id = ?", ("olivia@new.example", on.principal))
    moved = people_store.get_person(on.principal)
    assert ep.listed(on.principal, ep.email_of(moved)) == []
    on.clock.t += timedelta(minutes=2)
    ep.flag(9, doctype="Sales Invoice", name=INV)
    assert asyncio.run(ep.check(moved, Caller("open", "olivia@new.example"))).reads == 0
    with pytest.raises(ep.PromiseRefused):
        ep.close(moved, promise.id, "kept")
    assert client.get("/promises", headers={"x-caller-email": "olivia@new.example"}).json()["promises"] == []
    with people_store._get_conn() as conn:
        conn.execute("UPDATE people SET email = ? WHERE id = ?", (OWNER, on.principal))
    assert [p.id for p in ep.listed(on.principal, OWNER)] == [promise.id]


def _as(kind: str, email: str = "", surface: str = "") -> dict[str, str]:
    return {"x-test-caller": f"{kind}|{email}|{surface}"}


def test_the_routes_by_kind_of_caller(on: SimpleNamespace, client: TestClient,
                                      monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERPNEXT_PROMISES", "all")
    mine = _seed(on.principal, INV)
    theirs = _seed(on.teammate, "THEIRS")

    def ids(headers: dict[str, str]) -> list[int] | int:
        got = client.get("/promises", headers=headers)
        return [p["id"] for p in got.json()["promises"]] if got.status_code == 200 else got.status_code

    # Local login, signing off: the principal; a teammate's email is the request's word only.
    assert ids(_as("open")) == [mine] and ids(ME) == [mine]
    assert ids(MATE) == 404
    # Signed sign-ins: a signed user is themselves; the operator is the principal on local login.
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    assert ids(_as("user", OWNER)) == [mine] and ids(_as("user", TEAM)) == [theirs]
    assert ids(_as("operator")) == [mine]
    assert ids(_as("service")) == 404
    # A host origin's page: never, whoever it names.
    assert ids(_as("user", OWNER, HOST_SURFACE)) == 404
    # Shared secret only (no signing, no local login): nobody.
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: False)
    monkeypatch.delenv("OE_LOCAL_LOGIN")
    assert ids(ME) == 404 and ids(_as("open")) == 404


def test_archiving_survives_a_failed_promise_delete_and_the_sweep_finishes_it(
    on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed(on.teammate, "A")

    def boom(person_id: int, db_path: Any = None) -> None:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(ep, "forget_archived", boom)
    assert people_store.archive_person(on.teammate)
    assert [r["owner"] for r in _rows()] == [on.teammate]
    assert ep.sweep(datetime(2026, 12, 2, tzinfo=UTC), today=TODAY)["archived"] == 1
    assert _rows() == []


def test_a_waiting_proposal_goes_after_thirty_days(on: SimpleNamespace) -> None:
    with ep._conn(immediate=True) as conn:
        conn.execute(f"INSERT INTO {ep.PROPOSALS_TABLE} (owner, payload, created_at) VALUES (?, '{{}}', ?)",
                     (on.principal, "2026-10-01T00:00:00.000000+00:00"))
        conn.execute(f"INSERT INTO {ep.PROPOSALS_TABLE} (owner, payload, created_at) VALUES (?, '{{}}', ?)",
                     (on.principal, "2026-11-25T00:00:00.000000+00:00"))
    assert ep.sweep(datetime(2026, 12, 2, tzinfo=UTC), today=TODAY)["proposals"] == 1


def test_an_older_table_gets_the_new_columns(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    conn = sqlite3.connect(str(path))
    conn.execute(f"CREATE TABLE {ep.PROMISES_TABLE} (id INTEGER PRIMARY KEY, owner INTEGER, doctype TEXT,"
                 " name TEXT, closed_at TEXT)")
    conn.execute(f"CREATE UNIQUE INDEX {ep.PROMISES_TABLE}_one_open ON {ep.PROMISES_TABLE} (owner, doctype, name)"
                 " WHERE closed_at IS NULL")
    conn.commit()
    conn.close()
    ep.initialize_db(path)
    conn = sqlite3.connect(str(path))
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({ep.PROMISES_TABLE})")}
    index = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (f"{ep.PROMISES_TABLE}_one_open",)).fetchone()
    conn.close()
    assert {"owner_email", "outcome_doc_type"} <= cols and "owner_email" in index[0]
