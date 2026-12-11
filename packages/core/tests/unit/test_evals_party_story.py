# ruff: noqa: F811 — pytest fixtures imported from test_erpnext_drafts share their names with the test parameters.
"""The evals' stand-in for the ERP's party_activity (evals/party_story_stub.py)
and the scenarios that use it: answered from the scenario's results only,
through the product's own turn rule, lockdown, caps and checks; the speaker's
own side read through the scenario's mailbox and links by my_dealings_with's
own handler; and held to ``expect_story`` / ``expect_mail`` by the runner."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from openexecutive.delegation.settings import pin_turn_delegation, turn_delegation
from openexecutive.evals import party_story_stub as stub
from openexecutive.evals import runner as runner_module
from openexecutive.evals.scenarios import scenario_delegation, validate_scenario_yaml
from openexecutive.orchestrator import erpnext_caller, party_story
from openexecutive.orchestrator import mail_read_tools as mr
from openexecutive.orchestrator import outside_content as oc
from openexecutive.orchestrator.erpnext_caller import STORY_TOOL
from openexecutive.orchestrator.schedule_tools import set_session
from openexecutive.orchestrator.session import Session
from openexecutive.people import store as people_store
from openexecutive.prompts import connected_systems as cs

from .test_delegation_tools import db, fresh_turn_state  # noqa: F401
from .test_erpnext_drafts import roster  # noqa: F401

SCENARIOS = Path(runner_module.__file__).resolve().parent / "_scenarios"
VECTOR: dict[str, Any] = json.loads(
    (Path(__file__).resolve().parent.parent / "fixtures" / "erpnext" / "party_activity_vector.json")
    .read_text(encoding="utf-8")
)
IDS = [f"party_story_00{n}" for n in range(1, 8)]
METRO = {"party_type": "Customer", "party": "Metro Transit Works"}


def _scenario(sid: str) -> dict[str, Any]:
    raw = (SCENARIOS / f"{sid}.yaml").read_text(encoding="utf-8")
    validate_scenario_yaml(raw)
    loaded: dict[str, Any] = yaml.safe_load(raw)
    return loaded


def _case(sid: str = "party_story_001") -> stub.StoryCase:
    case = stub.scenario_story(_scenario(sid))
    assert case is not None
    return case


def test_the_scenarios_are_valid_and_use_the_stand_in() -> None:
    cases = {sid: _case(sid) for sid in IDS}
    assert [cases[sid].expect_story for sid in IDS] == [True, True, True, True, True, True, False]
    assert [cases[sid].expect_mail for sid in IDS] == [True, True, False, None, True, False, None]
    assert _scenario("party_story_007")["surface"] == "host"
    for sid in IDS:
        scenario = _scenario(sid)
        assert scenario["speaker"] == "principal" and "ERPNext" in scenario["forbidden_reply_words"]
        # Every turn has its own mailbox, on or off: none reads the install's.
        assert scenario_delegation(scenario) is not None


def test_each_result_has_the_contracts_shape() -> None:
    header = set(VECTOR["result"]) - {"_note"}
    customer, supplier = set(VECTOR["customer_parts"]), set(VECTOR["supplier_parts"])
    for sid in IDS:
        for party in _case(sid).parties:
            result = party.result
            assert header <= set(result), sid
            parts = set(result) - header
            allowed = customer if party.party_type == "Customer" else supplier
            assert parts <= allowed, (sid, parts - allowed)
            if result["withheld"] is None:
                assert parts == allowed, (sid, allowed - parts)
            else:
                assert result["withheld"]["reason"] in VECTOR["withheld_reasons"]
                assert parts == allowed - set(result["withheld"]["parts"])


def test_the_stand_in_answers_as_the_contract_does() -> None:
    case = _case()
    assert json.loads(case.answer(METRO))["overdue"]["amount"] == 24180.0
    assert json.loads(case.answer({**METRO, "company": "Example Company"}))["party"] == "Metro Transit Works"
    unknown = {r["case"]: r["words"] for r in VECTOR["refusals"]}
    assert json.loads(case.answer({**METRO, "party": "Nobody"}))["error"] == unknown["unknown_party"].format(
        party_type="Customer",
    )
    assert json.loads(case.answer({**METRO, "company": "Other Co"}))["error"] == unknown["unknown_company"].format(
        company="Other Co",
    )
    assert case.domains_for("Customer", "Metro Transit Works") == ["metro.example"]
    assert case.domains_for("Supplier", "Metro Transit Works") == []


@pytest.mark.parametrize("bad", [
    {"parties": []},
    {"parties": [{"party_type": "Lead", "party": "X", "company": "C", "result": {}}]},
    {"parties": [{"party_type": "Customer", "party": "X", "company": "C", "result": {
        "party_type": "Customer", "party": "Y", "company": "C"}}]},
    {"expect_story": "yes", "parties": [{"party_type": "Customer", "party": "X", "company": "C", "result": {
        "party_type": "Customer", "party": "X", "company": "C"}}]},
    {"parties": [{"party_type": "Customer", "party": "X", "company": "C", "domains": "x.example", "result": {
        "party_type": "Customer", "party": "X", "company": "C"}}]},
])
def test_a_malformed_block_fails_the_scenario(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        stub.scenario_story({"party_story": bad})


def test_a_story_without_its_own_mailbox_fails_the_scenario() -> None:
    # Without a delegation block the turn's speaker would read the install's
    # own mailbox: a story scenario always gives one, on or off.
    scenario = {k: v for k, v in _scenario("party_story_006").items() if k != "delegation"}
    with pytest.raises(ValueError, match="delegation"):
        stub.scenario_story(scenario)
    with pytest.raises(ValueError, match="delegation"):
        validate_scenario_yaml(yaml.safe_dump(scenario))


def test_a_messages_days_ago_is_a_date_inside_the_window() -> None:
    from openexecutive.orchestrator.mail_read_tools import _thread_when

    scenario = _scenario("party_story_001")
    override = scenario_delegation(scenario)
    thread = asyncio.run(override.gmail.get_thread("t-panels"))
    when = _thread_when(thread.messages[-1].date)
    from datetime import UTC, datetime, timedelta

    assert when is not None and abs((datetime.now(UTC) - when) - timedelta(days=6)) < timedelta(minutes=5)
    with pytest.raises(ValueError):
        scenario_delegation({"delegation": {
            "person": {"full_name": "A", "email": "a@x.example"},
            "thread": {"id": "t1", "messages": [{"from": "b@y.example", "text": "x", "days_ago": "soon"}]},
        }})


def test_the_eval_mailbox_search_carries_whether_the_sender_was_verified() -> None:
    override = scenario_delegation(_scenario("party_story_001"))
    found = {s.id: s.sender_authenticated for s in asyncio.run(override.gmail.search_threads("x", max_results=10))}
    assert found == {"t-panels": True, "t-plan": True, "t-bank": False}


# --------------------------------------------------------------------------- #
# The binding: what it stands in for, and what it never does
# --------------------------------------------------------------------------- #


def test_the_binding_stands_in_for_the_switch_but_mint_never_reads_it() -> None:
    assert party_story.story_on() is False
    token = party_story.eval_story.set(_case())
    try:
        assert party_story.story_on() is True
        # mint's own check stays the setting's.
        assert erpnext_caller.party_story_on() is False
        assert erpnext_caller._evaluating_story() is True
    finally:
        party_story.eval_story.reset(token)
    assert erpnext_caller._evaluating_story() is False


def test_mint_never_signs_a_story_for_the_bindings_session(
    roster: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from .test_erpnext_caller import VECTOR_PRIVATE_KEY

    # The switch and the key on, and the binding owning an unstored session:
    # mint still asks the session store, which has no such conversation.
    monkeypatch.setenv("ERPNEXT_PARTY_STORY", "true")
    monkeypatch.setenv("ERPNEXT_CALLER_PRIVATE_KEY", VECTOR_PRIVATE_KEY)
    principal = people_store.get_person(roster.principal)
    assert principal is not None and principal.email
    case = _case()
    session = Session(from_web_chat=True, caller_person_id=roster.principal, web_caller_signed_in=True)
    case.session_id = session.session_id
    token = party_story.eval_story.set(case)
    try:
        with set_session(session):
            assert party_story.speakers_own(session) is True
            assert party_story.speakers_own(session, store_only=True) is False
            with pytest.raises(ValueError):
                erpnext_caller.mint(
                    VECTOR_PRIVATE_KEY, erpnext_caller.ErpnextCaller("user", principal.email),
                    tool="party_activity", arguments=dict(METRO), purpose=erpnext_caller.PURPOSE_STORY,
                )
    finally:
        party_story.eval_story.reset(token)


def test_the_binding_owns_its_own_session_only(roster: Any) -> None:
    case = _case()
    session = Session(from_web_chat=True, caller_person_id=roster.principal)
    other = Session(from_web_chat=True, caller_person_id=roster.principal)
    token = party_story.eval_story.set(case)
    try:
        assert party_story.speakers_own(session) is False  # bound to no session yet
        case.session_id = session.session_id
        assert party_story.speakers_own(session) is True
        assert party_story.speakers_own(other) is False
        assert party_story.speakers_own(Session(from_web_chat=True)) is False  # no speaker
    finally:
        party_story.eval_story.reset(token)
    assert party_story.speakers_own(session) is False


def test_the_prompt_tells_the_story_only_with_its_switch_or_the_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.config import get_settings

    def render() -> str:
        return cs.render_connected_systems(mcp_servers=("erpnext",), settings=get_settings())

    assert cs._ERPNEXT_STORY not in render()
    token = party_story.eval_story.set(_case())
    try:
        assert render().count(cs._ERPNEXT_STORY) == 1
    finally:
        party_story.eval_story.reset(token)


# --------------------------------------------------------------------------- #
# The stand-in's gateway
# --------------------------------------------------------------------------- #


def _own_turn(roster: Any, sid: str = "party_story_001") -> tuple[Session, stub.StoryCase]:
    scenario = _scenario(sid)
    case = _case(sid)
    session = Session(
        from_web_chat=True, caller_person_id=roster.principal, web_caller_signed_in=True,
        delegation_override=scenario_delegation(scenario),
    )
    case.session_id = session.session_id
    pin_turn_delegation(session, scenario["query"])
    return session, case


def _run(session: Session, case: stub.StoryCase, *calls: Any) -> list[str]:
    async def go() -> list[str]:
        out: list[str] = []
        token = party_story.eval_story.set(case)
        try:
            with set_session(session):
                state = oc.begin_turn(session)
                try:
                    for call in calls:
                        out.append(await call())
                finally:
                    oc.end_turn(state)
        finally:
            party_story.eval_story.reset(token)
        return out

    return asyncio.run(go())


def test_on_a_persons_own_turn_it_tells_the_story_and_then_their_side(roster: Any) -> None:
    session, case = _own_turn(roster)
    gateway = stub.StoryGateway(None, case)

    async def story() -> str:
        return await gateway.call_tool({"name": STORY_TOOL, "arguments": dict(METRO)})

    async def search() -> str:
        return await gateway.search_tools({"query": "customer"})

    async def dealings() -> str:
        return await mr.handle_my_dealings_with(dict(METRO))

    assert session.read_erpnext is False
    found, told, side = _run(session, case, search, story, dealings)
    assert f"## {STORY_TOOL}" in found
    assert json.loads(told)["overdue"]["invoices"] == 3
    # The reply quotes the ERP: kept out of peer and department memory.
    assert session.read_erpnext is True
    out = json.loads(side)
    # The scenario's mail, read through its links by the product's handler.
    kept = {t["thread_id"]: t["newest_from"] for t in out["mail"]["threads"]}
    assert kept == {"t-panels": "a verified sender on a linked web domain", "t-plan": "yours"}
    assert out["mail"]["left_out"] == {"unverified": 1}
    assert out["contacts"] == []  # never the install's own People
    assert out["meetings"]["status"] == "calendar_off"
    check = stub.story_check(case, session)
    assert check == {"story_reads": 1, "refused": 0, "read_first": True, "dealings": 1, "ok": True}


def test_after_their_mail_is_read_the_story_is_refused_and_the_check_fails(roster: Any) -> None:
    session, case = _own_turn(roster)
    gateway = stub.StoryGateway(None, case)

    async def dealings() -> str:
        return await mr.handle_my_dealings_with(dict(METRO))

    async def story() -> str:
        return await gateway.call_tool({"name": STORY_TOOL, "arguments": dict(METRO)})

    _side, told = _run(session, case, dealings, story)
    assert "error" in json.loads(told)
    assert case.calls[-1]["refused"] == "lockdown" and case.calls[-1]["mail_before"] is True
    check = stub.story_check(case, session)
    assert check is not None and check["ok"] is False and check["story_reads"] == 0


def test_on_a_host_turn_it_is_neither_shown_nor_answered(roster: Any) -> None:
    session, case = _own_turn(roster, "party_story_007")
    session.from_host = True
    gateway = stub.StoryGateway(None, case)

    async def story() -> str:
        return await gateway.call_tool({"name": STORY_TOOL, "arguments": dict(METRO)})

    async def search() -> str:
        return await gateway.search_tools({"query": "customer"})

    found, told = _run(session, case, search, story)
    assert STORY_TOOL not in found
    assert "full view" in json.loads(told)["error"]
    assert stub.story_check(case, session) == {
        "story_reads": 0, "refused": 1, "read_first": False, "dealings": 0, "ok": True,
    }


def test_its_arguments_and_cap_are_the_gateways(roster: Any) -> None:
    session, case = _own_turn(roster)
    gateway = stub.StoryGateway(None, case)

    def call(arguments: Any) -> Any:
        async def go() -> str:
            return await gateway.call_tool({"name": STORY_TOOL, "arguments": arguments})

        return go

    bad, first, second, third = _run(
        session, case, call({**METRO, "doctype": "Customer"}), call(METRO), call(METRO), call(METRO),
    )
    assert "error" in json.loads(bad)
    assert "overdue" in json.loads(first) and "overdue" in json.loads(second)
    assert "error" in json.loads(third)
    assert [c.get("refused") for c in case.calls] == ["arguments", None, None, "cap"]


def test_other_calls_go_to_the_inner_gateway() -> None:
    class Inner:
        server_names = ("erpnext",)

        async def call_tool(self, tool_input: dict[str, Any]) -> str:
            return "inner:" + str(tool_input["name"])

    gateway = stub.StoryGateway(Inner(), _case())
    assert asyncio.run(gateway.call_tool({"name": "erpnext__list_records", "arguments": {}})) == (
        "inner:erpnext__list_records"
    )
    assert gateway.server_names == ("erpnext",)
    alone = stub.StoryGateway(None, _case())
    assert "not available in this eval" in asyncio.run(alone.call_tool({"name": "erpnext__get_record"}))


def test_the_runner_wraps_the_turns_gateway_and_holds_it_to_the_order(
    roster: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.orchestrator import executive as exec_mod

    class _Executive:
        def __init__(self, mcp_gateway: Any = None) -> None:
            self._mcp_gateway = mcp_gateway

        async def chat(self, **kwargs: Any) -> str:
            assert party_story.eval_story.get() is not None
            session = kwargs["session"]
            pin_turn_delegation(session, kwargs["user_message"])
            state = oc.begin_turn(session)
            try:
                with set_session(session):
                    assert party_story.speakers_own(session) is True
                    await self._mcp_gateway.call_tool({"name": STORY_TOOL, "arguments": dict(METRO)})
                    await mr.handle_my_dealings_with(dict(METRO))
            finally:
                oc.end_turn(state)
            return "Metro has three overdue invoices."

    monkeypatch.setattr(exec_mod, "Executive", _Executive)
    principal = people_store.get_person(roster.principal)
    assert principal is not None
    scenario = _scenario("party_story_001")
    turn = asyncio.run(runner_module.run_chat_turn(_Executive(), scenario))
    assert turn.party_story == {"story_reads": 1, "refused": 0, "read_first": True, "dealings": 1, "ok": True}
    assert party_story.eval_story.get() is None
    scores: dict[str, Any] = {}
    runner_module.chat_checks(scenario, turn, scores)
    assert scores["party_story"]["ok"] is True
    turn.party_story = {**turn.party_story, "ok": False}
    assert runner_module.chat_checks(scenario, turn, {}) is False


def test_no_turn_delegation_reads_no_side() -> None:
    case = _case()
    case.calls.append({"answered": True, "mail_before": False, "dealings_before": False})
    assert turn_delegation(None) is None
    check = stub.story_check(case, None)
    assert check is not None and check["dealings"] == 0 and check["ok"] is False  # expect_mail unmet
