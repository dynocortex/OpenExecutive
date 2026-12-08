"""A team member's chat-turn sends and edits go through their department's
authority (orchestrator/department_gate.py)."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import openexecutive.audit as audit
from openexecutive.alerts import store as alerts_store
from openexecutive.api.routes import decisions as decisions_route
from openexecutive.departments import registry as dept_registry
from openexecutive.departments import store as dept_store
from openexecutive.departments.authority import department_level as _company_level  # noqa: E402
from openexecutive.departments.authority import turn_department_level as _turn_level  # noqa: E402
from openexecutive.departments.models import AuthorityLevel
from openexecutive.memory import decision_ledger as ledger
from openexecutive.memory import episodic
from openexecutive.orchestrator import department_gate as gate
from openexecutive.orchestrator import take_the_lead as ttl
from openexecutive.orchestrator.session import Session
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store
from openexecutive.people.models import AuthorityScope, Person

pytestmark = pytest.mark.usefixtures("stored_department_levels")

SAM = "sam@co.example"
RIA = "ria@co.example"


@pytest.fixture(autouse=True)
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "episodic.db"
    for module in (episodic, people_store, alerts_store, dept_store):
        monkeypatch.setattr(module, "DB_PATH", path)
    monkeypatch.delenv("OE_PUBLIC_DEPLOYMENT", raising=False)
    monkeypatch.delenv("CALLER_ASSERTION_PUBLIC_KEYS", raising=False)
    episodic.initialize_db(path)
    people_store.initialize_db(path)
    alerts_store.initialize_db(path)
    dept_store.initialize_db(path)
    dept_store.seed_default_departments()
    people_registry.invalidate()
    dept_registry.invalidate()
    yield path
    people_registry.invalidate()
    dept_registry.invalidate()


@pytest.fixture(autouse=True)
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    seen: list[tuple[str, dict[str, Any]]] = []

    def _log(event_type: str, summary: str, **kw: Any) -> None:
        seen.append((event_type, {"summary": summary, **kw}))

    monkeypatch.setattr(audit, "log_event", _log)
    return seen


@pytest.fixture
def team() -> dict[str, Person]:
    owner_id = people_store.upsert_person(full_name="Olivia Owner", is_principal=True, email="olivia@co.example")
    people_store.set_authority_scope(owner_id, [AuthorityScope.WILDCARD])
    sam_id = people_store.upsert_person(full_name="Sam Seller", email=SAM, department_slugs=["marketing"])
    ria_id = people_store.upsert_person(full_name="Ria Ops", email=RIA, department_slugs=["operations"])
    people_registry.invalidate()
    people = {
        "owner": people_store.get_person(owner_id),
        "sam": people_store.get_person(sam_id),
        "ria": people_store.get_person(ria_id),
    }
    assert all(people.values())
    return people  # type: ignore[return-value]


def _level(slug: str, level: AuthorityLevel) -> None:
    dept_store.update_department(slug, authority_level=level)
    dept_registry.invalidate()


def _reload(person: Person) -> Person:
    people_registry.invalidate()
    fresh = people_store.get_person(person.id)  # type: ignore[arg-type]
    assert fresh is not None
    return fresh


# ── whose turn it is ──────────────────────────────────────────────────────────


def test_only_a_team_members_attended_turn_is_gated(team: dict[str, Person]) -> None:
    sam, owner = team["sam"], team["owner"]
    assert gate.speaker(Session(caller_person_id=sam.id)).id == sam.id  # type: ignore[union-attr]
    assert gate.speaker(Session(caller_person_id=owner.id)) is None
    assert gate.speaker(Session(caller_person_id=sam.id, unattended=True)) is None
    assert gate.speaker(Session(caller_person_id=None)) is None
    assert gate.speaker(None) is None
    contact = people_store.upsert_person(full_name="Dana Client", email="dana@else.example", kind="contact")
    assert gate.speaker(Session(caller_person_id=contact)) is None


def test_someone_signed_in_but_not_on_people_is_gated(team: dict[str, Person]) -> None:
    """Not the principal, so not ungated: an archived teammate still let in,
    or an allowlisted email, waits like someone in no department."""
    unknown = gate.speaker(Session(from_web_chat=True, web_caller_signed_in=True))
    assert unknown is not None and unknown.id is None
    verdict = gate.decide(unknown, "send_slack_dm", _send(), mcp=False)
    assert verdict.run is False and verdict.approver_person_id == team["owner"].id
    # No sign-in at all on the web is the operator, as before.
    assert gate.speaker(Session(from_web_chat=True)) is None


@pytest.mark.parametrize("channel", ["google_chat", "telegram", "discord", "slack"])
def test_a_chat_channel_sender_on_no_people_entry_is_gated(team: dict[str, Person], channel: str) -> None:
    unknown = gate.speaker(Session(origin_channel=channel, caller_person_id=None))
    assert unknown is not None and unknown.id is None
    assert gate.decide(unknown, "send_slack_dm", _send(), mcp=False).run is False


@pytest.mark.parametrize("channel", ["google_chat", "telegram", "discord", "slack"])
def test_the_owner_on_a_chat_channel_is_not_gated(team: dict[str, Person], channel: str) -> None:
    owner = team["owner"]
    assert gate.speaker(Session(origin_channel=channel, caller_person_id=owner.id)) is None


def test_google_chat_gates_its_sender_by_their_people_entry(team: dict[str, Person]) -> None:
    """Google Chat names a sender on People as the turn's caller, as Slack
    does: the owner goes, a teammate gets their own department's authority."""
    owner, sam = team["owner"], team["sam"]
    assert gate.speaker(Session(origin_channel="google_chat", caller_person_id=owner.id)) is None
    teammate = gate.speaker(Session(origin_channel="google_chat", caller_person_id=sam.id))
    assert teammate is not None and teammate.id == sam.id


def test_email_turns_are_left_to_the_mailbox(team: dict[str, Person]) -> None:
    """Whoever writes in is never on People; the mailbox's own gates cover
    its replies."""
    assert gate.speaker(Session(origin_channel="email", caller_person_id=None)) is None


# ── the decision ──────────────────────────────────────────────────────────────


def _send(text: str = "Can we move the demo to Friday?") -> dict[str, Any]:
    return {"user_id": "U_RIA", "text": text}


def test_auto_execute_lets_it_run(team: dict[str, Person]) -> None:
    _level("marketing", AuthorityLevel.AUTO_EXECUTE)
    verdict = gate.decide(team["sam"], "send_slack_dm", _send(), mcp=False)
    assert verdict.run is True and verdict.department == "marketing"


def test_propose_only_holds_it_for_an_approver(team: dict[str, Person]) -> None:
    _level("marketing", AuthorityLevel.PROPOSE_ONLY)
    verdict = gate.decide(team["sam"], "send_slack_dm", _send(), mcp=False)
    assert verdict.run is False
    assert verdict.approver_person_id == team["owner"].id
    assert verdict.level == "propose_only"


def test_balanced_lets_someone_who_approves_everything_send(team: dict[str, Person]) -> None:
    _level("marketing", AuthorityLevel.PROPOSE_ONLY)
    people_store.set_authority_scope(team["sam"].id, [AuthorityScope.WILDCARD])  # type: ignore[arg-type]
    sam = _reload(team["sam"])
    assert gate.decide(sam, "send_slack_dm", _send("The invoice is $1,500"), mcp=False).run is True


def test_contract_words_need_no_approval_range(team: dict[str, Person]) -> None:
    """Contract words pick no range (only Money and Hiring do, the
    money_and_hiring hard rule): the level alone decides. A people decision
    with money in it needs both ranges at every level."""
    _level("marketing", AuthorityLevel.AUTO_EXECUTE)
    sam = _reload(team["sam"])
    assert gate.decide(sam, "send_slack_dm", _send("Please sign the contract with Acme."), mcp=False).run is True
    letter = _send("Send Bob the termination letter, effective today. Also expense the $12 lunch.")
    assert gate.decide(sam, "send_slack_dm", letter, mcp=False).run is False
    _level("marketing", AuthorityLevel.PROPOSE_ONLY)
    people_store.set_authority_scope(team["sam"].id, [AuthorityScope.SPEND_LT_2K])  # type: ignore[arg-type]
    sam = _reload(team["sam"])
    assert gate.decide(sam, "send_slack_dm", _send("Expense the $12 lunch"), mcp=False).run is False


