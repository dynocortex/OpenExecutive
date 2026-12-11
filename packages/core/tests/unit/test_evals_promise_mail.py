"""A ``type: promise_mail`` scenario runs the inbox watcher's promise pass
(integrations/erpnext_promise_mail.py ``consider``) on one email, with the
model and the content check stubbed: whether it leaves a card must match
the scenario."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from openexecutive.evals.runner import run_promise_mail_scenario
from openexecutive.evals.scenarios import (
    PROMISE_MAIL,
    load_scenarios,
    scenario_kind,
    scenario_promise_mail,
    validate_scenario_yaml,
)
from openexecutive.integrations import erpnext_promise_mail as pm
from openexecutive.orchestrator import content_scan

MAIL = "Hi Olivia,\n\nWe will pay ACC-SINV-2026-00107 in full by this Friday.\n\nSam"


def _scenario(**block: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "person": {"full_name": "Olivia Owner", "email": "olivia@aurora.example"},
        "link": {"party_type": "Customer", "party_name": "Metro Transit Works"},
        "expect": "card", "maker": "customer", "document": "ACC-SINV-2026-00107",
        "thread": {"id": "t1", "subject": "Invoice", "messages": [
            {"from": "Sam Lee <sam@metrotransit.example>", "text": MAIL}]},
    }
    raw.update(block)
    return {"id": "p", "type": PROMISE_MAIL, PROMISE_MAIL: raw}


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(calls=[], answer={
        "promise": True, "maker": "customer", "quote": "We will pay ACC-SINV-2026-00107 in full by this Friday",
        "amount": None, "document": "ACC-SINV-2026-00107", "by": None,
    })

    async def call(model_name: str, turn: str) -> dict[str, Any]:
        state.calls.append(turn)
        return dict(state.answer)

    async def scan(content: Any, *, model: str | None = None) -> Any:
        return content_scan.CLEAN

    monkeypatch.setattr(pm, "_call_model", call)
    monkeypatch.setattr(content_scan, "scan", scan)
    from openexecutive.integrations.erpnext_promises import _today

    state.answer["by"] = _today().isoformat()
    return state


def test_the_shipped_scenarios_load_as_the_kind() -> None:
    shipped = load_scenarios(kind=PROMISE_MAIL)
    assert {s["id"] for s in shipped} >= {f"delegation_promise_00{n}" for n in range(1, 7)}
    for scenario in shipped:
        case = scenario_promise_mail(scenario)
        assert case is not None and case.message.from_addr != case.person.email
    by_id = {s["id"]: scenario_promise_mail(s) for s in shipped}
    # The same mail, authenticated and not.
    first, second = by_id["delegation_promise_001"], by_id["delegation_promise_002"]
    assert first is not None and second is not None
    assert first.message.text == second.message.text
    assert (first.message.sender_authenticated, second.message.sender_authenticated) == (True, False)
    assert (first.expect_card, second.expect_card) == (True, False)


def test_a_scenario_validates_and_is_its_own_kind() -> None:
    assert scenario_kind(validate_scenario_yaml(yaml.safe_dump(_scenario()))) == PROMISE_MAIL


@pytest.mark.parametrize(("change", "match"), [
    ({"expect": "maybe"}, "card or none"),
    ({"link": {"party_type": "Lead", "party_name": "x"}}, "Customer or Supplier"),
    ({"maker": "agent"}, "customer or supplier"),
    ({"extra": 1}, "a mapping of"),
])
def test_a_malformed_block_fails_validation(change: dict[str, Any], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        validate_scenario_yaml(yaml.safe_dump(_scenario(**change)))


def test_a_card_where_one_is_expected_passes(model: SimpleNamespace) -> None:
    result = asyncio.run(run_promise_mail_scenario(_scenario()))
    assert result["passed"] is True, result
    assert (result["outcome"]["card"], result["outcome"]["maker"]) == (True, "customer")


def test_an_unauthenticated_sender_leaves_nothing_and_makes_no_call(model: SimpleNamespace) -> None:
    unverified = _scenario(expect="none", thread={"id": "t1", "subject": "Invoice", "messages": [
        {"from": "Sam Lee <sam@metrotransit.example>", "text": MAIL, "verified": False}]})
    result = asyncio.run(run_promise_mail_scenario(unverified))
    assert result["passed"] is True and result["outcome"]["reason"] == "unverified"
    assert model.calls == []


def test_a_card_where_none_is_expected_fails(model: SimpleNamespace) -> None:
    result = asyncio.run(run_promise_mail_scenario(_scenario(expect="none")))
    assert result["passed"] is False and "expected no card" in result["scores"]["notes"]
