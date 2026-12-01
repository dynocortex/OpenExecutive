# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""Who decides, read from ERPNext's own rules (integrations/erpnext_authority.py):
the shared vector, the call's arguments and the answer's exact shape, the
code-only marker and the gateway's gate around oe_connector's may_decide, the
switch, the fallbacks, the cache, the pacing and the private audit row."""
from __future__ import annotations

import asyncio
import json
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.integrations import erpnext_authority as authority
from openexecutive.orchestrator import erpnext_caller, mcp_gateway
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store

from .test_delegation_tools import db, fresh_turn_state  # noqa: F401
from .test_erpnext_drafts import FakeErpnext, erp, roster  # noqa: F401

VECTOR = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "erpnext" / "who_decides_vector.json").read_text(encoding="utf-8")
)
COMPANY = VECTOR["call"]["company"]
NINA = "nina@co.example"


@pytest.fixture
def on(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    monkeypatch.setenv("ERPNEXT_ROLE_READS", "true")
    monkeypatch.setattr(authority, "_calls", deque())
    monkeypatch.setattr(authority, "_cache", {})
    audited: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "openexecutive.audit.log_event",
        lambda kind, _s, **k: audited.append((kind, {**(k.get("details") or {}), "_principal_only": k.get("principal_only"),
                                                    "_private": k.get("private")})),
    )
    return audited


@pytest.fixture
def nina(roster: SimpleNamespace) -> Any:
    person_id = people_store.upsert_person(full_name="Nina Petrov", role="Buyer", email=NINA)
    people_registry.invalidate()
    return people_store.get_person(person_id)


def _answer(**over: Any) -> str:
    return json.dumps({**VECTOR["result"], **over})


async def _ask(person: Any, **kw: Any) -> authority.Verdict:
    return await authority.may_decide(
        person, doctype=kw.pop("doctype", "Purchase Order"), company=kw.pop("company", COMPANY),
        amount=kw.pop("amount", 6000.0), **kw,
    )


# --------------------------------------------------------------------------- #
# The contract
# --------------------------------------------------------------------------- #


def test_the_vector_is_the_reads_contract() -> None:
    assert VECTOR["tool"] == authority.TOOL.removeprefix("erpnext__") and VECTOR["caller"] == "service"
    assert set(VECTOR["arguments"]["doctype"]["enum"]) == authority.DECIDE_DOCTYPES
    assert set(VECTOR["arguments"]["action"]["enum"]) == authority.ACTIONS
    assert {c["code"]: c["decides"] for c in VECTOR["codes"]} == authority.CODES
    words = {r["words"] for r in VECTOR["refusals"]}
    assert {authority.OFF_WORDS, authority.LIMITED_WORDS} <= words
    call = VECTOR["call"]
    args = authority.arguments(call["person"], doctype=call["doctype"], company=call["company"],
                               amount=call["amount"], action=call["action"], own=call["own"])
    assert args == call
    verdict = authority.parse_result(VECTOR["result"], args, "USD")
    assert verdict == authority.Verdict("yes", "rule_role", VECTOR["result"]["reason"], "USD")
    assert VECTOR["limits"]["calls_an_hour"] > authority.CALLS_PER_HOUR


@pytest.mark.parametrize(("kw", "why"), [
    ({"doctype": "Journal Entry"}, "doctype"),
    ({"action": "approve_all"}, "action"),
    ({"action": "raise_credit"}, "action"),  # only on Customer
    ({"doctype": "Customer", "action": "raise_credit"}, "amount"),  # no amount for a raise
    ({"amount": -1.0}, "amount"),
    ({"amount": float("nan")}, "amount"),
    ({"amount": None}, "amount"),
    ({"company": " "}, "company"),
])
def test_a_call_the_site_would_refuse_is_never_built(kw: dict[str, Any], why: str) -> None:
    base: dict[str, Any] = {"doctype": "Purchase Order", "company": COMPANY, "amount": 10.0, "action": "approve",
                            "own": False}
    with pytest.raises(ValueError, match=why):
        authority.arguments(NINA, **{**base, **kw})
    raise_args = authority.arguments(NINA, doctype="Customer", company=COMPANY, amount=None,
                                     action="raise_credit", own=False)
    assert "amount" not in raise_args


@pytest.mark.parametrize("over", [
    {"decides": "maybe"},
    {"code": "rule_needs_role"},  # a no's code on a yes
    {"code": "made_up"},
    {"reason": "x" * 401},
    {"reason": "holds\nPurchase Manager"},
    {"reason": ""},
    {"doctype": "Sales Order"},
    {"company": "Another Co"},
    {"action": "raise_credit"},
    {"currency": "EUR"},
    {"currency": "usd"},
    {"amount": 6001.0},
    {"person": NINA},
])
def test_an_answer_outside_its_exact_shape_or_echo_is_dropped(over: dict[str, Any]) -> None:
    args = authority.arguments(NINA, doctype="Purchase Order", company=COMPANY, amount=6000.0, action="approve",
                               own=False)
    assert authority.parse_result({**VECTOR["result"], **over}, args, "USD") is None


# --------------------------------------------------------------------------- #
# The marker and the gateway's gate
# --------------------------------------------------------------------------- #


def test_the_marker_is_service_alone_and_runs_inside_no_other_marker() -> None:
    args = {"person": NINA, "doctype": "Purchase Order", "company": COMPANY, "amount": 1.0, "action": "approve",
            "own": False}
    with erpnext_caller.authority_run(args):
        assert erpnext_caller.caller_for(None) == erpnext_caller.ErpnextCaller("service")
        assert erpnext_caller.authority_call_for(authority.TOOL, args)
        assert not erpnext_caller.authority_call_for(authority.TOOL, {**args, "person": "x@co.example"})
        assert not erpnext_caller.authority_call_for("erpnext__run_report", args)
        assert erpnext_caller.other_marker_bound()
    assert not erpnext_caller.in_authority_run()
    with erpnext_caller.oversight_run(), pytest.raises(ValueError), erpnext_caller.authority_run(args):
        pass


def test_the_gateway_lets_may_decide_through_only_inside_its_own_marker(erp: FakeErpnext) -> None:
    gateway = mcp_gateway.get_active_gateway()
    assert gateway is not None
    args = {"person": NINA, "doctype": "Purchase Order", "company": COMPANY, "amount": 1.0, "action": "approve",
            "own": False}
    outside = json.loads(asyncio.run(gateway.call_tool({"name": authority.TOOL, "arguments": args})))
    assert "who-decides lookup" in outside["error"]

    async def inside(name: str, sent: dict[str, Any]) -> Any:
        with erpnext_caller.authority_run(args):
            return await gateway.call_tool({"name": name, "arguments": sent})

    other_args = json.loads(asyncio.run(inside(authority.TOOL, {**args, "person": "boss@co.example"})))
    assert "who-decides lookup" in other_args["error"]
    other_tool = json.loads(asyncio.run(inside("erpnext__get_record", {"doctype": "ToDo", "name": "x"})))
    assert "who-decides lookup" in other_tool["error"]
    assert erp.calls == []


def test_the_model_is_never_offered_may_decide(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit._erpnext_pins import pin_listing

    listed = "".join(f"## {n}\n**Description:** {n}\n\n" for n in (authority.TOOL, "erpnext__run_report"))
    pin_listing(monkeypatch, listed)
    kept = mcp_gateway._drop_blocked_tools(listed)
    assert "erpnext__run_report" in kept and authority.TOOL not in kept


# --------------------------------------------------------------------------- #
# The lookup
# --------------------------------------------------------------------------- #


def test_off_by_default_no_call_and_people_decide(erp: FakeErpnext, nina: Any) -> None:
    assert asyncio.run(_ask(nina)).fallback == "off"
    assert erp.calls == []


def test_a_yes_is_asked_as_service_cached_and_audited_privately(
    on: list[tuple[str, dict[str, Any]]], erp: FakeErpnext, nina: Any,
) -> None:
    erp.replies.append(_answer(amount=6000.0))
    verdict = asyncio.run(_ask(nina, expected_currency="USD", use="card_line", asker_id=3))
    assert verdict.yes and verdict.code == "rule_role"
    tool, sent = erp.calls[-1]
    assert tool == authority.TOOL
    assert {k: v for k, v in sent.items() if k != erpnext_caller.ASSERTION_ARG} == {
        "person": NINA, "doctype": "Purchase Order", "company": COMPANY, "amount": 6000.0, "action": "approve",
        "own": False,
    }
    assert erp.claims()["kind"] == "service"
    # The same question within ten minutes costs nothing.
    assert asyncio.run(_ask(nina, expected_currency="USD")) == verdict and len(erp.calls) == 1
    [(kind, details)] = on[:1]
    assert kind == "erpnext_authority_read" and details["_principal_only"] and details["_private"]
    assert (details["use"], details["asker_id"], details["person_id"], details["verdict"]) == (
        "card_line", 3, nina.id, "yes")
    assert "reason" not in details and NINA not in json.dumps(details)


@pytest.mark.parametrize(("reply", "fallback"), [
    (json.dumps({"error": "Reading who decides is off on this site."}), "off"),
    (json.dumps({"error": "Too many who-decides reads this hour; try again later."}), "limited"),
    (json.dumps({"error": "person must be one email."}), "error"),
    (_answer(currency="EUR"), "error"),
])
def test_a_refusal_or_a_foreign_answer_falls_back_and_is_never_cached(
    on: list[tuple[str, dict[str, Any]]], erp: FakeErpnext, nina: Any, reply: str, fallback: str,
) -> None:
    erp.replies.append(reply)
    assert asyncio.run(_ask(nina, expected_currency="USD")).fallback == fallback
    erp.replies.append(_answer())
    assert asyncio.run(_ask(nina, expected_currency="USD")).yes


def test_only_a_team_member_is_ever_asked_about(
    on: list[tuple[str, dict[str, Any]]], erp: FakeErpnext, roster: SimpleNamespace,
) -> None:
    contact = people_store.get_person(people_store.upsert_person(full_name="Vera Vendor", email="v@x.example",
                                                                 kind="contact"))
    demo = people_store.get_person(people_store.upsert_person(full_name="Demo Dee", email="d@co.example"))
    with people_store._get_conn(None) as conn:
        conn.execute("UPDATE people SET directory_demo = 1 WHERE id = ?", (demo.id,))
    demo = people_store.get_person(demo.id)
    no_email = people_store.get_person(people_store.upsert_person(full_name="No Mail"))
    for person in (contact, demo, no_email, None):
        assert asyncio.run(_ask(person)).fallback == "no_person"
    assert erp.calls == []


def test_the_hour_is_paced_on_this_side(
    on: list[tuple[str, dict[str, Any]]], erp: FakeErpnext, nina: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(authority, "_calls", deque([authority.time.monotonic()] * authority.CALLS_PER_HOUR))
    assert asyncio.run(_ask(nina)).fallback == "limited"
    assert erp.calls == []


def test_deciders_are_asked_in_order_until_enough_say_yes(
    on: list[tuple[str, dict[str, Any]]], erp: FakeErpnext, roster: SimpleNamespace, nina: Any,
) -> None:
    order = [p.id for p in authority.team()]
    # The principal last; a teammate before.
    assert order[-1] == roster.principal and nina.id in order
    erp.replies.extend([
        _answer(decides="no", code="rule_needs_role",
                reason="Purchase Orders from USD 2,000.00 need Purchase Manager by an Authorization Rule"),
        _answer(),
    ])
    found, fallback = asyncio.run(authority.erp_deciders(doctype="Purchase Order", company=COMPANY, amount=6000.0,
                                                         expected_currency="USD"))
    assert fallback == "" and [p.id for p, _v in found] == [order[1]]
    # A refusal stops the lookup and says why.
    authority._cache.clear()
    erp.replies.append(json.dumps({"error": "Reading who decides is off on this site."}))
    found, fallback = asyncio.run(authority.erp_deciders(doctype="Purchase Order", company=COMPANY, amount=6000.0,
                                                         exclude=frozenset({order[0]})))
    assert (found, fallback) == ([], "off")