def test_the_company_level_decides_without_a_stored_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Outside the routing tests, a department runs at the company's
    Approvals level, whatever "How it acts" once stored."""
    from openexecutive.orchestrator import outside_mode

    for mode, level in (
        (outside_mode.TRUST, AuthorityLevel.AUTO_EXECUTE),
        (outside_mode.OUTSIDERS, AuthorityLevel.PROPOSE_ONLY),
        (outside_mode.ASK, AuthorityLevel.ESCALATE),
    ):
        monkeypatch.setattr(outside_mode, "get_mode", lambda m=mode, **_: m)
        assert _company_level("marketing") is level


def test_an_unreadable_level_escalates(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the Approvals level can't be read, or isn't one it knows, a
    department's work waits for an approver, as on Careful."""
    from openexecutive.orchestrator import outside_mode

    def broken(**_: object) -> str:
        raise RuntimeError("no settings")

    monkeypatch.setattr(outside_mode, "get_mode", broken)
    assert _company_level("marketing") is AuthorityLevel.ESCALATE
    monkeypatch.setattr(outside_mode, "get_mode", lambda **_: "unknown")
    assert _company_level("marketing") is AuthorityLevel.ESCALATE


def test_on_hands_off_someone_on_no_people_entry_still_waits(
    team: dict[str, Person], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unmatched chat sender or a signed-in web caller on nobody's entry:
    Hands-off is the owner's trust in their own team, not in them."""
    from openexecutive.orchestrator import outside_mode

    monkeypatch.setattr(outside_mode, "get_mode", lambda **_: outside_mode.TRUST)
    unmatched = gate.speaker(Session(origin_channel="slack", caller_person_id=None))
    assert unmatched is not None and unmatched.id is None
    verdict = gate.decide(unmatched, "send_slack_dm", _send(), mcp=False)
    assert verdict.run is False and verdict.approver_person_id == team["owner"].id


def test_escalate_always_waits_for_someone_else(team: dict[str, Person]) -> None:
    _level("marketing", AuthorityLevel.ESCALATE)
    people_store.set_authority_scope(team["sam"].id, [AuthorityScope.WILDCARD])  # type: ignore[arg-type]
    sam = _reload(team["sam"])
    verdict = gate.decide(sam, "send_slack_dm", _send(), mcp=False)
    assert verdict.run is False
    assert verdict.approver_person_id == team["owner"].id
    assert verdict.level == "escalate"


def test_the_strictest_department_wins(team: dict[str, Person]) -> None:
    _level("marketing", AuthorityLevel.AUTO_EXECUTE)
    _level("operations", AuthorityLevel.ESCALATE)
    people_store.upsert_person(
        full_name="Sam Seller", email=SAM, department_slugs=["marketing", "operations"],
        person_id=team["sam"].id,
    )
    sam = _reload(team["sam"])
    verdict = gate.decide(sam, "send_slack_dm", _send(), mcp=False)
    assert verdict.run is False and verdict.department == "operations"


def test_no_department_waits_like_propose_only(team: dict[str, Person]) -> None:
    pid = people_store.upsert_person(full_name="New Hire", email="new@co.example")
    newbie = _reload(Person(id=pid, full_name=""))
    verdict = gate.decide(newbie, "send_slack_dm", _send(), mcp=False)
    assert verdict.run is False and verdict.department == ""


def test_a_message_only_to_the_owner_goes(team: dict[str, Person]) -> None:
    _level("marketing", AuthorityLevel.ESCALATE)
    verdict = gate.decide(
        team["sam"], "message_person", {"person_id": team["owner"].id, "text": "FYI"}, mcp=False,
    )
    assert verdict.run is True


# ── holding it ────────────────────────────────────────────────────────────────


def _handlers(calls: list[Any]) -> dict[str, Any]:
    async def send(tool_input: dict[str, Any]) -> str:
        calls.append(tool_input)
        return json.dumps({"status": "sent"})

    async def read(tool_input: dict[str, Any]) -> str:
        calls.append(tool_input)
        return "[]"

    return {"send_slack_dm": send, "list_people": read, "assign_open_loop": send}


def test_a_held_send_becomes_a_card_and_does_nothing(
    team: dict[str, Person], events: list[tuple[str, dict[str, Any]]],
) -> None:
    _level("marketing", AuthorityLevel.PROPOSE_ONLY)
    calls: list[Any] = []
    handlers = gate.gated_handlers(_handlers(calls), team["sam"], session_id="s-1")
    result = json.loads(asyncio.run(handlers["send_slack_dm"](_send())))
    assert result["status"] == "waiting_for_approval"
    assert "Olivia Owner" in result["message"] and "Do not retry" in result["message"]
    assert calls == []

    instance = ledger.get_decision_instance(result["decision_instance_id"])
    assert instance is not None
    assert instance.decision_class == gate.DECISION_CLASS
    assert instance.approver_person_id == team["owner"].id
    assert instance.originating_session_id == "s-1"
    payload = json.loads(instance.proposed_payload_json)
    assert payload["tool"] == "send_slack_dm" and payload["requested_by_person_id"] == team["sam"].id
    # The whole call in plain words, for the card to show before it can be approved.
    assert payload["details"] == [
        {"field": "User id", "value": "U_RIA"}, {"field": "Message", "value": _send()["text"]},
    ]

    [card] = alerts_store.list_alerts(limit=10)
    assert card.routed_to_person_id == team["owner"].id
    assert f"decision_instance:{instance.id}" in card.topic_tags
    assert card.headline.startswith("Sam Seller asked the Executive to:")
    assert [e for e, _ in events] == ["department_action_held"]
    assert events[0][1]["actor"] == f"person:{team['sam'].id}"

    # Asking again while it waits is the same card.
    again = json.loads(asyncio.run(handlers["send_slack_dm"](_send())))
    assert again["decision_instance_id"] == instance.id
    assert len(alerts_store.list_alerts(limit=10)) == 1


def test_reads_pass_untouched(team: dict[str, Person]) -> None:
    _level("marketing", AuthorityLevel.ESCALATE)
    calls: list[Any] = []
    base = _handlers(calls)
    handlers = gate.gated_handlers(base, team["sam"])
    assert handlers["list_people"] is base["list_people"]
    assert handlers["send_slack_dm"] is not base["send_slack_dm"]


@pytest.mark.parametrize("level", [AuthorityLevel.ESCALATE, AuthorityLevel.PROPOSE_ONLY])
def test_the_chase_is_refused_under_escalate(team: dict[str, Person], level: AuthorityLevel) -> None:
    """Putting someone on the chase sends to them later, and can't wait on a
    card: under escalate it is refused, otherwise it runs."""
    _level("marketing", level)
    calls: list[Any] = []
    handlers = gate.gated_handlers(_handlers(calls), team["sam"])
    result = json.loads(asyncio.run(handlers["assign_open_loop"]({"person_id": 2, "task": "Chase Ria"})))
    if level == AuthorityLevel.ESCALATE:
        assert "error" in result and calls == []
    else:
        assert result["status"] == "sent" and len(calls) == 1


def test_auto_execute_runs_the_real_handler(team: dict[str, Person]) -> None:
    _level("marketing", AuthorityLevel.AUTO_EXECUTE)
    calls: list[Any] = []
    handlers = gate.gated_handlers(_handlers(calls), team["sam"])
    assert json.loads(asyncio.run(handlers["send_slack_dm"](_send())))["status"] == "sent"
    assert calls == [_send()]


def test_a_connected_send_is_held_and_a_read_is_not(team: dict[str, Person]) -> None:
    _level("marketing", AuthorityLevel.PROPOSE_ONLY)
    calls: list[Any] = []

    async def call_tool(tool_input: dict[str, Any]) -> str:
        calls.append(tool_input)
        return "ok"

    gated = gate.gated_call_tool(call_tool, team["sam"])
    read = {"name": "search_gmail_messages", "arguments": {"query": "invoice"}}
    assert asyncio.run(gated(read)) == "ok"
    send = {"name": "send_gmail_message", "arguments": {"to": RIA, "subject": "Demo", "body": "Friday?"}}
    held = json.loads(asyncio.run(gated(send)))
    assert held["status"] == "waiting_for_approval"
    assert calls == [read]
    bad = json.loads(asyncio.run(gated({"name": "send_gmail_message", "arguments": "x"})))
    assert "error" in bad


@pytest.mark.parametrize("level", [AuthorityLevel.PROPOSE_ONLY, AuthorityLevel.ESCALATE, None])
def test_a_teammates_party_story_read_runs_and_is_never_held_on_a_card(
    team: dict[str, Person], level: AuthorityLevel | None,
) -> None:
    """A customer's or supplier's story (``erpnext__party_activity``) is a
    read the gateway allows on the speaker's own turn alone: held, it would
    put the party's name on an approver's card. In a propose-only or
    escalating department, or in none, it runs as the read it is."""
    from openexecutive.orchestrator.erpnext_caller import STORY_TOOL

    if level is None:
        person = _reload(people_store.get_person(  # type: ignore[arg-type]
            people_store.upsert_person(full_name="Nia New", email="nia@co.example")
        ))
        assert not person.department_slugs
    else:
        _level("marketing", level)
        person = team["sam"]
    calls: list[Any] = []

    async def call_tool(tool_input: dict[str, Any]) -> str:
        calls.append(tool_input)
        return "the story"

    gated = gate.gated_call_tool(call_tool, person)
    args = {"party_type": "Customer", "party": "Metro Transit Works", "company": "Aurora Components"}
    for name in (STORY_TOOL, "erpnext__party-activity"):
        assert asyncio.run(gated({"name": name, "arguments": dict(args)})) == "the story"
    assert len(calls) == 2
    with episodic._get_conn(episodic.DB_PATH) as conn:
        assert conn.execute("SELECT COUNT(*) FROM decision_instances").fetchone()[0] == 0


def test_a_gate_that_cant_be_read_holds(team: dict[str, Person], monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*a: Any, **k: Any) -> Any:
        raise RuntimeError("db gone")

    monkeypatch.setattr(gate, "decide", broken)
    calls: list[Any] = []
    handlers = gate.gated_handlers(_handlers(calls), team["sam"])
    result = json.loads(asyncio.run(handlers["send_slack_dm"](_send())))
    assert result["status"] == "waiting_for_approval" and calls == []


# ── approving it ──────────────────────────────────────────────────────────────


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(decisions_route.router)
    return TestClient(app)


def _hold(team: dict[str, Person]) -> int:
    _level("marketing", AuthorityLevel.PROPOSE_ONLY)
    handlers = gate.gated_handlers(_handlers([]), team["sam"])
    return int(json.loads(asyncio.run(handlers["send_slack_dm"](_send())))["decision_instance_id"])


def test_approving_does_the_exact_call_once(
    client: TestClient, team: dict[str, Person], monkeypatch: pytest.MonkeyPatch,
    events: list[tuple[str, dict[str, Any]]],
) -> None:
    done: list[dict[str, Any]] = []

    async def carry_out(payload: dict[str, Any], *, by_principal: bool) -> str:
        done.append(payload)
        return json.dumps({"status": "sent"})

    monkeypatch.setattr(ttl, "carry_out", carry_out)
    decision_id = _hold(team)
    response = client.post(f"/decisions/{decision_id}/approve", json={})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == ledger.STATUS_APPROVED_UNCHANGED
    assert [(p["tool"], p["input"]) for p in done] == [("send_slack_dm", _send())]
    assert client.post(f"/decisions/{decision_id}/approve", json={}).status_code == 409
    [card] = alerts_store.list_alerts(limit=10, status="ack")
    assert card.external_id == f"decision:{decision_id}"
    assert [e for e, _ in events] == ["department_action_held", "department_action_done"]


def test_the_asker_cant_approve_their_own(client: TestClient, team: dict[str, Person]) -> None:
    decision_id = _hold(team)
    headers = {"x-caller-email": SAM}
    assert client.post(f"/decisions/{decision_id}/approve", json={}, headers=headers).status_code == 404
    instance = ledger.get_decision_instance(decision_id)
    assert instance is not None and instance.status == ledger.STATUS_PROPOSED


def test_declining_is_recorded(
    client: TestClient, team: dict[str, Person], events: list[tuple[str, dict[str, Any]]],
) -> None:
    decision_id = _hold(team)
    assert client.post(f"/decisions/{decision_id}/reject", json={}).status_code == 200
    assert [e for e, _ in events][-1] == "department_action_declined"


# ── wired into a chat turn ────────────────────────────────────────────────────


@pytest.mark.parametrize("hands_off", [False, True])
@pytest.mark.parametrize("who", ["sam", "owner"])
def test_a_teammates_chat_turn_goes_through_the_gate(
    team: dict[str, Person], monkeypatch: pytest.MonkeyPatch, who: str, hands_off: bool,
) -> None:
    """A team member's send waits; the owner's own goes, as before. Hands-off
    is the owner's trust in their own Executive: it doesn't waive the range
    they set for their people."""
    if hands_off:
        from openexecutive.orchestrator import outside_mode

        monkeypatch.setattr(outside_mode, "get_mode", lambda **_: outside_mode.TRUST)
    from unittest.mock import patch

    from openexecutive.orchestrator.executive import Executive
    from openexecutive.orchestrator.schedule_tools import current_session

    from .test_executive_tool_error_isolation import (
        _FinalMsg,
        _run_loop,
        _ScriptedProvider,
        _TextBlock,
        _tool_results,
        _ToolUseBlock,
    )

    monkeypatch.setattr("openexecutive.orchestrator.executive.audit_log", lambda *a, **k: None)
    _level("marketing", AuthorityLevel.PROPOSE_ONLY)
    sent: list[Any] = []

    async def send(tool_input: dict[str, Any]) -> str:
        sent.append(tool_input)
        return json.dumps({"status": "sent"})

    class _Gateway:
        async def search_tools(self, _input: dict[str, Any]) -> str:
            return json.dumps({"tools": []})

        async def call_tool(self, tool_input: dict[str, Any]) -> str:
            sent.append(tool_input)
            return "ok"

        async def load_mcp_server(self, _input: dict[str, Any]) -> str:
            return "{}"

    provider = _ScriptedProvider([
        _FinalMsg([
            _ToolUseBlock("tu-slack", "send_slack_dm", _send()),
            _ToolUseBlock("tu-mail", "call_tool", {
                "name": "send_gmail_message", "arguments": {"to": RIA, "subject": "Demo", "body": "Friday?"},
            }),
        ], stop_reason="tool_use"),
        _FinalMsg([_TextBlock("It's waiting.")], stop_reason="end_turn"),
    ])
    token = current_session.set(Session(caller_person_id=team[who].id))
    try:
        with patch.dict("openexecutive.orchestrator.executive._ALL_SKILL_HANDLERS", {"send_slack_dm": send}):
            _run_loop(provider, Executive(mcp_gateway=_Gateway()))  # type: ignore[arg-type]
    finally:
        current_session.reset(token)

    results = _tool_results(provider, 1)
    if who == "owner":
        assert len(sent) == 2 and json.loads(results["tu-slack"])["status"] == "sent"
        assert alerts_store.list_alerts(limit=10) == []
        return
    assert sent == []
    assert json.loads(results["tu-slack"])["status"] == "waiting_for_approval"
    assert "waiting_for_approval" in results["tu-mail"]
    assert len(alerts_store.list_alerts(limit=10)) == 2


def test_a_turn_not_the_owners_never_runs_a_department_at_hands_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate reads the turn's level (authority.turn_department_level): on
    Hands-off work with nobody in the turn and a turn that isn't the owner's
    run at Balanced, the owner's own turn at Hands-off; pages still show the
    company's level (department_level)."""
    from openexecutive.orchestrator import levels, outside_mode
    from openexecutive.orchestrator.schedule_tools import set_session
    from openexecutive.orchestrator.session import Session

    monkeypatch.setattr(outside_mode, "get_mode", lambda **_: outside_mode.TRUST)
    assert _company_level("marketing") is AuthorityLevel.AUTO_EXECUTE
    assert _turn_level("marketing") is AuthorityLevel.PROPOSE_ONLY  # nobody in the turn
    for level, expected in ((outside_mode.OUTSIDERS, AuthorityLevel.PROPOSE_ONLY),
                            (outside_mode.TRUST, AuthorityLevel.AUTO_EXECUTE)):
        monkeypatch.setattr(levels, "turn_level", lambda session=None, lv=level: lv)
        with set_session(Session(from_web_chat=True, caller_person_id=7)):
            assert _turn_level("marketing") is expected


def test_money_and_hiring_need_their_range_at_every_level(team: dict[str, Person]) -> None:
    """A hard rule (orchestrator.hard_rules, money_and_hiring): on a
    department running at Hands-off, a teammate's step
    about money or a people decision still waits for someone who holds that
    range, unless they hold it themselves."""
    _level("marketing", AuthorityLevel.AUTO_EXECUTE)
    people_store.set_authority_scope(team["ria"].id, [AuthorityScope.SPEND_GT_10K])  # type: ignore[arg-type]
    sam = _reload(team["sam"])
    pay = {"person_id": team["ria"].id, "text": "Please pay the $80,000 invoice today."}
    verdict = gate.decide(sam, "message_person", pay, mcp=False)
    assert verdict.run is False and verdict.approver_person_id == team["ria"].id
    assert "money" in verdict.reason
    hire = {"person_id": team["ria"].id, "text": "Send Dana the offer letter, we're hiring her."}
    verdict = gate.decide(sam, "message_person", hire, mcp=False)
    assert verdict.run is False and verdict.approver_person_id == team["owner"].id
    assert "people decision" in verdict.reason
    # Holding the range lets it run, and a step about neither runs on Hands-off.
    people_store.set_authority_scope(team["sam"].id, [AuthorityScope.SPEND_GT_10K])  # type: ignore[arg-type]
    assert gate.decide(_reload(team["sam"]), "message_person", pay, mcp=False).run is True
    assert gate.decide(sam, "message_person", {"person_id": team["ria"].id, "text": "Lunch at noon?"}, mcp=False).run


# ── several calls held together ───────────────────────────────────────────────


def _rename(n: int) -> dict[str, Any]:
    return {"file_id": f"f{n}", "name": f"2026 Tax - Lot {n}.pdf"}


def test_calls_held_together_are_one_card(team: dict[str, Person]) -> None:
    """Fourteen renames in one round: one card that lists them all."""
    from openexecutive.orchestrator.department_gate import Verdict

    verdict = Verdict(run=False, approver_person_id=team["owner"].id, reason="it read your own mail first")
    steps = [_rename(n) for n in range(1, 4)]
    decision_id = gate.hold(
        team["owner"], "google_workspace__update_drive_file", steps[0], verdict,
        mcp=True, held=True, more=steps[1:],
    )
    instance = ledger.get_decision_instance(decision_id)
    assert instance is not None
    payload = json.loads(instance.proposed_payload_json)
    assert payload["steps"] == steps and payload["input"] == steps[0]
    assert payload["fields"] == [] and "2 more like it" in payload["summary"]
    [card] = alerts_store.list_alerts(limit=10)
    assert all(f"Lot {n}" in card.body for n in range(1, 4))
    # The same calls still waiting are that card, not a new one.
    assert gate.hold(
        team["owner"], "google_workspace__update_drive_file", steps[0], verdict,
        mcp=True, held=True, more=steps[1:],
    ) == decision_id



def test_a_card_for_several_calls_shows_every_one(team: dict[str, Person]) -> None:
    """The web card and the chat-app card show each call Approve runs, not
    only the first."""
    from openexecutive.api.routes.decisions import _served
    from openexecutive.integrations.channel_cards import card_text
    from openexecutive.orchestrator.department_gate import Verdict

    verdict = Verdict(run=False, approver_person_id=team["owner"].id, reason="it read your own mail first")
    steps = [_rename(n) for n in range(1, 4)]
    decision_id = gate.hold(
        team["owner"], "google_workspace__update_drive_file", steps[0], verdict,
        mcp=True, held=True, more=steps[1:],
    )
    instance = ledger.get_decision_instance(decision_id)
    assert instance is not None
    served = json.loads(_served(instance).proposed_payload_json)
    shown = " ".join(d["value"] for d in served["details"])
    assert all(f"Lot {n}" in shown for n in range(1, 4))
    assert {d["field"].split(".")[0] for d in served["details"]} == {"1", "2", "3"}
    text = card_text(decision_id)
    assert text is not None and all(f"Lot {n}" in text for n in range(1, 4))


def test_one_tap_carries_out_each_call(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.orchestrator import mcp_gateway

    calls: list[dict[str, Any]] = []

    class Gateway:
        async def call_tool(self, tool_input: dict[str, Any]) -> str:
            calls.append(tool_input)
            if tool_input["arguments"]["file_id"] == "f3":
                return json.dumps({"error": "no such file"})
            return "Renamed."

    monkeypatch.setattr(mcp_gateway, "get_active_gateway", lambda: Gateway())
    steps = [_rename(n) for n in range(1, 3)]
    payload = {"tool": "google_workspace__update_drive_file", "input": steps[0], "mcp": True,
               "held": True, "steps": steps}
    done = json.loads(asyncio.run(ttl.carry_out(payload, by_principal=True)))
    assert done["done"] == 2 and [c["arguments"] for c in calls] == steps
    # It stops at the first that fails: nothing after it runs.
    calls.clear()
    failed = asyncio.run(ttl.carry_out({**payload, "steps": [*steps, _rename(3), _rename(4)]}, by_principal=True))
    assert ttl.result_failed(failed)
    error = json.loads(failed)
    assert error["done"] == 2 and "step 3 didn't" in error["error"] and "rest didn't run" in error["error"]
    assert [c["arguments"]["file_id"] for c in calls] == ["f1", "f2", "f3"]


def test_a_step_that_raises_stops_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.orchestrator import mcp_gateway

    calls: list[str] = []

    class Gateway:
        async def call_tool(self, tool_input: dict[str, Any]) -> str:
            calls.append(tool_input["arguments"]["file_id"])
            if tool_input["arguments"]["file_id"] == "f2":
                raise TimeoutError("timed out")
            return "Renamed."

    monkeypatch.setattr(mcp_gateway, "get_active_gateway", lambda: Gateway())
    steps = [_rename(n) for n in range(1, 4)]
    payload = {"tool": "google_workspace__update_drive_file", "input": steps[0], "mcp": True,
               "held": True, "steps": steps}
    out = json.loads(asyncio.run(ttl.carry_out(payload, by_principal=True)))
    assert out["done"] == 1 and "timed out" in out["error"] and calls == ["f1", "f2"]


@pytest.mark.parametrize("text", [
    "Pay Acme €50.000 for the licence",
    "Pay Acme 50 000 EUR",
    "Pay Acme CHF 50'000",
    "Pay Acme $50 mil",
    "Pay Acme $50k",
    "Order 40 laptops at $1,900 each",
    "$500 deposit now, the remaining fifty thousand dollars on delivery",
    "Pay Acme fifty thousand dollars",
])
def test_money_it_cant_read_plainly_needs_the_top_spend_range(team: dict[str, Person], text: str) -> None:
    """A small spend range approves only amounts written plainly: anything
    else could be a large sum read as a small one."""
    _level("marketing", AuthorityLevel.PROPOSE_ONLY)
    people_store.set_authority_scope(team["sam"].id, [AuthorityScope.SPEND_LT_2K])  # type: ignore[arg-type]
    sam = _reload(team["sam"])
    assert gate.approval_ranges("send_slack_dm", _send(text)) == [[AuthorityScope.SPEND_GT_10K]]
    assert gate.decide(sam, "send_slack_dm", _send(text), mcp=False).run is False


@pytest.mark.parametrize(("text", "ranges"), [
    ("Pay the $1,500 invoice by 2026-12-15", [AuthorityScope.SPEND_LT_2K, AuthorityScope.SPEND_LT_10K,
                                              AuthorityScope.SPEND_GT_10K]),
    ("Pay Acme 4,000.50 EUR at 15:00", [AuthorityScope.SPEND_LT_10K, AuthorityScope.SPEND_GT_10K]),
    ("Pay Acme USD 300 and $250", [AuthorityScope.SPEND_LT_2K, AuthorityScope.SPEND_LT_10K,
                                   AuthorityScope.SPEND_GT_10K]),
])
def test_plain_amounts_still_pick_their_range(text: str, ranges: list[AuthorityScope]) -> None:
    assert gate.approval_ranges("send_slack_dm", _send(text)) == [ranges]


def test_an_amount_rule_holds_money_it_cant_read_plainly() -> None:
    """A rule about amounts of $1,000 or more holds "€50.000" too, which
    reads as 50; a number that isn't money doesn't trip it."""
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="executive", kind=ttl.RULE_AMOUNT, value="1000", created_at="")
    assert ttl._rule_hit([rule], "Pay Acme €50.000", []) is not None
    assert ttl._rule_hit([rule], "Pay Acme $50 mil", []) is not None
    assert ttl._rule_hit([rule], "Pay Acme $500", []) is None
    assert ttl._rule_hit([rule], "Meet in room 401 at 15:00", []) is None


@pytest.mark.parametrize("text", [
    "Pay Acme $50 000 USD", "Pay Acme €50 000 EUR", "Pay Acme $50\u00a0000 CAD", "Pay Acme $50\u2019000 USD",
    "Pay Acme $50 100 USD", "Pay Acme USD 50 000 USD", "Pay Acme 12:50 000 USD",
    "Pay Acme $50 trillion", "Pay Acme $50 lac", "Pay Acme $50 cr", "Pay Acme $50 thou", "Pay Acme $50 G",
    "Pay Acme $50 (in K)", "Pay Acme €50 Millionen", "Pay Acme EUR 50 tis.", "Pay Acme €50 Tsd.",
    "Pay Acme €50 Mrd", "Pay Acme $50 millones", "Pay Acme $50 тыс.", "Pay Acme ¥500万",
    "Pay Acme 50 USD mn", "Pay Acme 50 dollars K", "Pay Acme $50  k", "Pay Acme $50-k", "Pay Acme $50\u200bk",
    "Pay Acme $50к", "Pay Acme $50ｋ", "Pay Acme $5O,OOO",
    "Pay each of the fifty contractors $1,999", "Pay Acme $1,000 times fifty",
    "$500 deposit now, the remaining fifty K on delivery",
])
def test_money_the_reviews_found_needs_the_top_spend_range(text: str) -> None:
    assert gate.approval_ranges("send_slack_dm", _send(text)) == [[AuthorityScope.SPEND_GT_10K]]


@pytest.mark.parametrize("call", [
    {"amount": 50000, "memo": "Pay Acme, incl. $50 fee"},
    {"qty": 40, "rate": 1900, "note": "laptops at $1,900"},
    {"amount_in_thousands": "$50", "note": "Pay Acme"},
    {"a": "Pay Acme $50", "b": "", "c": "k"},
    {"a": "Pay Acme $50", "b": "000 USD"},
])
def test_numbers_and_keys_in_the_call_count_too(call: dict[str, Any]) -> None:
    assert gate.approval_ranges("gmail__send", call) == [[AuthorityScope.SPEND_GT_10K]]


def test_split_payments_add_up() -> None:
    assert gate.approval_ranges("send_slack_dm", _send("Pay Acme $1,999 today, $1,999 tomorrow")) == [
        [AuthorityScope.SPEND_LT_10K, AuthorityScope.SPEND_GT_10K],
    ]


@pytest.mark.parametrize("text", [
    "Pay Acme 50 000 EUR", "Pay Acme $1 000 000", "Pay Acme $1.5e6", "Pay Acme $50 x 1000", "Pay Acme 50000",
    "Order 40 laptops at $1,900 each", "Pay Acme $999 today and $999 tomorrow",
])
def test_an_amount_rule_holds_what_the_reviews_found(text: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="executive", kind=ttl.RULE_AMOUNT, value="1000", created_at="")
    assert ttl._rule_hit([rule], text, []) is not None


def test_an_id_is_not_an_amount() -> None:
    assert gate.approval_ranges("send_slack_dm", {"user_id": "U12345", "text": "Pay the $300 invoice"}) == [
        [AuthorityScope.SPEND_LT_2K, AuthorityScope.SPEND_LT_10K, AuthorityScope.SPEND_GT_10K],
    ]


@pytest.mark.parametrize("text", ["Pay Acme $250,000 by credit card", "Raise Acme's credit limit to $50,000",
                                  "Raise Acme's credit limit to 50000", "Raise Acme's credit limit to $500"])
def test_credit_with_a_sum_needs_the_top_spend_range_too(team: dict[str, Person], text: str) -> None:
    """Holding Credit alone no longer covers a sum: it needs the top spend
    range as well."""
    # At Hands-off only the range decides (hard rule money_and_hiring).
    _level("marketing", AuthorityLevel.AUTO_EXECUTE)
    assert gate.approval_ranges("send_slack_dm", _send(text)) == [
        [AuthorityScope.SPEND_GT_10K], [AuthorityScope.CUSTOMER_CREDIT],
    ]
    people_store.set_authority_scope(team["sam"].id, [AuthorityScope.CUSTOMER_CREDIT])  # type: ignore[arg-type]
    assert gate.decide(_reload(team["sam"]), "send_slack_dm", _send(text), mcp=False).run is False
    people_store.set_authority_scope(  # type: ignore[arg-type]
        team["sam"].id, [AuthorityScope.CUSTOMER_CREDIT, AuthorityScope.SPEND_GT_10K],
    )
    assert gate.decide(_reload(team["sam"]), "send_slack_dm", _send(text), mcp=False).run is True


@pytest.mark.parametrize("text", ["Move Acme's payments to net 60", "Raise Acme's credit limit for their invoices"])
def test_credit_with_no_sum_is_credits(team: dict[str, Person], text: str) -> None:
    # At Hands-off only the range decides (hard rule money_and_hiring).
    _level("marketing", AuthorityLevel.AUTO_EXECUTE)
    assert gate.approval_ranges("send_slack_dm", _send(text)) == [[AuthorityScope.CUSTOMER_CREDIT]]
    people_store.set_authority_scope(team["sam"].id, [AuthorityScope.CUSTOMER_CREDIT])  # type: ignore[arg-type]
    assert gate.decide(_reload(team["sam"]), "send_slack_dm", _send(text), mcp=False).run is True


@pytest.mark.parametrize("text", [
    "Pay Acme $50 mln", "Pay Acme $50 bln", "Pay Acme $0.05 bln", "Pay Acme $50 bil", "Pay Acme $50 thous.",
    "Pay Acme $50 kilo", "Pay Acme $50 big ones", "Pay Acme USD 50 mln", "Pay Acme 50 EUR mld", "Pay Acme $50 (mln)",
    "Pay Acme mln $50", "Pay Acme €50 mila", "Pay Acme €50 milioni", "Pay Acme €50 miljoen", "Pay Acme $50 milhões",
    "Pay Acme $50 juta", "Pay Acme $50 wan", "Pay Acme $50 Ks", "Pay Acme $50 mils", "Pay Acme $50 Ms",
    "Pay Acme $50,OOO", "Pay Acme $50 OOO", "Pay Acme $50_k_", "Pay Acme $50 th͏ousand",
    "Pay Acme $50 thоusand", "Pay Acme $50 bil-lion", "Pay Acme $50 thousnd", "Pay Acme $50 milion",
    "Pay Acme $1,900 a month", "Pay Acme $1,900/month", "Pay Acme $1,900 monthly", "Pay Acme $1,900 ea",
    "Pay $1,900 pp for the offsite", "Pay all the contractors $1,999", "Pay both contractors $1,999",
    "Order several laptops at $1,900", "Pay Acme quadruple the $1,900 fee", "Pay Acme $1,900 tenfold",
    "Pay Acme $1,900+ depending on usage",
])
def test_round_three_money_needs_the_top_spend_range(text: str) -> None:
    assert gate.approval_ranges("send_slack_dm", _send(text)) == [[AuthorityScope.SPEND_GT_10K]]


@pytest.mark.parametrize("call", [
    {"amount_k": "$50", "note": "Pay Acme"}, {"amountK": "$50", "note": "Pay Acme"},
    {"order_id": "Pay Acme $50,000", "memo": "pay the $20 fee"},
    {"note": "Pay Acme $1,900 for laptops", "qty": 40, "usd": True},
])
def test_round_three_call_shapes_need_the_top_spend_range(call: dict[str, Any]) -> None:
    assert gate.approval_ranges("gmail__send", call) == [[AuthorityScope.SPEND_GT_10K]]


@pytest.mark.parametrize("text", [
    "Pay Acme 50k by credit card", "Pay Acme 2m to clear the debt", "Pay Acme fifty thousand dollars by credit card",
    "Pay Acme half a million dollars to clear the debt", "Pay Acme 50 mln by credit card", "Pay Acme 5e4 by credit card",
])
def test_credit_with_a_sum_in_shorthand_or_words(text: str) -> None:
    assert [AuthorityScope.SPEND_GT_10K] in gate.approval_ranges("send_slack_dm", _send(text))


@pytest.mark.parametrize("text", ["Transfer 50k to Acme", "Send Acme 2m", "Reimburse Acme 50k"])
def test_an_amount_rule_holds_shorthand_with_no_money_word(text: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="executive", kind=ttl.RULE_AMOUNT, value="1000", created_at="")
    assert ttl._rule_hit([rule], text, []) is not None


def test_an_amount_rule_reads_numbers_in_the_call() -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="executive", kind=ttl.RULE_AMOUNT, value="1000", created_at="")
    call = {"amount": 50000, "memo": "Pay Acme"}
    assert ttl._rule_hit([rule], "Pay Acme", [], ttl.amount_text(call)) is not None
    assert ttl._rule_hit([rule], "Pay Acme $600", [], ttl.amount_text({"text": "Pay Acme $600"})) is None


