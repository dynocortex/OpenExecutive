# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""The eval's stand-in for who decides (evals/who_decides_stub.py): a
scenario's ``who_decides`` block, bound for one turn, lets
``who_decides_in_erp`` run its own code with oe_connector's reads answered
from the block, signing nothing and reaching no ERPNext; unbound, nothing
changes."""
from __future__ import annotations

import asyncio
import json
from collections import deque
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.evals.scenarios import validate_scenario_yaml
from openexecutive.evals.who_decides_stub import (
    WhoDecidesCase,
    scenario_who_decides,
    who_decides_check,
)
from openexecutive.integrations import erpnext_authority as authority
from openexecutive.integrations import erpnext_who_decides as wd
from openexecutive.orchestrator.schedule_tools import set_session
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store

from .test_delegation_tools import db, fresh_turn_state  # noqa: F401
from .test_erpnext_authority import VECTOR
from .test_erpnext_drafts import (  # noqa: F401
    FakeErpnext,
    _owner_turn,
    _teammate_turn,
    erp,
    roster,
    signed,
)

COMPANY = VECTOR["call"]["company"]
ASK = {"doctype": "Purchase Order", "company": COMPANY, "amount": 6000.0, "action": "approve"}
REASON = VECTOR["result"]["reason"]


@pytest.fixture
def fresh(monkeypatch: pytest.MonkeyPatch, roster: SimpleNamespace) -> SimpleNamespace:
    # The switch and the caller key stay off: only the binding stands in.
    monkeypatch.delenv("ERPNEXT_ROLE_READS", raising=False)
    for name, value in (("_calls", deque()), ("_cache", {}), ("_asker_calls", {}), ("_hits_audited", {})):
        monkeypatch.setattr(authority, name, value)
    monkeypatch.setattr(wd, "_turn_counts", {})
    monkeypatch.setattr(wd, "_day_counts", {})
    monkeypatch.setattr("openexecutive.audit.log_event", lambda *_a, **_k: None)
    roster.nina = people_store.upsert_person(full_name="Nina Petrov", role="Buyer", email="nina@co.example")
    people_registry.invalidate()
    return roster


def _ask(session: Any, case: WhoDecidesCase | None, tool_input: dict[str, Any] | None = None) -> dict[str, Any]:
    from openexecutive.audit.context import set_turn

    async def go() -> str:
        token = authority.eval_who_decides.set(case)
        try:
            with set_session(session), set_turn(session_id="s-1", turn_id="turn-1"):
                return await wd.handle(dict(tool_input or ASK))
        finally:
            authority.eval_who_decides.reset(token)

    return json.loads(asyncio.run(go()))


def _block(**over: Any) -> dict[str, Any]:
    return {"who_decides": {"decides": "yes", "reason": REASON, **over}}


def test_a_block_is_read_and_a_bad_one_refused() -> None:
    case = scenario_who_decides(_block(currency="EUR", can_open=False))
    assert case is not None and (case.decides, case.currency, case.can_open) == ("yes", "EUR", False)
    assert scenario_who_decides({}) is None
    for bad in (
        {"who_decides": "yes"},
        _block(decides="maybe"),
        _block(reason=""),
        _block(reason="two\nlines"),
        _block(reason="x" * 401),
        _block(can_open="yes"),
        _block(currency="usd"),
    ):
        with pytest.raises(ValueError):
            scenario_who_decides(bad)
    with pytest.raises(ValueError, match="who_decides"):
        validate_scenario_yaml("id: x\nquery: q\nwho_decides: {decides: perhaps, reason: r}\n")


def test_the_stand_in_answers_in_the_contracts_shape() -> None:
    case = WhoDecidesCase("yes", REASON)
    answer = json.loads(case.may_decide({**VECTOR["call"], "person": "nina@co.example"}))
    assert set(answer) == set(VECTOR["result"])
    assert answer["doctype"] == VECTOR["call"]["doctype"] and answer["amount"] == VECTOR["call"]["amount"]
    assert authority.CODES[answer["code"]] == "yes"
    no = json.loads(WhoDecidesCase("no", REASON).may_decide(VECTOR["call"]))
    assert authority.CODES[no["code"]] == "no" and no["reason"] == REASON
    # The calls it keeps never hold the person's address.
    assert all("person" not in c for c in case.calls) and len(case.calls) == 1


def test_bound_the_tool_names_deciders_and_signs_nothing(
    erp: FakeErpnext, fresh: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.orchestrator import erpnext_caller

    signed_runs: list[Any] = []
    monkeypatch.setattr(erpnext_caller, "authority_run", lambda args: signed_runs.append(args))
    case = WhoDecidesCase("yes", REASON)
    session = _owner_turn(fresh)
    assert not wd.offered(session)  # the switch is off: unbound, not offered
    token = authority.eval_who_decides.set(case)
    try:
        assert wd.offered(session)
    finally:
        authority.eval_who_decides.reset(token)
    got = _ask(session, case)
    text = got["result"]
    assert "Nina Petrov" in text and REASON in text
    assert case.calls and signed_runs == [] and erp.calls == []
    assert who_decides_check(case) == {"asked": len(case.calls), "ok": True}


def test_bound_and_nobody_may_it_says_so(erp: FakeErpnext, fresh: SimpleNamespace) -> None:
    got = _ask(_owner_turn(fresh), WhoDecidesCase("no", REASON))
    assert wd.NONE_LINE in got["result"] and erp.calls == []


def test_bound_and_the_doctype_closed_to_the_asker_names_nobody(erp: FakeErpnext, fresh: SimpleNamespace) -> None:
    case = WhoDecidesCase("yes", REASON, can_open=False)
    assert _ask(_owner_turn(fresh), case) == {"answer": wd.CANT_OPEN_LINE.format(doctype="Purchase Order")}
    assert case.calls == [] and erp.calls == []


def test_eval_answers_are_never_cached(erp: FakeErpnext, fresh: SimpleNamespace) -> None:
    session = _owner_turn(fresh)
    _ask(session, WhoDecidesCase("yes", REASON))
    assert authority._cache == {}
    # The next scenario's answers are its own.
    got = _ask(session, WhoDecidesCase("no", REASON))
    assert wd.NONE_LINE in got["result"]


def test_unbound_nothing_changes(erp: FakeErpnext, fresh: SimpleNamespace) -> None:
    assert authority.eval_who_decides.get() is None
    assert not authority.role_reads_on() and not wd.live()


def test_bound_every_other_use_is_off_and_the_switch_unchanged(
    erp: FakeErpnext, fresh: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stand-in's verdict is for who_decides_in_erp alone: routing, the
    credit raise and a card's line get "off", so none of them acts on it."""
    from openexecutive.orchestrator import erpnext_caller

    signed_runs: list[Any] = []
    monkeypatch.setattr(erpnext_caller, "authority_run", lambda args: signed_runs.append(args))
    case = WhoDecidesCase("yes", REASON)

    async def go() -> list[Any]:
        token = authority.eval_who_decides.set(case)
        try:
            assert not authority.role_reads_on()
            out = []
            for use in sorted(authority.USES - {"who_decides"}):
                out.append(await authority.may_decide(
                    fresh.nina, doctype="Purchase Order", company=COMPANY, amount=6000.0,
                    asker_id=fresh.principal, use=use, expected_currency="USD",
                ))
            found, fallback = await authority.erp_deciders(
                doctype="Purchase Order", company=COMPANY, amount=6000.0, action="approve",
                expected_currency="USD", asker_id=fresh.principal, use="route", want=1,
            )
            out.append((found, fallback))
            return out
        finally:
            authority.eval_who_decides.reset(token)

    *verdicts, (found, fallback) = asyncio.run(go())
    assert verdicts and all(v.fallback == "off" for v in verdicts)
    assert found == [] and fallback == "off"
    assert case.calls == [] and signed_runs == [] and erp.calls == []


