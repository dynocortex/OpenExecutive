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


async def _ask(person: Any, asker: int, **kw: Any) -> authority.Verdict:
    return await authority.may_decide(
        person.id if person is not None else 0, doctype=kw.pop("doctype", "Purchase Order"),
        company=kw.pop("company", COMPANY), amount=kw.pop("amount", 6000.0), asker_id=asker,
        use=kw.pop("use", "who_decides"), expected_currency=kw.pop("expected_currency", "USD"), **kw,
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
    ({"company": "Acme\u202e"}, "company"),
    ({"own": 1}, "own"),
    ({"amount": 10**400}, "amount"),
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
    {"reason": "holds Purchase\u202eManager"},
    {"reason": "holds Purchase\u200bManager"},
    {"reason": "holds Purchase Manager\U000e0041"},
    {"reason": "holds Purchase Manager\ufe0f\ufe0e\ufe0f"},
    {"reason": "holds Purchase\u3164Manager"},
    {"reason": "holds Purchase \u0301Manager"},
    {"reason": "holds Purchase Manager\u0301\u0301\u0301\u0301"},
    {"amount": 10**400},
])
def test_an_answer_outside_its_exact_shape_or_echo_is_dropped(over: dict[str, Any]) -> None:
    args = authority.arguments(NINA, doctype="Purchase Order", company=COMPANY, amount=6000.0, action="approve",
                               own=False)
    assert authority.parse_result({**VECTOR["result"], **over}, args, "USD") is None


# --------------------------------------------------------------------------- #
# The marker and the gateway's gate
# --------------------------------------------------------------------------- #