@pytest.mark.parametrize("text", [
    "Pay Acme $1,900\na month", "Pay Acme $1,900\nea", "Pay Acme $50\nOOO", "Pay Acme $50,\nOOO",
    "Pay Acme $50\nthsnd", "Set up quarterly payments of $1,900", "Start a subscription at $1,900",
    "Approve the hourly rate of $190", "Pay Acme $1,900 and the same again tomorrow", "Pay Acme sextuple the $1,999 fee",
    "Order a pair of servers at $1,900", "Pay Acme $1,900 or more", "Pay Acme at least $1,900",
])
def test_round_four_money_needs_the_top_spend_range(text: str) -> None:
    assert gate.approval_ranges("send_slack_dm", _send(text)) == [[AuthorityScope.SPEND_GT_10K]]


@pytest.mark.parametrize("text", ["Pay Acme $500\n\nThanks,\nSam", "Reimburse Sam $45.50 for lunch"])
def test_a_plain_amount_across_lines_keeps_its_range(text: str) -> None:
    assert gate.approval_ranges("send_slack_dm", _send(text)) == [
        [AuthorityScope.SPEND_LT_2K, AuthorityScope.SPEND_LT_10K, AuthorityScope.SPEND_GT_10K],
    ]


@pytest.mark.parametrize("text", ["Pay Acme 50 OOO by credit card", "Pay Acme 5O,OOO by credit card"])
def test_credit_with_any_digit_names_a_sum(text: str) -> None:
    assert [AuthorityScope.SPEND_GT_10K] in gate.approval_ranges("send_slack_dm", _send(text))