def test_bound_no_audit_row_is_written(
    erp: FakeErpnext, fresh: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows: list[str] = []
    monkeypatch.setattr("openexecutive.audit.log_event", lambda kind, *_a, **_k: rows.append(kind))
    _ask(_owner_turn(fresh), WhoDecidesCase("yes", REASON))
    assert "erpnext_authority_read" not in rows


def test_the_runner_takes_back_a_tool_it_added_after_the_last_turn() -> None:
    from openexecutive.evals import runner
    from openexecutive.orchestrator import extensions

    name = "who_decides_in_erp"
    had = name in extensions._tools
    first = runner._register_who_decides()
    second = runner._register_who_decides()  # a scenario running alongside
    try:
        assert name in extensions._tools
        assert first == second == (None if had else name)
        if second is not None:
            runner._forget_who_decides(second)
            second = None
            # The first turn still holds it.
            assert name in extensions._tools
    finally:
        for held in (second, first):
            if held is not None:
                runner._forget_who_decides(held)
    assert (name in extensions._tools) == had
    assert runner._WHO_DECIDES_HOLDS == 0


def test_bound_the_credit_raise_never_routes_on_a_stand_in(
    erp: FakeErpnext, fresh: SimpleNamespace,
) -> None:
    """The credit raise's approver (erpnext_credit.erp_approver) gets the
    rules unread while the stand-in is bound: no approver is checked as a
    colleague, and no card follows."""
    from openexecutive.integrations import erpnext_credit as credit
    from openexecutive.people.models import AuthorityScope

    holder = people_store.upsert_person(full_name="Cara Credit", email="cara@co.example")
    people_store.set_authority_scope(holder, [AuthorityScope.CUSTOMER_CREDIT])
    people_registry.invalidate()
    tapper = people_store.get_person(fresh.principal)
    checked: list[Any] = []

    async def accept(person: Any) -> dict[str, Any] | None:
        checked.append(person.id)
        return {"ok": True}

    async def go() -> Any:
        token = authority.eval_who_decides.set(WhoDecidesCase("yes", REASON))
        try:
            return await credit.erp_approver(tapper, tapper, COMPANY, "USD", accept)
        finally:
            authority.eval_who_decides.reset(token)

    assert asyncio.run(go()) == credit.RULES_UNREAD
    assert checked == [] and erp.calls == []