def test_the_marker_is_service_alone_and_runs_inside_no_other_marker(
    erp: FakeErpnext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = {"person": NINA, "doctype": "Purchase Order", "company": COMPANY, "amount": 1.0, "action": "approve",
            "own": False}
    with erpnext_caller.authority_run(args):
        assert erpnext_caller.caller_for(None) == erpnext_caller.ErpnextCaller("service")
        assert erpnext_caller.authority_call_for(authority.TOOL, args)
        assert not erpnext_caller.authority_call_for(authority.TOOL, {**args, "person": "x@co.example"})
        assert not erpnext_caller.authority_call_for("erpnext__run_report", args)
        assert erpnext_caller.other_marker_bound()
        # Every "besides X" check counts it too: none of them is X.
        assert erpnext_caller.bound_besides_promise_read()
        assert erpnext_caller.bound_besides_record_check()
        assert erpnext_caller.bound_besides_export()
        assert erpnext_caller.bound_besides_rule_call()
    assert not erpnext_caller.in_authority_run()
    with erpnext_caller.oversight_run(), pytest.raises(ValueError), erpnext_caller.authority_run(args):
        pass
    # Never unsigned: without the caller key there is no marker.
    monkeypatch.delenv("ERPNEXT_CALLER_PRIVATE_KEY")
    with pytest.raises(ValueError, match="caller key"), erpnext_caller.authority_run(args):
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
    any_server = json.loads(asyncio.run(inside("gmail__search", {"q": "x"})))
    assert "who-decides lookup" in any_server["error"]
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


def test_off_by_default_no_call_and_people_decide(erp: FakeErpnext, nina: Any, roster: SimpleNamespace) -> None:
    assert asyncio.run(_ask(nina, roster.principal)).fallback == "off"
    assert erp.calls == []


def test_a_yes_is_asked_as_service_cached_and_audited_privately(
    on: list[tuple[str, dict[str, Any]]], erp: FakeErpnext, nina: Any, roster: SimpleNamespace,
) -> None:
    erp.replies.append(_answer(amount=6000.0))
    verdict = asyncio.run(_ask(nina, roster.teammate, use="card_line"))
    assert verdict.yes and verdict.code == "rule_role"
    tool, sent = erp.calls[-1]
    assert tool == authority.TOOL
    assert {k: v for k, v in sent.items() if k != erpnext_caller.ASSERTION_ARG} == {
        "person": NINA, "doctype": "Purchase Order", "company": COMPANY, "amount": 6000.0, "action": "approve",
        "own": False,
    }
    assert erp.claims()["kind"] == "service"
    # The same question within ten minutes costs no call, and each asker's
    # first hit is audited once.
    for _ in range(3):
        assert asyncio.run(_ask(nina, roster.principal)) == verdict
    assert len(erp.calls) == 1
    assert [k for k, _d in on] == ["erpnext_authority_read"] * 2
    details = on[0][1]
    assert details["_principal_only"] and details["_private"]
    assert (details["use"], details["asker_id"], details["person_id"], details["verdict"]) == (
        "card_line", roster.teammate, nina.id, "yes")
    assert on[1][1]["asker_id"] == roster.principal
    assert "reason" not in details and NINA not in json.dumps(details)


@pytest.mark.parametrize(("reply", "fallback"), [
    (json.dumps({"error": "Reading who decides is off on this site."}), "off"),
    (json.dumps({"error": "Too many who-decides reads this hour; try again later."}), "limited"),
    (json.dumps({"error": "person must be one email."}), "error"),
    (_answer(currency="EUR"), "error"),
])
def test_a_refusal_or_a_foreign_answer_falls_back_and_is_never_cached(
    on: list[tuple[str, dict[str, Any]]], erp: FakeErpnext, nina: Any, roster: SimpleNamespace, reply: str,
    fallback: str,
) -> None:
    erp.replies.append(reply)
    assert asyncio.run(_ask(nina, roster.principal)).fallback == fallback
    erp.replies.append(_answer())
    assert asyncio.run(_ask(nina, roster.principal)).yes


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
        assert asyncio.run(_ask(person, roster.principal)).fallback == "no_person"
    # The asker must be a team member too, and the use one of ours.
    teammate = people_store.get_person(roster.teammate)
    assert asyncio.run(_ask(teammate, contact.id)).fallback == "no_asker"
    assert asyncio.run(_ask(teammate, roster.principal, use="anything")).fallback == "no_asker"
    assert asyncio.run(_ask(teammate, roster.principal, expected_currency="")).fallback == "error"
    # Whatever a caller passes through: a fallback, never a raise.
    for bad in ({"doctype": ["Purchase Order"]}, {"action": {"x": 1}}, {"use": ["who_decides"]},
                {"expected_currency": 840}):
        assert asyncio.run(_ask(teammate, roster.principal, **bad)).fallback == "error", bad
    assert erp.calls == []


def test_an_address_off_the_people_roster_is_never_signed(
    on: list[tuple[str, dict[str, Any]]], erp: FakeErpnext, roster: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """may_decide is signed only about a team member read from People: the
    lookup takes a People id, never an address, so whoever asks can't probe
    an email for an ERP account or its roles (the verdict tells no_user apart
    and names roles)."""
    import inspect

    from openexecutive.orchestrator import erpnext_caller

    assert "email" not in inspect.signature(authority.may_decide).parameters
    signed: list[dict[str, Any]] = []
    real = erpnext_caller.authority_run

    def spy(arguments: dict[str, Any]):  # type: ignore[no-untyped-def]
        signed.append(arguments)
        return real(arguments)

    monkeypatch.setattr(erpnext_caller, "authority_run", spy)
    for typed in ("someone@elsewhere.example", "NINA@CO.EXAMPLE", 987654, -1, True, 1.0, None):
        verdict = asyncio.run(authority.may_decide(
            typed,  # type: ignore[arg-type]
            doctype="Purchase Order", company=COMPANY, amount=6000.0, asker_id=roster.principal,
            use="who_decides", expected_currency="USD",
        ))
        assert verdict.fallback == "no_person", typed
    assert signed == [] and erp.calls == []


def test_a_reason_in_devanagari_passes_and_a_refreshed_hit_is_audited_again(
    on: list[tuple[str, dict[str, Any]]], erp: FakeErpnext, nina: Any, roster: SimpleNamespace,
) -> None:
    args = authority.arguments(NINA, doctype="Purchase Order", company=COMPANY, amount=6000.0, action="approve",
                               own=False)
    assert authority.parse_result({**VECTOR["result"], "reason": "holds \u0915\u0915\u094b\u0902"}, args,
                                  "USD") is not None
    erp.replies.append(_answer())
    asyncio.run(_ask(nina, roster.principal))
    asyncio.run(_ask(nina, roster.teammate))
    assert len(on) == 2
    # The entry refreshed (a new read): each asker's next hit is audited again.
    for key, (at, verdict) in list(authority._cache.items()):
        authority._cache[key] = (at + 1.0, verdict)
    asyncio.run(_ask(nina, roster.teammate))
    assert len(on) == 3


def test_a_person_changed_while_the_call_was_out_is_not_named(
    on: list[tuple[str, dict[str, Any]]], erp: FakeErpnext, nina: Any, roster: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.integrations import erpnext_drafts as drafts

    real = drafts._call

    async def answer_then_change(tool: str, args: dict[str, Any]) -> Any:
        out = await real(tool, args)
        people_store.update_person(nina.id, email="nina.new@co.example")
        return out

    monkeypatch.setattr(drafts, "_call", answer_then_change)
    erp.replies.append(_answer())
    assert asyncio.run(_ask(nina, roster.principal)).fallback == "no_person"


def test_never_in_a_run_nobody_is_watching(
    on: list[tuple[str, dict[str, Any]]], erp: FakeErpnext, nina: Any, roster: SimpleNamespace,
) -> None:
    from openexecutive.orchestrator.schedule_tools import current_session

    token = current_session.set(SimpleNamespace(unattended=True))
    try:
        assert asyncio.run(_ask(nina, roster.principal)).fallback == "unattended"
    finally:
        current_session.reset(token)
    assert erp.calls == []


def test_the_hour_is_paced_on_this_side(
    on: list[tuple[str, dict[str, Any]]], erp: FakeErpnext, nina: Any, roster: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = authority.time.monotonic()
    # One asker's hour used up: theirs only, and not audited.
    monkeypatch.setattr(authority, "_asker_calls", {roster.teammate: deque([now] * authority.CALLS_PER_ASKER_HOUR)})
    assert asyncio.run(_ask(nina, roster.teammate)).fallback == "limited"
    assert on == [] and erp.calls == []
    erp.replies.append(_answer())
    assert asyncio.run(_ask(nina, roster.principal)).yes
    # The install's hour used up: everyone's.
    monkeypatch.setattr(authority, "_cache", {})
    monkeypatch.setattr(authority, "_calls", deque([now] * authority.CALLS_PER_HOUR))
    assert asyncio.run(_ask(nina, roster.principal)).fallback == "limited"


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
                                                         expected_currency="USD", asker_id=roster.principal,
                                                         use="who_decides"))
    assert fallback == "" and [p.id for p, _v in found] == [order[1]]
    # A refusal stops the lookup and says why.
    authority._cache.clear()
    erp.replies.append(json.dumps({"error": "Reading who decides is off on this site."}))
    found, fallback = asyncio.run(authority.erp_deciders(doctype="Purchase Order", company=COMPANY, amount=6000.0,
                                                         exclude=frozenset({order[0]}), expected_currency="USD",
                                                         asker_id=roster.principal, use="who_decides"))
    assert (found, fallback) == ([], "off")