@pytest.mark.parametrize("text", ["Thanks all, see you at the weekly sync", "Email Ms Novak about Friday",
                                  "Send both decks to the team", "Ask the man at the front desk"])
def test_an_amount_rule_doesnt_hold_text_with_no_money(text: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="executive", kind=ttl.RULE_AMOUNT, value="1000", created_at="")
    assert ttl._rule_hit([rule], text, []) is None


@pytest.mark.parametrize("text", ["Pay Acme $1,900 \x1ea month", "Pay Acme $1,900\x1ea month",
                                  "Pay Acme $50\x1ethsnd", "Pay Acme $50 \x1e OOO"])
def test_a_typed_field_break_is_a_space(text: str) -> None:
    assert gate.approval_ranges("send_slack_dm", _send(text)) == [[AuthorityScope.SPEND_GT_10K]]


@pytest.mark.parametrize("text", ["Send Acme half a mil", "Send Acme a mil", "Transfer two mil to Acme",
                                  "Send Acme fifty K", "Remit one bn to Acme", "Send Acme 5万", "Send Acme 50 тыс.",
                                  "Transfer 50к to Acme", "Pay Acme $50\x1ethsnd"])
def test_an_amount_rule_holds_worded_and_foreign_sums(text: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="executive", kind=ttl.RULE_AMOUNT, value="1000", created_at="")
    assert ttl._rule_hit([rule], text, []) is not None


@pytest.mark.parametrize("text", ["Pay Acme a mil by credit card", "Pay Acme one bn to clear the debt",
                                  "Pay Acme net 50 k by credit card", "Pay Acme net 50 mln by credit card"])
def test_credit_with_a_worded_sum_needs_the_top_spend_range(text: str) -> None:
    assert [AuthorityScope.SPEND_GT_10K] in gate.approval_ranges("send_slack_dm", _send(text))


def test_sending_a_man_isnt_a_sum() -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="executive", kind=ttl.RULE_AMOUNT, value="1000", created_at="")
    assert ttl._rule_hit([rule], "Send a man to the front desk", []) is None


@pytest.mark.parametrize("text", [
    "Pay Acme $1,900 USD a month", "Pay Acme €1,900 EUR a month", "Pay Acme $1,900 USD/month",
    "Pay Acme $1,900 USD ea", "Pay Acme $1,900 dollars a head", "Pay Acme USD 1,900 dollars a month",
    "Pay Acme $1,900 € a month", "Pay Acme $50 USD thsnd", "Pay Acme $50 USD OOO",
])
def test_a_currency_after_an_amount_doesnt_end_the_check(text: str) -> None:
    assert gate.approval_ranges("send_slack_dm", _send(text)) == [[AuthorityScope.SPEND_GT_10K]]


@pytest.mark.parametrize(("text", "total"), [
    ("Pay Acme $1,500 USD by Friday", 1500), ("Pay $300 USD and €250 for hosting", 550),
    ("Pay $300 USD, €250 EUR and 40.00 GBP", 590),
])
def test_a_signed_amount_with_its_code_is_still_plain(text: str, total: float) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    assert sum(ttl.plain_amounts(text) or [-1]) == total


@pytest.mark.parametrize("text", ["Transfer twelve mil to Acme", "Send Acme a couple of mil", "Send Acme a quarter mil",
                                  "Send Acme another mil", "Send Acme mil 50", "Send Acme fifty-K"])
def test_an_amount_rule_holds_more_worded_scales(text: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="executive", kind=ttl.RULE_AMOUNT, value="1000", created_at="")
    assert ttl._rule_hit([rule], text, []) is not None
    assert ttl._rule_hit([rule], "Bring a few mm of solder", []) is None


@pytest.mark.parametrize("text", [
    "Pay Acme a $1,900 fee a month", "Approve the $1,900 payment a month", "Pay the $190 charge an hour",
    "Bill the client $190 by the hour", "Pay Acme a $95 fee a seat", "Pay Acme $1,900 total a month",
    "Pay Acme $1,900 from now on", "Pay Acme $1,900 on an ongoing basis", "Order 900 pounds of copper at $12",
])
def test_a_rate_after_an_allowed_word_needs_the_top_spend_range(text: str) -> None:
    assert gate.approval_ranges("send_slack_dm", _send(text)) == [[AuthorityScope.SPEND_GT_10K]]


@pytest.mark.parametrize("text", ["Pay Acme $500 in a week", "Pay Acme $1,900 for a month"])
def test_a_deadline_isnt_a_rate(text: str) -> None:
    assert gate.approval_ranges("send_slack_dm", _send(text)) != [[AuthorityScope.SPEND_GT_10K]]


@pytest.mark.parametrize("text", ["Send Acme fifteen k", "Send Acme a dozen k", "Send Acme fifty mm"])
def test_an_amount_rule_holds_the_last_worded_scales(text: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="executive", kind=ttl.RULE_AMOUNT, value="1000", created_at="")
    assert ttl._rule_hit([rule], text, []) is not None


def test_very_long_text_is_never_plain() -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    assert ttl.plain_amounts("Pay Acme $300 " + "x" * ttl.PLAIN_TEXT_MAX) is None
    assert ttl.plain_amounts("Pay Acme $300") == [300.0]


@pytest.mark.parametrize("call", [{"amount_id": "50000", "note": "Pay Acme"}, {"amount_id": 50000, "note": "Pay Acme"},
                                  {"id": "50,000", "note": "Pay Acme"}])
def test_an_id_key_holding_only_digits_is_read(call: dict[str, Any]) -> None:
    assert gate.approval_ranges("gmail__send", call) == [[AuthorityScope.SPEND_GT_10K]]


def test_a_real_id_is_still_skipped() -> None:
    call = {"user_id": "U12345", "invoice_id": "INV-0042", "text": "Pay the $300 invoice"}
    assert gate.approval_ranges("send_slack_dm", call) == [
        [AuthorityScope.SPEND_LT_2K, AuthorityScope.SPEND_LT_10K, AuthorityScope.SPEND_GT_10K],
    ]


@pytest.mark.parametrize(("text", "held"), [
    ("transfer 50000 to acme", True), ("send 50000 to the supplier", True), ("Wire 12,500 to Acme today", True),
    ("Send the 3 decks to the team", False), ("Send the notes from room 401", False),
    ("Send 150 chairs and 50000 to Acme", True), ("Send Acme 150", False),
    ("Send Acme 50.000", True), ("Send Acme 50.000 today. Thanks", True), ("Transfer 1.500.000 to Acme", True),
    ("Send Acme 600 and Bolt 600", True), ("Send the report dated 12.05.2026", False),
])
def test_an_amount_rule_holds_a_bare_sum_after_a_money_verb(text: str, held: bool) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="executive", kind=ttl.RULE_AMOUNT, value="1000", created_at="")
    assert (ttl._rule_hit([rule], text, []) is not None) is held


@pytest.mark.parametrize("call", [
    {"user_id": "Pay Acme $50,000", "memo": "Pay Acme the $20 fee"},
    {"person_id": "50000 USD", "memo": "Pay Acme the $20 fee"},
    {"chat_id": {"amount": 50000}, "memo": "Pay Acme the $20 fee"},
    {"amount_id": "５００００", "memo": "Pay Acme the $20 fee"},
    {"amount_id": "50000USD", "memo": "Pay Acme the $20 fee"},
    {"amount_id": -50000, "memo": "Pay Acme the $20 fee"},
])
def test_an_id_field_holding_a_sum_is_read(call: dict[str, Any]) -> None:
    assert gate.approval_ranges("gmail__send", call) == [[AuthorityScope.SPEND_GT_10K]]


@pytest.mark.parametrize("call", [{"chat_id": "-1001234567890", "text": "Pay the $300 invoice"},
                                  {"chat_id": -1001234567890, "text": "Pay the $300 invoice"},
                                  {"user_id": "U12345", "invoice_id": "ACC-SINV-2026-00042", "text": "Pay the $300 invoice"}])
def test_recipient_and_lettered_ids_are_skipped(call: dict[str, Any]) -> None:
    assert gate.approval_ranges("send_slack_dm", call) == [
        [AuthorityScope.SPEND_LT_2K, AuthorityScope.SPEND_LT_10K, AuthorityScope.SPEND_GT_10K],
    ]


def test_reading_a_long_text_stays_cheap() -> None:
    """A long run of money verbs is read in bounded time, and text over the
    cap is held as an unclear sum."""
    import time

    from openexecutive.orchestrator import take_the_lead as ttl

    started = time.monotonic()
    ttl.bare_sum_at_least("send 1 " * 11_000, 1000)
    assert time.monotonic() - started < 5
    assert ttl.unclear_amount("x" * (ttl.PLAIN_TEXT_MAX + 1)) is True
    assert ttl.names_an_amount("x" * (ttl.PLAIN_TEXT_MAX + 1)) is True


def test_a_long_run_of_digits_and_commas_is_read_quickly() -> None:
    """A pasted column of numbers ("1,1,1,...") is read in linear time by
    every pattern a rule check and the gate run."""
    import time

    from openexecutive.orchestrator import take_the_lead as ttl

    text = "1," * 10_000
    rule = ttl.Rule(id=1, scope="executive", kind=ttl.RULE_AMOUNT, value="1000", created_at="")
    started = time.monotonic()
    ttl._rule_hit([rule], text, [], ttl.amount_text({"text": text}))
    gate.approval_ranges("send_slack_dm", {"text": text})
    ttl._EMAIL_RE.findall("x" * 80_000)
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("text", ["Give Acme " + "0" * 60 + "50000 usd", "Give Acme 50000" + "," * 60 + " usd",
                                  "Give Acme " + "9" * 80 + " usd"])
def test_a_padded_sum_is_still_money(text: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    assert ttl._MONEY_RE.search(text)
    assert gate.approval_ranges("send_slack_dm", _send(text)) == [[AuthorityScope.SPEND_GT_10K]]


@pytest.mark.parametrize("token", ["50k", "1.5m", "50000dollars", "5e4", "0xC350", "50​k"])
def test_a_sum_under_an_id_key_is_read(token: str) -> None:
    assert gate.approval_ranges("gmail__send", {"text": "Pay $1,900", "amount_id": token}) == [
        [AuthorityScope.SPEND_GT_10K],
    ]


@pytest.mark.parametrize("text", ["Move 50000 to Acme", "Give Acme 50000", "Route 50000 to Acme",
                                  "Forward 50000 to Acme"])
def test_an_amount_rule_reads_more_money_verbs(text: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="executive", kind=ttl.RULE_AMOUNT, value="1000", created_at="")
    assert ttl._rule_hit([rule], text, []) is not None


@pytest.mark.parametrize("token", ["550e8400-e29b-41d4-a716-446655440000", "123e4567-e89b-12d3-a456-426614174000",
                                  "msg_01HXYZ7k", "a1b", "rec9t"])
def test_ids_with_a_digit_beside_a_letter_are_still_ids(token: str) -> None:
    assert gate.approval_ranges("gmail__send", {"text": "Pay the $300 invoice", "message_id": token}) == [
        [AuthorityScope.SPEND_LT_2K, AuthorityScope.SPEND_LT_10K, AuthorityScope.SPEND_GT_10K],
    ]


@pytest.mark.parametrize("token", ["50k.", "50k-", "1.5m,", "50k!", "(50k)", "~50k", "«50k»", "50k…"])
def test_a_scaled_sum_with_trailing_punctuation_is_read(token: str) -> None:
    assert gate.approval_ranges("gmail__send", {"text": "Pay $1,900", "amount_id": token}) == [
        [AuthorityScope.SPEND_GT_10K],
    ]


@pytest.mark.parametrize("token", ["INV-0042", "INV-0042.", "(INV-0042)", "ACC-SINV-2026-00042", "PO-2026-00042",
                                  "PROJ-123", "C024BE91L", "550e8400-e29b-41d4-a716-446655440000,"])
def test_ids_ending_in_a_number_are_still_ids(token: str) -> None:
    assert gate.approval_ranges("gmail__send", {"text": "Pay the $300 invoice", "order_id": token}) == [
        [AuthorityScope.SPEND_LT_2K, AuthorityScope.SPEND_LT_10K, AuthorityScope.SPEND_GT_10K],
    ]


@pytest.mark.parametrize("token", ["--50k", "+-50k", "-+-1.5m"])
def test_a_run_of_signs_reads_as_one(token: str) -> None:
    assert gate.approval_ranges("gmail__send", {"text": "Pay $1,900", "amount_id": token}) == [
        [AuthorityScope.SPEND_GT_10K],
    ]



Z = "0" * 61


@pytest.mark.parametrize("text", [
    f"We will pay ${Z}50000 to Acme. The $20 handling is fine.",
    f"We will remit {Z}50000 USD to Acme. The $20 handling is fine.",
    f"We will pay ${Z}5 million to Acme. The $20 handling is fine.",
    "We will pay $" + ",".join(["000"] * 20) + ",050,000 to Acme. The $20 handling is fine.",
    f"The total comes to USD {Z}50000 as agreed. The $20 handling is fine.",
    "The total comes to USD 50.000 as agreed. The $20 handling is fine.",
    "The total comes to EUR 1.200.000 as agreed. The $20 handling is fine.",
])
def test_an_amount_goes_rule_never_lets_a_misread_sum_go(text: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="500", created_at="", effect=ttl.EFFECT_GO)
    assert ttl.rule_goes([rule], text, []) is None
    assert ttl.rule_goes([rule], "The $20 handling is fine.", []) is not None


@pytest.mark.parametrize("token", ["-(50k)", "+(50k)", "-~50k", "-.50k", "50thousand", "50million", "50grand", "5crore"])
def test_more_sums_under_an_id_key_are_read(token: str) -> None:
    assert gate.approval_ranges("gmail__send", {"text": "Pay $1,900", "amount_id": token}) == [
        [AuthorityScope.SPEND_GT_10K],
    ]


def test_take_the_leads_waits_rule_reads_an_id_field_holding_a_sum() -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="1000", created_at="")
    call = {"person_id": 7, "text": "Pay Acme $300", "amount_id": "50million"}
    assert ttl._rule_hit([rule], "Pay Acme $300", [], ttl.amount_text(call)) is not None


def test_reading_a_long_number_run_on_the_goes_path_is_quick() -> None:
    import time

    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="500", created_at="", effect=ttl.EFFECT_GO)
    started = time.monotonic()
    ttl.rule_goes([rule], "Pay $20 " + "1," * 16_000, [])
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("money", ["50 000 EUR", "$50 000", "USD 50 000", "$50 000", "$1'000'000", "50 000 €",
                                   "$5​0,000"])
def test_an_amount_goes_rule_never_lets_grouped_or_hidden_sums_go(money: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="500", created_at="", effect=ttl.EFFECT_GO)
    assert ttl.rule_goes([rule], f"The total comes to {money} as agreed. The $20 handling is fine.", []) is None
    assert ttl.rule_goes([rule], "Thanks… the $20 handling is fine, see you at 10:30.", []) is not None


R4_HELD = [
    "$50MM", "$50 mil", "$50 mln", "$50 mio", "$50 thou", "$50kk", "50,000 euro", "50,000 US dollars", "50000 bucks",
    "$50_000", "$50，000", "$50  000", "$50\t\t000", "$50 ,000", "$50, 000", "$50-000", "$50·000",
    "50,000 CZK", "CZK 50,000", "50000 Kč", "50,000 yen",
]


@pytest.mark.parametrize("money", R4_HELD)
def test_an_amount_goes_rule_holds_every_format_it_cant_read(money: str) -> None:
    """A Goes amount rule lets money go only when every amount stands alone
    in a form it read: any other format holds it."""
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="500", created_at="", effect=ttl.EFFECT_GO)
    assert ttl.rule_goes([rule], f"The total comes to {money} as agreed. The $20 handling is fine.", []) is None


@pytest.mark.parametrize("text", [
    "Call +1 415 555 0100 about the $45 plan.", "Thanks ❤️ the $20 handling is fine.",
    "The $20 hand­ling is fine.", "Regards, Jana, +420 603 123 456. The $20 handling is fine.",
    "Pay $1,500 USD by Friday", "$2k works.",
    "1.5m USD is the cap.", "That's 2k EUR.",
])
def test_an_amount_goes_rule_still_lets_ordinary_mail_go(text: str) -> None:
    """Only the text around each amount is checked, so a phone number, an
    emoji or a soft hyphen elsewhere doesn't hold it."""
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="5000000", created_at="", effect=ttl.EFFECT_GO)
    assert ttl.rule_goes([rule], text, []) is not None


@pytest.mark.parametrize("text", [
    "Pay $9,000 and 50k", "Pay $9,000 (50k)", "Pay $9,000 and 1.5m", "Pay $9,000 and 2bn",
    "Pay $9,000 and 50 thousand", "Pay $9,000, then 50k next week", "Pay $9,000 now and a further 40k later",
    "Pay $9,000 x 6", "Pay $9,000 \u00d7 6", "Pay $9,000 five times", "Pay $9,000 6 times",
])
def test_a_goes_rule_holds_a_scaled_sum_or_a_multiplier_beside_what_it_read(text: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="10000", created_at="", effect=ttl.EFFECT_GO)
    assert ttl.rule_goes([rule], text, []) is None
    assert ttl.rule_goes([rule], "Pay $9,000", []) is not None


def _goes_10k(text: str, thread: str | None = None) -> bool:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="10000", created_at="", effect=ttl.EFFECT_GO)
    if thread is None:
        return bool(ttl.rule_goes([rule], text, []))
    return bool(ttl.goes_rules([rule], thread, [], words_text=text))


@pytest.mark.parametrize("text", ["Pay $6,000 and $6,000", "$9,000 USD and $9,000 USD",
                                  "Invoice A: $9,000. Invoice B: $9,000."])
def test_a_goes_amount_rule_compares_the_total(text: str) -> None:
    """Like a Waits rule, a Goes amount rule adds the amounts up, in the
    reply and in the thread alike."""
    assert not _goes_10k(text)
    assert not _goes_10k("Agreed, $20 is fine.", thread=text)
    assert _goes_10k("Pay $6,000")


@pytest.mark.parametrize("money", [
    "50k", "2m", "50 thousand", "half a mil", "fifty K", "$450 per month", "$450 a month", "$450 each for 200 seats",
    "$499 x 100", "forty payments of $450", "$50 in thousands", "TEUR 50", "T€ 50", "K$50", "kUSD 50",
    "50,000 USDT", "Rs 50,000", "50,000 kr", "$50 OOO", "$50 тыс.", "50000", "50,000",
    "the full 50000 balance", "six figures", "50 000", "1 500 000", "5 BTC",
])
def test_a_goes_amount_rule_holds_the_reviewed_sums(money: str) -> None:
    assert not _goes_10k(f"Confirmed for {money}, as agreed. Also fine with the $20 for the courier.")


@pytest.mark.parametrize("text", [
    "Confirmed for $50 thsnd, as agreed.", "Confirmed for $50 large, as agreed.",
    "Confirmed for $50 big ones, as agreed.", "Confirmed for $50 racks, as agreed.",
    "Confirmed for £499, as agreed.", "Confirmed for €499, as agreed.", "Confirmed for ¥499, as agreed.",
    "Confirmed for ₹499, as agreed.", "Confirmed for CHF 499, as agreed.",
])
def test_known_limits_of_a_goes_amount_rule_go_today(text: str) -> None:
    """These kinds still go under a Goes amount rule ($500 here): its known
    limits, listed in the docs. Pinned so a change is noticed."""
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="500", created_at="", effect=ttl.EFFECT_GO)
    assert ttl.rule_goes([rule], text, []) is not None


def test_a_reply_restating_the_threads_sum_is_not_counted_twice() -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="500", created_at="", effect=ttl.EFFECT_GO)
    reply = "Yes, $300 by wire is fine."
    assert ttl.goes_rules([rule], f"Can we pay the $300 fee by wire?\n{reply}", [], words_text=reply)
    assert not ttl.goes_rules([rule], f"Can we pay $300 and $300 by wire?\n{reply}", [], words_text=reply)


@pytest.mark.parametrize(("thread", "reply"), [
    ("Please find the $6,000 invoice attached.", "Approved, and $6,000 more on top."),
    ("Please pay $6,000.", "I'll also send an extra $6,000 for the next order."),
    ("Our quote is $8,000.", "OK, and add $3,000 for setup."),
    ("Please pay $6,000.", "Paying $5,000 now."),
    ("We received your $9,000 deposit.", "Great, sending $9,000 again on Friday."),
    ("Please pay $9,000.", "Let's make it $9,500 instead."),
])
def test_a_goes_amount_rule_adds_the_reply_to_the_thread(thread: str, reply: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="10000", created_at="", effect=ttl.EFFECT_GO)
    assert not ttl.goes_rules([rule], f"{thread}\n{reply}", [], words_text=reply)


@pytest.mark.parametrize("money", [
    "$499.99 plus tax", "$499 plus VAT", "$499 + shipping", "$499 p.m.", "$499 pa", "$499 p/m", "$499 ea",
    "$499 fortnightly", "$499 bi-weekly", "$499 a pop", "$499 a go", "$499 a piece", "$499 twice", "$499 double",
    "$499*20", "$499 for 12 months", "$499 for the first month", "$499 for 20 stores", "$499 across 30 suppliers",
    "$499 to all 30 suppliers", "$499 and up", "$499 minimum", "from $499", "$499 upwards", "$499 to start",
    "$499 upfront, remainder on delivery", "$499 (first of 3)", "$499 now, same again later",
    "$499 and the same next week", "$499 each time", "$499 or more", "at least $499",
])
def test_a_goes_amount_rule_holds_rates_counts_add_ons_and_open_ends(money: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="500", created_at="", effect=ttl.EFFECT_GO)
    assert ttl.rule_goes([rule], f"Confirmed for {money}, as agreed.", []) is None


def test_a_reply_doubling_the_threads_sum_is_held() -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="500", created_at="", effect=ttl.EFFECT_GO)
    reply = "$300 and $300"
    assert not ttl.goes_rules([rule], "The $300 fee is due.\n" + reply, [], words_text=reply)


@pytest.mark.parametrize("text", ["Meet at 12 300 Main St, the $20 handling is fine.",
                                  "Card ending 4242, $20 charged on 2026-12-08 at 14:30.",
                                  "Order 4521: the $45 is fine.", "Room 401 is booked, the $45 is fine."])
def test_an_amount_goes_rule_holds_mail_with_another_number(text: str) -> None:
    """Any other number beside an amount could be a count ("for 20
    stores"), so mail naming one waits: an accepted false hold."""
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="5000000", created_at="", effect=ttl.EFFECT_GO)
    assert ttl.rule_goes([rule], text, []) is None


@pytest.mark.parametrize("reply", ["$6,000. Again.", "$6,000.\nAgain next week.",
                                   "Approved. A second $6,000 is due later."])
def test_an_additive_word_anywhere_in_the_reply_counts_its_amounts_in_full(reply: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="10000", created_at="", effect=ttl.EFFECT_GO)
    assert not ttl.goes_rules([rule], f"Please pay $6,000.\n{reply}", [], words_text=reply)


def test_the_combined_total_reads_long_text_quickly() -> None:
    import time

    from openexecutive.orchestrator import take_the_lead as ttl

    thread = "$1 " * 7_000
    reply = "$1 " * 7_000
    started = time.monotonic()
    ttl._combined_total(thread, reply)
    assert time.monotonic() - started < 0.5
