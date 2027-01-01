# ruff: noqa: F811 — pytest fixtures imported from test_erpnext_drafts share their names with the test parameters.
"""A customer's or supplier's story, told in a person's own turn
(orchestrator/party_story.py): the ERP's side, ``erpnext__party_activity``
(the turn rule and ``mint``'s story purpose in orchestrator/erpnext_caller.py,
the gateway's gate, branch, pin gate and search in orchestrator/mcp_gateway.py,
the outside-content allowance, the usage kind), and their own side,
``my_dealings_with`` (orchestrator/mail_read_tools.py). Held to the contract
both repos test, tests/fixtures/erpnext/party_activity_vector.json."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.audit.logger import ERPNEXT_USAGE_KINDS, AuditLogger
from openexecutive.delegation import calendar
from openexecutive.delegation import settings as dsettings
from openexecutive.delegation.gmail import CalendarEvent, ThreadSummary
from openexecutive.delegation.settings import DelegationOverride, pin_turn_delegation
from openexecutive.orchestrator import erpnext_caller, mcp_gateway, party_story
from openexecutive.orchestrator import mail_read_tools as mr
from openexecutive.orchestrator import outside_content as oc
from openexecutive.orchestrator.content_trust import strip_untrusted
from openexecutive.orchestrator.erpnext_caller import (
    PURPOSE_STORY,
    STORY_TOOL,
    ErpnextCaller,
    story_turn,
)
from openexecutive.orchestrator.schedule_tools import set_session
from openexecutive.orchestrator.session import Session
from openexecutive.people import party_links
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store
from openexecutive.prompts import connected_systems as cs

from .test_delegation_tools import OWNER, TEAM, FakeMailbox, db, fresh_turn_state  # noqa: F401
from .test_erpnext_caller import VECTOR_PRIVATE_KEY, _claims
from .test_erpnext_drafts import FakeErpnext, erp, extension, roster  # noqa: F401
from .test_erpnext_drafts import _owner_turn as _drafts_owner_turn

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "erpnext" / "party_activity_vector.json"
VECTOR: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
ARGS = {"party_type": "Customer", "party": "Metro Transit Works", "company": "Aurora Components (Demo)"}
PARTY = ("Customer", "Metro Transit Works")
DOMAIN = "metro.example"
SERVED = (
    f"## {STORY_TOOL}\n**Description:** What is going on with one customer or supplier\n"
    f"\n**Parameters:**\n```json\n{json.dumps(VECTOR['arguments'])}\n```\n"
)


@pytest.fixture
def on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERPNEXT_PARTY_STORY", "true")


@pytest.fixture
def pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pin pair has landed: party_activity is in TOOL_DIGESTS."""
    from tests.unit._erpnext_pins import pin_listing

    pin_listing(monkeypatch, SERVED)


def _in_turn(session: Any, call: dict[str, Any], *, marker: Any = contextlib.nullcontext) -> dict[str, Any]:
    gateway = mcp_gateway.get_active_gateway()
    assert gateway is not None

    async def go() -> str:
        with set_session(session), marker():
            state = oc.begin_turn(session)
            try:
                return await gateway.call_tool(call)
            finally:
                oc.end_turn(state)

    out = asyncio.run(go())
    try:
        parsed: dict[str, Any] = json.loads(out)
        return parsed
    except ValueError:
        return {"text": out}


def _stored(session: Session, owner: int | None = None) -> Session:
    """Store ``session``'s conversation with its owner (the speaker unless
    ``owner`` is named), as the web chat route does before the turn runs."""
    from openexecutive.memory import episodic, session_store

    session_store.create_session(
        session.session_id, "t", "2026-12-01T00:00:00+00:00",
        owner if owner is not None else session.caller_person_id, db_path=episodic.DB_PATH,
    )
    return session


def _owner_turn(roster: Any, text: str = "what's going on with Metro?") -> Session:
    """The principal's own web chat turn, its conversation stored as theirs."""
    return _stored(_drafts_owner_turn(roster, text))


def _story(args: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"name": STORY_TOOL, "arguments": dict(args or ARGS)}


def _web(roster: Any, **fields: Any) -> Session:
    return Session(**{"from_web_chat": True, "caller_person_id": roster.principal, **fields})


def _signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.api import caller

    monkeypatch.setattr(caller, "signing_on", lambda: True)


# Every surface a story is never told on, as the session its turn binds (and
# the route mark its route sets), with the words the model gets.
def _surfaces(roster: Any) -> dict[str, tuple[Session, Any, str]]:
    panel = Session(origin_channel="erpnext", erpnext_panel_email=OWNER, read_erpnext=True)
    full_view = party_story.FULL_VIEW
    chat_app = "never in a chat app"
    return {
        "panel": (panel, lambda: erpnext_caller.route_turn(erpnext_caller.ROUTE_PANEL), full_view),
        "host": (
            _web(roster, from_host=True, host_page=True, web_caller_signed_in=True),
            lambda: erpnext_caller.route_turn(erpnext_caller.ROUTE_HOST), full_view,
        ),
        # The desk's own Conversations screen sends host turns, with no page beside them.
        "desk-conversations": (
            _web(roster, from_host=True, web_caller_signed_in=True),
            lambda: erpnext_caller.route_turn(erpnext_caller.ROUTE_HOST), full_view,
        ),
        "slack": (Session(origin_channel="slack", session_id="slack:dm:U1", caller_person_id=roster.principal),
                  contextlib.nullcontext, chat_app),
        "discord": (Session(origin_channel="discord", session_id="discord:dm:1", caller_person_id=roster.principal),
                    contextlib.nullcontext, chat_app),
        "telegram": (Session(origin_channel="telegram", session_id="telegram:1", caller_person_id=roster.principal),
                     contextlib.nullcontext, chat_app),
        "google-chat": (Session(origin_channel="google_chat", session_id="gchat:dm:1", caller_person_id=roster.principal,
                                private_chat=True, speaker_verified=True),
                        contextlib.nullcontext, chat_app),
        "shared-principal": (_web(roster, shared_chat=True), contextlib.nullcontext, "others can read this one"),
        "demo": (_web(roster, demo_caller=True), contextlib.nullcontext, "demo account"),
        "unattended": (_web(roster, unattended=True), contextlib.nullcontext, "a run nobody is watching"),
    }


SURFACES = ["panel", "host", "desk-conversations", "slack", "discord", "telegram", "google-chat",
            "shared-principal", "demo", "unattended"]


# --------------------------------------------------------------------------- #
# The contract
# --------------------------------------------------------------------------- #


def test_the_vector_is_the_agreed_copy() -> None:
    plain = FIXTURE.read_bytes().replace(b"\r\n", b"\n")
    blob = hashlib.sha1(b"blob %d\0" % len(plain) + plain).hexdigest()  # noqa: S324 — git's id
    assert blob == "0dc51f4753abdd8f65becba4c08eb0954106dc8c"


def test_this_side_holds_the_shared_contract() -> None:
    assert f"erpnext__{VECTOR['tool']}" == STORY_TOOL
    assert (VECTOR["caller"]["kind"], VECTOR["caller"]["purpose"]) == ("user", PURPOSE_STORY)
    schema = VECTOR["arguments"]
    assert set(schema["properties"]) == party_story.ARGUMENT_KEYS
    assert set(schema["required"]) == party_story.REQUIRED_KEYS
    assert schema["additionalProperties"] is False
    assert tuple(schema["properties"]["party_type"]["enum"]) == party_story.PARTY_TYPES
    for key in ("party", "company"):
        assert schema["properties"][key]["maxLength"] == party_story.NAME_MAX
    assert set(mr.MY_DEALINGS_WITH_TOOL["input_schema"]["properties"]) == {"party_type", "party"}


def test_the_contracts_arguments_pass_and_nothing_else_does() -> None:
    assert party_story.arguments_refusal(ARGS) is None
    assert party_story.arguments_refusal({"party_type": "Supplier", "party": "Vanta Cable Mills"}) is None
    for wrong in (
        {"party_type": "Lead", "party": "X"}, {"party": "X"}, {**ARGS, "limit": 5},
        {**ARGS, "party": ""}, {**ARGS, "party": "x" * 141}, {**ARGS, "company": 3}, "not an object",
    ):
        assert party_story.arguments_refusal(wrong) is not None


@pytest.mark.parametrize("part", ["customer", "supplier", "individual"])
def test_the_contracts_result_reaches_the_model_as_it_is(
    erp: FakeErpnext, roster: Any, on: None, pinned: None, part: str,
) -> None:
    if part == "customer":
        result = {**VECTOR["result"], **VECTOR["customer_parts"]}
    elif part == "supplier":
        result = {**VECTOR["result"], "party_type": "Supplier", **VECTOR["supplier_parts"]}
    else:
        result = {k: v for k, v in VECTOR["individual_example"].items() if k != "_note"}
    erp.replies.append(json.dumps(result))
    assert _in_turn(_owner_turn(roster), _story()) == result


@pytest.mark.parametrize("case", [r["case"] for r in VECTOR["refusals"]])
def test_the_contracts_refusals_reach_the_model(
    erp: FakeErpnext, roster: Any, on: None, pinned: None, case: str,
) -> None:
    words = next(r["words"] for r in VECTOR["refusals"] if r["case"] == case)
    words = words.format(company=ARGS["company"], party_type="Customer")
    erp.replies.append(f"Error: {words}")
    out = _in_turn(_owner_turn(roster), _story())
    # Passed on as ERPNext said it, but a refusal about "this ERPNext user"
    # names the asker (erpnext_caller.in_askers_words).
    assert out["text"] == "Error: " + erpnext_caller.in_askers_words(words, ErpnextCaller("user", OWNER))


# --------------------------------------------------------------------------- #
# The turn rule and mint's own check
# --------------------------------------------------------------------------- #


def test_a_persons_own_private_web_turn_tells_it(roster: Any, on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERPNEXT_CALLER_PRIVATE_KEY", VECTOR_PRIVATE_KEY)
    assert story_turn(_owner_turn(roster))
    assert party_story.surface_refusal(_owner_turn(roster)) is None


@pytest.mark.parametrize("surface", SURFACES)
def test_no_other_surface_is_a_story_turn(roster: Any, on: None, monkeypatch: pytest.MonkeyPatch, surface: str) -> None:
    monkeypatch.setenv("ERPNEXT_CALLER_PRIVATE_KEY", VECTOR_PRIVATE_KEY)
    _signed_in(monkeypatch)
    session, marker, words = _surfaces(roster)[surface]
    with marker():
        assert not story_turn(session)
        reason, said = party_story.surface_refusal(session) or ("", "")
    assert words in said and reason.startswith("story-")


def test_a_script_a_code_marker_or_the_switch_off_is_no_story_turn(
    roster: Any, on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ERPNEXT_CALLER_PRIVATE_KEY", VECTOR_PRIVATE_KEY)
    for marker in (erpnext_caller.script_calls, erpnext_caller.brief_run, erpnext_caller.answer_check_run,
                   lambda: erpnext_caller.route_turn(erpnext_caller.ROUTE_AI_APP)):
        with marker():
            assert not story_turn(_owner_turn(roster))
    monkeypatch.delenv("ERPNEXT_CALLER_PRIVATE_KEY")
    assert not story_turn(_owner_turn(roster))
    monkeypatch.setenv("ERPNEXT_CALLER_PRIVATE_KEY", VECTOR_PRIVATE_KEY)
    monkeypatch.setenv("ERPNEXT_PARTY_STORY", "false")
    assert not story_turn(_owner_turn(roster))


@pytest.fixture
def own_turn(roster: Any) -> Iterator[Session]:
    """The principal's own web chat, bound as the turn's session."""
    session = _stored(Session(session_id="chat-story", from_web_chat=True, caller_person_id=roster.principal))
    with set_session(session):
        yield session


def _mint_story(email: str = OWNER, *, tool: str = "party_activity", caller: ErpnextCaller | None = None) -> str:
    return erpnext_caller.mint(VECTOR_PRIVATE_KEY, caller or ErpnextCaller("user", email), tool=tool,
                               arguments=ARGS, purpose=PURPOSE_STORY)


def test_mint_signs_story_for_a_person_and_this_one_tool(on: None, own_turn: Session) -> None:
    claims = _claims(_mint_story())
    assert (claims["kind"], claims["sub"], claims["tool"], claims["purpose"]) == (
        "user", OWNER, "party_activity", "story",
    )
    for attempt in (
        lambda: _mint_story(tool="get_record"),
        lambda: _mint_story(caller=ErpnextCaller("service")),
        lambda: _mint_story(caller=ErpnextCaller("watch", job="collections")),
    ):
        with pytest.raises(ValueError):
            attempt()
    for marker in (erpnext_caller.script_calls, erpnext_caller.brief_run, *(
        (lambda k=k: erpnext_caller.route_turn(k))  # type: ignore[misc]
        for k in (erpnext_caller.ROUTE_PANEL, erpnext_caller.ROUTE_HOST, erpnext_caller.ROUTE_AI_APP)
    )):
        with marker(), pytest.raises(ValueError, match="story purpose"):
            _mint_story()


def test_story_is_signed_on_party_activity_alone_never_the_turns_other_reads(
    erp: FakeErpnext, roster: Any, on: None, pinned: None,
) -> None:
    """Only the story call carries purpose "story": another ERPNext read in the
    same turn is signed as the person with no purpose, so a check on the
    site that refuses "story" on any other tool refuses nothing here."""
    session = _owner_turn(roster)
    erp.replies.append(json.dumps(VECTOR["result"]))
    _in_turn(session, _story())
    assert erp.claims()["purpose"] == "story"
    erp.replies.append(json.dumps({"rows": []}))
    _in_turn(session, {"name": "erpnext__list_records", "arguments": {"doctype": "Sales Invoice"}})
    claims = erp.claims()
    assert (claims["kind"], claims["sub"], claims["tool"]) == ("user", OWNER, "list_records")
    assert "purpose" not in claims


def test_mint_refuses_story_with_the_switch_off(own_turn: Session) -> None:
    with pytest.raises(ValueError, match="off on this install"):
        _mint_story()


def test_mint_reads_the_turn_and_the_stores_itself(
    on: None, roster: Any, own_turn: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.memory import episodic, session_store
    from openexecutive.people import store

    assert _mint_story()
    with pytest.raises(ValueError, match="own speaker"):
        _mint_story("stranger@example.com")
    # Signed only for the turn's own speaker, never another person on the roster.
    with pytest.raises(ValueError, match="own speaker"):
        _mint_story(TEAM)
    with set_session(None), pytest.raises(ValueError, match="Conversations"):
        _mint_story()
    with set_session(Session(session_id="run-1", from_web_chat=True, unattended=True)), pytest.raises(ValueError):
        _mint_story()
    with set_session(Session(session_id="slack:dm:U1", origin_channel="slack")), pytest.raises(
        ValueError, match="Conversations"
    ):
        _mint_story()
    with set_session(Session(session_id="s-1", from_web_chat=True, shared_chat=True)), pytest.raises(
        ValueError, match="shared turn"
    ):
        _mint_story()
    with monkeypatch.context() as m:
        m.setattr(store, "find_person_by_email", lambda _e, **_k: SimpleNamespace(demo=True))
        with pytest.raises(ValueError, match="demo person"):
            _mint_story()
    session_store.create_session("chat-story", "t", "2026-12-01T00:00:00+00:00", roster.principal,
                                 db_path=episodic.DB_PATH)
    session_store.set_shares("chat-story", [roster.teammate], roster.principal, db_path=episodic.DB_PATH)
    with pytest.raises(ValueError, match="shared conversation"):
        _mint_story()
    session_store.set_shares("chat-story", [], roster.principal, db_path=episodic.DB_PATH)
    assert _mint_story()
    session_store.mark_host_wrote("chat-story", db_path=episodic.DB_PATH)
    with pytest.raises(ValueError, match="host page wrote"):
        _mint_story()


def test_mint_refuses_story_on_a_panel_turn_even_with_story_turn_forced(
    erp: FakeErpnext, roster: Any, on: None, pinned: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One faulty check (the turn rule and the surface rule) can't sign the
    # purpose on the panel: mint reads the panel route's own mark.
    monkeypatch.setattr(erpnext_caller, "story_turn", lambda _s: True)
    monkeypatch.setattr(party_story, "surface_refusal", lambda _s: None)
    panel = Session(origin_channel="erpnext", erpnext_panel_email=OWNER, read_erpnext=True)
    with pytest.raises(ValueError, match="story purpose"):
        _in_turn(panel, _story(), marker=lambda: erpnext_caller.route_turn(erpnext_caller.ROUTE_PANEL))
    assert erp.calls == []


# --------------------------------------------------------------------------- #
# The gateway
# --------------------------------------------------------------------------- #


def test_a_persons_own_private_web_turn_is_signed_for_story(
    erp: FakeErpnext, roster: Any, on: None, pinned: None,
) -> None:
    erp.replies.append(json.dumps(VECTOR["result"]))
    out = _in_turn(_owner_turn(roster), _story())
    assert out == VECTOR["result"]
    (tool, sent), = erp.calls
    assert tool == STORY_TOOL and {k: v for k, v in sent.items() if k != "_oe_caller"} == ARGS
    claims = erp.claims()
    assert (claims["kind"], claims["sub"], claims["tool"], claims["purpose"]) == (
        "user", OWNER, "party_activity", "story",
    )


def _refused_on(erp: FakeErpnext, roster: Any, monkeypatch: pytest.MonkeyPatch, surface: str) -> str:
    _signed_in(monkeypatch)
    session, marker, words = _surfaces(roster)[surface]
    out = _in_turn(session, _story(), marker=marker)
    assert words in out["error"], out
    assert erp.calls == []
    return str(out["error"])


def test_party_activity_is_refused_on_the_panel(erp: FakeErpnext, roster: Any, on: None, pinned: None,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    assert party_story.FULL_VIEW in _refused_on(erp, roster, monkeypatch, "panel")


def test_party_activity_is_refused_on_a_host_turn(erp: FakeErpnext, roster: Any, on: None, pinned: None,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    assert party_story.FULL_VIEW in _refused_on(erp, roster, monkeypatch, "host")


def test_party_activity_is_refused_on_the_desks_conversations_screen(
    erp: FakeErpnext, roster: Any, on: None, pinned: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert party_story.FULL_VIEW in _refused_on(erp, roster, monkeypatch, "desk-conversations")


@pytest.mark.parametrize("app", ["slack", "discord", "telegram", "google-chat"])
def test_party_activity_is_refused_in_each_chat_app(erp: FakeErpnext, roster: Any, on: None, pinned: None,
                                                    monkeypatch: pytest.MonkeyPatch, app: str) -> None:
    _refused_on(erp, roster, monkeypatch, app)


def test_party_activity_is_refused_in_a_shared_conversation_the_principals_included(
    erp: FakeErpnext, roster: Any, on: None, pinned: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _refused_on(erp, roster, monkeypatch, "shared-principal")


def test_party_activity_is_refused_on_a_demo_turn(erp: FakeErpnext, roster: Any, on: None, pinned: None,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    _refused_on(erp, roster, monkeypatch, "demo")


def test_party_activity_is_refused_in_a_run_nobody_watches(
    erp: FakeErpnext, roster: Any, on: None, pinned: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _refused_on(erp, roster, monkeypatch, "unattended")


def test_party_activity_is_refused_past_two_calls_a_turn(erp: FakeErpnext, roster: Any, on: None, pinned: None) -> None:
    gateway = mcp_gateway.get_active_gateway()
    assert gateway is not None
    session = _owner_turn(roster)

    async def go() -> list[str]:
        with set_session(session):
            state = oc.begin_turn(session)
            try:
                # Together, as one round's calls run: each slot is taken
                # before the first await, so only two go out.
                return list(await asyncio.gather(*(gateway.call_tool(_story()) for _ in range(4))))
            finally:
                oc.end_turn(state)

    outs = asyncio.run(go())
    assert len(erp.calls) == party_story.CALLS_PER_TURN == 2
    assert sum("the most a turn tells" in o for o in outs) == 2


def test_party_activity_is_refused_off(erp: FakeErpnext, roster: Any, pinned: None) -> None:
    out = _in_turn(_owner_turn(roster), _story())
    assert "isn't offered on this install" in out["error"]
    assert erp.calls == []


def test_party_activity_is_pinned_at_oe_connectors_definition() -> None:
    from openexecutive.orchestrator import erpnext_tool_pin

    # Withheld from every turn but a person's own story turn, and pinned.
    assert STORY_TOOL in cs.ERPNEXT_WITHHELD_TOOLS and STORY_TOOL not in cs.ERPNEXT_WITHHELD_AWAITING_PIN
    assert erpnext_tool_pin.TOOL_DIGESTS["party_activity"] == (
        "0406fc848c371e5228a318c959fa57471ad96f5c7ba33bd1bbd5bd44b4eb3283"
    )
    # In the digest of every pin since (a later pair moves the digest).
    assert erpnext_tool_pin.tools_digest(erpnext_tool_pin.TOOL_DIGESTS) == erpnext_tool_pin.TOOLS_DIGEST


def test_unpinned_party_activity_is_refused(
    erp: FakeErpnext, roster: Any, on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.orchestrator import erpnext_tool_pin

    # As before its pin pair: no digest, and on the awaiting list.
    unpinned = {k: v for k, v in erpnext_tool_pin.TOOL_DIGESTS.items() if k != "party_activity"}
    monkeypatch.setattr(erpnext_tool_pin, "TOOL_DIGESTS", unpinned)
    monkeypatch.setattr(cs, "ERPNEXT_WITHHELD_AWAITING_PIN", cs.ERPNEXT_WITHHELD_AWAITING_PIN | {STORY_TOOL})
    out = _in_turn(_owner_turn(roster), _story())
    assert "has not pinned" in out["error"]
    assert erp.calls == []


def test_party_activity_takes_only_the_contracts_arguments(erp: FakeErpnext, roster: Any, on: None, pinned: None) -> None:
    for wrong in ({**ARGS, "limit": 5}, {"party": "X"}, {**ARGS, "party_type": "Lead"}):
        assert "error" in _in_turn(_owner_turn(roster), _story(wrong))
    assert erp.calls == []


def test_a_script_never_reads_a_story(erp: FakeErpnext, roster: Any, on: None, pinned: None) -> None:
    out = _in_turn(_owner_turn(roster), _story(), marker=erpnext_caller.script_calls)
    assert "never read from a script" in out["error"]
    assert erp.calls == []


def test_the_mail_lockdown_refuses_it_like_every_erp_call(erp: FakeErpnext, roster: Any, on: None, pinned: None) -> None:
    owner = _owner_turn(roster)
    owner.turn_delegation.read_mail = True  # type: ignore[attr-defined]
    out = _in_turn(owner, _story())
    assert "next message" in out["error"]
    assert erp.calls == []


def test_it_is_discovered_on_first_call() -> None:
    assert cs.ERPNEXT_DISCOVERY_QUERIES[STORY_TOOL]
    refusal = f"Error: Tool '{STORY_TOOL}' {mcp_gateway._UNDISCOVERED_MARKER}"
    assert mcp_gateway._is_undiscovered_refusal(STORY_TOOL, refusal, ("erpnext",))
    assert not mcp_gateway._is_undiscovered_refusal(STORY_TOOL, refusal, ())


def test_tool_search_shows_it_on_a_persons_own_turn_only(
    erp: FakeErpnext, roster: Any, on: None, pinned: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing = SERVED + "\n## erpnext__run_report\n**Description:** Run a report\n\n"
    from tests.unit._erpnext_pins import pin_listing

    pin_listing(monkeypatch, listing)
    _signed_in(monkeypatch)
    with set_session(_owner_turn(roster)):
        assert STORY_TOOL in mcp_gateway._drop_blocked_tools(listing)
    for surface in SURFACES:
        session, marker, _ = _surfaces(roster)[surface]
        with set_session(session), marker():
            kept = mcp_gateway._drop_blocked_tools(listing)
        assert STORY_TOOL not in kept and "erpnext__run_report" in kept, surface
    with set_session(None):
        assert STORY_TOOL not in mcp_gateway._drop_blocked_tools(listing)


def test_search_hides_it_while_its_pin_waits_or_it_is_off(
    erp: FakeErpnext, roster: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with set_session(_owner_turn(roster)):
        monkeypatch.setenv("ERPNEXT_PARTY_STORY", "true")
        assert STORY_TOOL not in mcp_gateway._drop_blocked_tools(SERVED)
        from tests.unit._erpnext_pins import pin_listing

        pin_listing(monkeypatch, SERVED)
        assert STORY_TOOL in mcp_gateway._drop_blocked_tools(SERVED)
        monkeypatch.setenv("ERPNEXT_PARTY_STORY", "false")
        assert STORY_TOOL not in mcp_gateway._drop_blocked_tools(SERVED)


def test_the_loop_refuses_it_by_surface_before_any_gate(
    erp: FakeErpnext, roster: Any, on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chat loop's own check: a refusal as the result, never an Approve card."""
    _signed_in(monkeypatch)
    use = {"id": "tu1", "name": "call_tool", "input": _story()}
    dealings = {"id": "tu2", "name": party_story.MY_DEALINGS_WITH, "input": {"party_type": "Customer", "party": "X"}}
    for surface in SURFACES:
        session, marker, words = _surfaces(roster)[surface]
        with set_session(session), marker():
            for tool_use in (use, dealings):
                refused = party_story.loop_refusal(tool_use)
                assert refused is not None and words in json.loads(refused)["error"], surface
    with set_session(_owner_turn(roster)):
        assert party_story.loop_refusal(use) is None and party_story.loop_refusal(dealings) is None
        assert party_story.loop_refusal({"id": "x", "name": "call_tool", "input": {"name": "erpnext__get_record"}}) is None


# --------------------------------------------------------------------------- #
# Outside content and the usage kind
# --------------------------------------------------------------------------- #


def test_it_counts_as_an_erp_read_after_outside_content_but_not_on_a_demo_turn(
    roster: Any, on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ERPNEXT_CALLER_PRIVATE_KEY", VECTOR_PRIVATE_KEY)
    call = _story()
    with set_session(_owner_turn(roster)):
        assert oc.outside_allows_mcp_call(call)
        assert not oc.outside_withholds("call_tool", call)
    with set_session(_web(roster, demo_caller=True)):
        assert not oc.outside_allows_mcp_call(call)
    # On a turn that tells no story it is no read at all.
    with set_session(_web(roster, shared_chat=True)):
        assert not oc.outside_allows_mcp_call(call)


def test_a_turn_that_called_it_is_a_party_story(tmp_path: Path) -> None:
    audit = AuditLogger(tmp_path / "audit.db")
    for turn, tools in (("t-story", ["erpnext__run_report", STORY_TOOL]), ("t-q", ["erpnext__get_record"])):
        for tool in tools:
            audit.log("tool_invocation", f"mcp:{tool}", session_id="s", turn_id=turn,
                      actor="executive", details={"tool": tool, "kind": "mcp"})
        audit.log("cache_event", "call", session_id="s", turn_id=turn, actor="executive",
                  details={"model": "m", "input_tokens": 100, "cost_usd": 0.07, "cost_source": "price_table"})
    kinds = {k["kind"]: k for k in audit.erpnext_usage()["kinds"]}
    assert "party_story" in ERPNEXT_USAGE_KINDS
    assert ERPNEXT_USAGE_KINDS.index("party_story") < ERPNEXT_USAGE_KINDS.index("question")
    assert kinds["party_story"]["count"] == 1 and kinds["party_story"]["cost_usd"] == pytest.approx(0.07)
    assert kinds["question"]["count"] == 1


# --------------------------------------------------------------------------- #
# my_dealings_with
# --------------------------------------------------------------------------- #


NOW = datetime.now(UTC)
ANA = "ana.ruiz@metro.example"
SUBJECT = "Station 4 panels: revised dates"


def _when(**delta: float) -> str:
    return format_datetime(NOW - timedelta(**delta))


class DealingsMailbox(FakeMailbox):
    """A mailbox that records each search and calendar read, and whether the
    turn was marked before it."""

    def __init__(self, search: list[ThreadSummary] | None = None, events: list[CalendarEvent] | None = None) -> None:
        super().__init__(search=search or [])
        _own_threads(self)
        self.events = events or []
        self.queries: list[tuple[str, int]] = []
        self.windows: list[tuple[datetime, datetime]] = []
        self.marked_first: list[bool] = []

    def _marked(self) -> None:
        pinned = dsettings._TURN.get()
        self.marked_first.append(bool(pinned and pinned.touched_mail and pinned.read_mail))

    async def search_threads(self, query: str, *, max_results: int = 5) -> list[ThreadSummary]:
        self._marked()
        self.queries.append((query, max_results))
        return self.search[:max_results]

    async def send_as_addresses(self) -> list[str]:
        return [OWNER]

    async def list_events(self, start: datetime, end: datetime, *, max_results: int = 100) -> list[CalendarEvent]:
        self._marked()
        self.windows.append((start, end))
        return [e for e in self.events if start <= datetime.fromisoformat(e.start) < end]


def _thread(i: int, sender: str, *, verified: bool, days: float = 3, subject: str = SUBJECT,
            participants: tuple[str, ...] = (ANA,)) -> ThreadSummary:
    return ThreadSummary(id=f"t{i}", subject=subject, sender=sender, date=_when(days=days),
                         sender_authenticated=verified, participants=list(participants))


def _event(i: int, *, days: float, response: str, who: tuple[str, ...] = (f"Ana Ruiz <{ANA}>",),
           organizer: str = "") -> CalendarEvent:
    start = (NOW + timedelta(days=days)).replace(microsecond=0)
    return CalendarEvent(id=f"e{i}", title=f"Metro review {i}", start=start.isoformat(),
                         end=(start + timedelta(hours=1)).isoformat(), organizer=organizer,
                         attendees=who, response=response)


@pytest.fixture
def links(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The speaker's party links, as people/party_links.py leaves them (off
    until their own pin, so stubbed here)."""
    state: dict[str, Any] = {"domains": [DOMAIN], "confirmed": False}

    def domains_for(_pid: int, party_type: str, name: str, db_path: Any = None) -> list[str]:
        return list(state["domains"]) if (party_type, name) == PARTY else []

    def party_for(_pid: int, address: str | None, db_path: Any = None) -> Any:
        if address and address.lower().endswith("@" + DOMAIN):
            return party_links.Link(PARTY[0], PARTY[1], "Metro", "domain")
        return None

    monkeypatch.setattr(party_links, "domains_for", domains_for)
    monkeypatch.setattr(party_links, "party_for", party_for)
    monkeypatch.setattr(party_links, "contact_link", lambda _pid, _cid, db_path=None: None)
    monkeypatch.setattr(party_links, "answered", lambda _pid, _d, db_path=None: {PARTY} if state["confirmed"] else set())
    return state


@pytest.fixture
def tz(monkeypatch: pytest.MonkeyPatch) -> None:
    from zoneinfo import ZoneInfo

    monkeypatch.setattr("openexecutive.memory.workspace_settings.get_user_timezone", lambda *a, **k: ZoneInfo("UTC"))


def _dealings_session(mailbox: FakeMailbox, person_id: int | None = None, **fields: Any) -> Session:
    person = people_store.get_person(person_id) if person_id is not None else people_store.find_principal_person()
    assert person is not None and person.email
    mailbox.opened = person.email
    session = Session(**{
        "from_web_chat": True, "caller_person_id": person.id,
        "delegation_override": DelegationOverride(enabled=True, gmail=mailbox, person=person), **fields,
    })
    pin_turn_delegation(session, "what's going on with Metro before my call?")
    if not session.session_id.count(":"):
        _stored(session)
    return session


def _dealings(session: Session | None, tool_input: dict[str, Any] | None = None) -> dict[str, Any]:
    async def go() -> str:
        with set_session(session):
            return await mr.handle_my_dealings_with(tool_input or {"party_type": "Customer", "party": PARTY[1]})

    parsed: dict[str, Any] = json.loads(asyncio.run(go()))
    return parsed


THREADS = [
    _thread(1, f"Olivia Owner <{OWNER}>", verified=False),
    _thread(2, f"Ben Teammate <{TEAM}>", verified=True),
    _thread(3, f"Ana Ruiz <{ANA}>", verified=True),
    _thread(4, "Ops <ops@billing.metro.example>", verified=True),
    _thread(5, f"Ana Ruiz <{ANA}>", verified=False),
    _thread(6, "Bob <bob@elsewhere.example>", verified=True),
    _thread(7, f"Ana Ruiz <{ANA}>", verified=True, days=200),
    # Forged From lines: their own address that their mailbox didn't send,
    # and a teammate's the mail service didn't authenticate.
    _thread(8, f"Olivia Owner <{OWNER}>", verified=False),
    _thread(9, f"Ben Teammate <{TEAM}>", verified=False),
]


def _own_threads(mailbox: FakeMailbox) -> FakeMailbox:
    """t1's newest message is one their mailbox sent; t8's only claims it."""
    from openexecutive.delegation.gmail import MailMessage, MailThread

    def msg(i: int, labels: list[str]) -> MailMessage:
        return MailMessage(id=f"m{i}", thread_id=f"t{i}", from_addr=OWNER, from_name="Olivia", to=[ANA],
                           subject=SUBJECT, date="d", message_id_header=f"<m{i}@x>", labels=labels, text="x")

    mailbox.threads.update({
        "t1": MailThread(id="t1", messages=[msg(1, ["SENT"])]),
        "t8": MailThread(id="t8", messages=[msg(8, ["INBOX"])]),
    })
    return mailbox


def test_it_keeps_only_their_own_a_teammates_and_verified_threads(roster: Any, on: None, links: dict[str, Any]) -> None:
    mailbox = DealingsMailbox(THREADS)
    session = _dealings_session(mailbox)
    out = _dealings(session)
    assert out["status"] == "ok"
    kept = {t["thread_id"]: t["newest_from"] for t in out["mail"]["threads"]}
    assert kept == {
        "t1": "yours", "t2": "a teammate",
        "t3": "a verified sender on a linked web domain", "t4": "a verified sender on a linked web domain",
    }
    assert out["mail"]["left_out"] == {"unverified": 3, "not_linked": 1, "older": 1}
    assert "3 threads left out: their sender wasn't verified" in out["mail"]["left_out_note"]
    # The verified senders are noted, as search_my_email notes them.
    assert session.turn_delegation.mail_verified == {"t3": ANA, "t4": "ops@billing.metro.example"}
    assert "t8" not in kept and "t9" not in kept  # a forged From line is never theirs or a teammate's
    assert ANA in session.turn_delegation.mail_senders
    # One search, from or to the linked domain, over 90 days, at most 10 threads.
    assert mailbox.queries == [(f"(from:{DOMAIN} OR to:{DOMAIN}) newer_than:90d", mr.DEALINGS_THREADS)]
    assert out["link"] == "by web domain"
    links["confirmed"] = True
    assert _dealings(_dealings_session(DealingsMailbox(THREADS)))["link"] == "confirmed"


def test_other_peoples_words_are_in_untrusted_blocks_and_no_thread_is_opened(
    roster: Any, on: None, links: dict[str, Any],
) -> None:
    out = _dealings(_dealings_session(DealingsMailbox(THREADS)))
    flat = json.dumps(out)
    assert SUBJECT in flat
    for thread in out["mail"]["threads"]:
        assert thread["summary"].startswith('<untrusted_content source="email"')
        assert SUBJECT not in strip_untrusted(thread["summary"])
    assert out["party"].startswith('<untrusted_content source="erpnext"') and PARTY[1] in out["party"]
    assert PARTY[1] not in strip_untrusted(out["party"])
    assert "read_my_email" in out["note"]
    assert session_reads_none(out)


def session_reads_none(out: dict[str, Any]) -> bool:
    """No thread's text came back: summaries only."""
    return all(set(t) == {"thread_id", "newest_from", "summary"} for t in out["mail"]["threads"])


def test_the_turn_is_marked_before_the_first_read(roster: Any, on: None, links: dict[str, Any], tz: None) -> None:
    calendar.set_enabled(roster.principal, True, updated_by="test")
    mailbox = DealingsMailbox(THREADS, [_event(1, days=-3, response="accepted")])
    session = _dealings_session(mailbox)
    _dealings(session)
    assert mailbox.marked_first == [True, True, True]
    assert session.turn_delegation.touched_mail and session.turn_delegation.read_mail


def test_the_search_is_built_only_from_checked_host_names(roster: Any, on: None, links: dict[str, Any]) -> None:
    links["domains"] = [DOMAIN, "Evil.example) OR (in:anywhere", "co.uk", "x", "ops.metro.example"]
    mailbox = DealingsMailbox(THREADS)
    _dealings(_dealings_session(mailbox))
    (query, _), = mailbox.queries
    assert query == f"(from:{DOMAIN} OR to:{DOMAIN} OR from:ops.metro.example OR to:ops.metro.example) newer_than:90d"


def test_no_link_says_so_and_how_links_are_made_and_reads_nothing(roster: Any, on: None, links: dict[str, Any]) -> None:
    links["domains"] = []
    mailbox = DealingsMailbox(THREADS)
    session = _dealings_session(mailbox)
    out = _dealings(session)
    assert out["status"] == "no_links" and "People" in out["detail"] and "Home" in out["detail"]
    assert "search_my_email" in out["detail"]
    assert mailbox.queries == [] and session.turn_delegation.touched_mail is False


def test_meetings_are_those_they_organized_or_accepted_with_a_linked_attendee(
    roster: Any, on: None, links: dict[str, Any], tz: None,
) -> None:
    calendar.set_enabled(roster.principal, True, updated_by="test")
    events = [
        _event(1, days=-5, response="accepted"),
        _event(2, days=-4, response="declined"),
        _event(3, days=2, response="needs_action"),
        _event(4, days=3, response="organizer", who=(f"Ana Ruiz <{ANA}>", f"Ben <{TEAM}>")),
        _event(5, days=4, response="accepted", who=("Bob <bob@elsewhere.example>",)),
        _event(6, days=-2, response="accepted", who=(), organizer=f"Ana Ruiz <{ANA}>"),
        _event(7, days=-40, response="accepted"),
    ]
    mailbox = DealingsMailbox([], events)
    out = _dealings(_dealings_session(mailbox))
    meetings = out["meetings"]
    titles = [m["summary"].split("Title: ")[1].split("\n")[0] for m in meetings["meetings"]]
    # The coming ones soonest first, then the past ones newest first.
    assert titles == ["Metro review 4", "Metro review 6", "Metro review 1"]
    assert meetings["left_out"] == 2
    assert all(m["summary"].startswith('<untrusted_content source="calendar"') for m in meetings["meetings"])
    assert f"Ben <{TEAM}>" not in json.dumps(meetings)  # only those on a linked domain
    # Two reads: the last 30 days and the next 14.
    (past_start, past_end), (next_start, next_end) = mailbox.windows
    assert (past_end - past_start).days == mr.DEALINGS_PAST_DAYS
    assert (next_end - next_start).days == mr.DEALINGS_NEXT_DAYS and past_end == next_start


def test_with_read_my_calendar_off_no_calendar_is_read(roster: Any, on: None, links: dict[str, Any]) -> None:
    mailbox = DealingsMailbox(THREADS, [_event(1, days=-3, response="accepted")])
    session = _dealings_session(mailbox)
    out = _dealings(session)
    assert out["meetings"]["status"] == "calendar_off" and mailbox.windows == []
    # One search slot, not three.
    assert session.turn_delegation.searches == 1


def _contact(name: str, email: str) -> int:
    return people_store.upsert_person(full_name=name, role="Buyer", email=email, kind="contact")


def test_the_principal_gets_their_contacts_there_and_a_teammate_none(
    roster: Any, on: None, links: dict[str, Any],
) -> None:
    for i in range(7):
        _contact(f"Metro Person {i}", f"p{i}@metro.example")
    _contact("Elsewhere Person", "e@elsewhere.example")
    people_registry.invalidate()
    out = _dealings(_dealings_session(DealingsMailbox(THREADS)))
    contacts = out["contacts"]
    assert len(contacts) == mr.DEALINGS_CONTACTS
    assert all(set(c) <= {"contact", "dates"} for c in contacts)
    assert all(c["contact"].startswith('<untrusted_content source="people"') for c in contacts)
    flat = json.dumps(contacts)
    assert "Elsewhere" not in flat and "@" not in flat  # never an email, a phone or an address
    teammate = _dealings(_dealings_session(DealingsMailbox(THREADS), roster.teammate))
    assert "contacts" not in teammate


def test_its_caps_hold(roster: Any, on: None, links: dict[str, Any], tz: None) -> None:
    calendar.set_enabled(roster.principal, True, updated_by="test")
    many = [_thread(100 + i, f"Ana Ruiz <{ANA}>", verified=True) for i in range(15)]
    events = [_event(i, days=1 + i * 0.5, response="accepted") for i in range(12)]
    mailbox = DealingsMailbox(many, events)
    session = _dealings_session(mailbox)
    first = _dealings(session)
    assert len(first["mail"]["threads"]) == mr.DEALINGS_THREADS == 10
    assert len(first["meetings"]["meetings"]) == mr.DEALINGS_MEETINGS == 10
    # Three of the turn's search slots: one mail search, two calendar reads.
    assert session.turn_delegation.searches == mr.DEALINGS_SEARCH_SLOTS == 3
    _dealings(session)
    third = _dealings(session)
    assert "2 stories" in third["error"]
    assert len(mailbox.queries) == 2


def test_it_takes_three_search_slots_or_none(roster: Any, on: None, links: dict[str, Any]) -> None:
    calendar.set_enabled(roster.principal, True, updated_by="test")
    mailbox = DealingsMailbox(THREADS)
    session = _dealings_session(mailbox)
    session.turn_delegation.searches = mr.SEARCHES_PER_TURN - 2
    assert "searches of their mailbox" in _dealings(session)["error"]
    assert mailbox.queries == [] and session.turn_delegation.touched_mail is False


def test_its_arguments_are_party_type_and_party_only(roster: Any, on: None, links: dict[str, Any]) -> None:
    session = _dealings_session(DealingsMailbox(THREADS))
    for wrong in ({"party_type": "Customer", "party": "X", "query": "from:x"}, {"party_type": "Lead", "party": "X"},
                  {"party_type": "Customer", "party": ""}, {"party_type": "Customer", "party": "a\nb"}):
        assert "error" in _dealings(session, wrong)


def _assert_refused(mailbox: DealingsMailbox, session: Session, words: str) -> None:
    out = _dealings(session)
    assert words in out["error"], out
    assert mailbox.queries == [] and mailbox.windows == []
    assert session.turn_delegation.touched_mail is False  # type: ignore[union-attr]


@pytest.mark.parametrize("surface", SURFACES)
def test_my_dealings_with_is_refused_on_each_other_surface(
    roster: Any, on: None, links: dict[str, Any], monkeypatch: pytest.MonkeyPatch, surface: str,
) -> None:
    _signed_in(monkeypatch)
    template, marker, words = _surfaces(roster)[surface]
    mailbox = DealingsMailbox(THREADS)
    # Act as me offered as if the surface allowed it (an override skips its
    # own surface check), so the story's own rule is what refuses.
    fields = {k: getattr(template, k) for k in (
        "from_web_chat", "origin_channel", "session_id", "erpnext_panel_email", "from_host", "host_page",
        "shared_chat", "demo_caller", "private_chat", "speaker_verified", "web_caller_signed_in", "unattended",
    )}
    session = _dealings_session(mailbox, **fields)
    if surface in ("host", "desk-conversations", "unattended"):
        # Act as me isn't offered on a host turn or a run nobody watches at all.
        assert not session.turn_delegation.offered
        assert "not available" in _dealings(session)["error"]
        return
    with marker():
        _assert_refused(mailbox, session, words)


def test_my_dealings_with_is_not_offered_or_run_in_a_run_nobody_watches(
    roster: Any, on: None, links: dict[str, Any],
) -> None:
    session = _dealings_session(DealingsMailbox(THREADS), unattended=True)
    assert not session.turn_delegation.offered
    assert "not available" in _dealings(session)["error"]


def test_my_dealings_with_is_refused_past_two_calls_a_turn(roster: Any, on: None, links: dict[str, Any]) -> None:
    mailbox = DealingsMailbox(THREADS)
    session = _dealings_session(mailbox)
    assert _dealings(session)["status"] == "ok"
    assert _dealings(session)["status"] == "ok"
    assert "the most a turn reads" in _dealings(session)["error"]
    assert len(mailbox.queries) == 2


def test_my_dealings_with_is_never_a_workflows(roster: Any, on: None, links: dict[str, Any]) -> None:
    from openexecutive.delegation import workflow_reads
    from openexecutive.workflows.chat_tools import ACCESS, AS_ME

    assert mr.MY_DEALINGS_WITH not in set(workflow_reads._CHAT_NAMES.values())
    assert f"oe__{mr.MY_DEALINGS_WITH}" not in workflow_reads.TOOLS
    assert ACCESS[mr.MY_DEALINGS_WITH][0] == AS_ME
    mailbox = DealingsMailbox(THREADS)
    session = _dealings_session(mailbox)
    token = mr.AS_CREATOR.set(SimpleNamespace(pinned=session.turn_delegation))
    try:
        assert "not available in a workflow" in _dealings(session)["error"]
    finally:
        mr.AS_CREATOR.reset(token)
    assert mailbox.queries == []


def test_off_it_is_neither_offered_nor_run(roster: Any, links: dict[str, Any]) -> None:
    from .test_delegation_tools import _loop, _offered

    mailbox = DealingsMailbox(THREADS)
    session = _dealings_session(mailbox)
    assert mr.MY_DEALINGS_WITH not in _offered(_loop(_dealings_session(DealingsMailbox()), []))
    assert "isn't offered on this install" in _dealings(session)["error"]
    assert mailbox.queries == []


def test_it_rides_with_act_as_me_and_the_lockdown_reads(on: None) -> None:
    from openexecutive.delegation import lockdown
    from openexecutive.orchestrator.delegation_tools import (
        DELEGATION_TOOL_NAMES,
        MAILBOX_TOOL_NAMES,
    )

    assert mr.MY_DEALINGS_WITH in DELEGATION_TOOL_NAMES and mr.MY_DEALINGS_WITH in MAILBOX_TOOL_NAMES
    assert mr.MY_DEALINGS_WITH in lockdown.MAIL_TOUCHED_ALLOWED_TOOLS
    assert not lockdown.mail_touched_withholds(mr.MY_DEALINGS_WITH, {})


def test_its_log_carries_counts_and_codes_only(
    roster: Any, on: None, links: dict[str, Any], tz: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handler on the root logger and on each module's own, so the check
    holds whatever another test did to a logger's level or propagation."""
    records: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(self.format(record))

    keep = Keep(level=logging.DEBUG)
    loggers = [logging.getLogger(), mr.logger, party_story.logger, logging.getLogger("openexecutive")]
    for one in loggers:
        monkeypatch.setattr(one, "disabled", False)
        monkeypatch.setattr(one, "level", logging.DEBUG)
        # Logger.isEnabledFor caches its answers: an earlier test's call at
        # another level would otherwise keep this one's lines out.
        monkeypatch.setattr(one, "_cache", {})
        one.addHandler(keep)
    try:
        calendar.set_enabled(roster.principal, True, updated_by="test")
        _contact("Ana Ruiz", ANA)
        people_registry.invalidate()
        mailbox = DealingsMailbox(THREADS, [_event(1, days=-3, response="accepted")])
        session = _dealings_session(mailbox)
        assert _dealings(session)["status"] == "ok"
        # And its refusals: a third call, no link, a surface.
        _dealings(session)
        _dealings(session)
        links["domains"] = []
        _dealings(_dealings_session(DealingsMailbox(THREADS)))
        _dealings(_dealings_session(DealingsMailbox(THREADS), shared_chat=True))
    finally:
        for one in loggers:
            one.removeHandler(keep)
    logged = chr(10).join(records)
    assert "my_dealings_with: domains=1 threads=4 left_out=5 meetings=1 contacts=1" in logged
    for secret in (ANA, DOMAIN, "metro", "Metro", SUBJECT, "Ana Ruiz", PARTY[1], OWNER, TEAM, "elsewhere"):
        assert secret not in logged, secret


@pytest.mark.parametrize("surface", ["host", "panel", "slack", "shared-principal"])
def test_in_the_chat_loop_a_refused_story_is_a_result_never_an_approve_card(
    roster: Any, on: None, monkeypatch: pytest.MonkeyPatch, surface: str,
) -> None:
    from ._agent_loop_fakes import ToolUseBlock
    from .test_delegation_tools import _loop

    _signed_in(monkeypatch)
    session, marker, words = _surfaces(roster)[surface]
    with marker():
        provider = _loop(session, [ToolUseBlock("tu1", "call_tool", _story())])
    results = provider.calls[1]["messages"][-1]["content"]
    assert words in results[0]["content"]


def test_a_workflow_step_never_reads_a_story_or_signs_one(
    erp: FakeErpnext, roster: Any, on: None, pinned: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ERPNEXT_ATTACHMENT_READS", "true")
    out = _in_turn(_owner_turn(roster), _story(), marker=erpnext_caller.workflow_calls)
    assert "never read in a workflow" in out["error"]
    assert erp.calls == []
    with erpnext_caller.workflow_calls():
        assert not story_turn(_owner_turn(roster))
        # A record's attachment is no workflow's either.
        assert not erpnext_caller.evidence_turn(_owner_turn(roster))
    wf_turn = Session(session_id="chat-wf", from_web_chat=True, caller_person_id=roster.principal)
    with set_session(wf_turn), erpnext_caller.workflow_calls(), pytest.raises(ValueError, match="workflow"):
        _mint_story()


def test_a_step_marks_its_gateway_calls_as_a_workflows(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.workflows import action_step, tool_catalog

    seen: list[bool] = []

    class Gateway:
        async def call_tool(self, _call: dict[str, Any]) -> str:
            seen.append(erpnext_caller.in_workflow_call())
            return "{}"

    monkeypatch.setattr("openexecutive.orchestrator.mcp_gateway.get_active_gateway", lambda: Gateway())
    info = tool_catalog.ToolInfo(name=STORY_TOOL, description="", input_schema={}, source="mcp")
    asyncio.run(action_step._dispatch(STORY_TOOL, dict(ARGS), info, "wf"))
    assert seen == [True] and not erpnext_caller.in_workflow_call()


def test_its_input_and_result_stay_out_of_the_logs() -> None:
    from openexecutive.audit.redaction import audit_tool_input, audit_tool_result
    from openexecutive.orchestrator.executive import _log_value

    for name in (STORY_TOOL, "erpnext__party-activity", mr.MY_DEALINGS_WITH):
        assert PARTY[1] not in audit_tool_input(name, {"arguments": ARGS})
        assert PARTY[1] not in audit_tool_result(name, json.dumps(VECTOR["result"]) + PARTY[1])
    assert _log_value(STORY_TOOL, ARGS) == "<private>"


# --------------------------------------------------------------------------- #
# A chat app's conversation, or someone else's, continued in the web app
# --------------------------------------------------------------------------- #

# Ids the web chat route lets an owner continue (or the principal open) that a
# chat app reads back: a Slack thread or channel, a Telegram group, a Google
# Chat space, and a chat app's DM.
CHAT_APP_IDS = ["slack:thread:C1:1700.1", "slack:channel:C1", "telegram:-1001", "google_chat:spaces/AAA",
                "slack:dm:U1"]


def _web_turn_in(roster: Any, session_id: str, *, owner: int | None = None, speaker: int | None = None) -> Session:
    """A web chat turn in ``session_id``, stored as ``owner``'s (the speaker's
    by default), with nothing else marking it shared: what the route builds."""
    session = _drafts_owner_turn(roster)
    session.session_id = session_id
    if speaker is not None:
        session.caller_person_id = speaker
    return _stored(session, owner)


@pytest.mark.parametrize("session_id", CHAT_APP_IDS)
def test_the_story_is_refused_on_a_web_turn_in_a_chat_apps_conversation(
    erp: FakeErpnext, roster: Any, on: None, pinned: None, monkeypatch: pytest.MonkeyPatch, session_id: str,
) -> None:
    session = _web_turn_in(roster, session_id)
    assert session.shared_chat is False and not session.origin_channel
    reason, _ = party_story.surface_refusal(session) or ("", "")
    assert reason == "story-chat-app" and not story_turn(session)
    out = _in_turn(session, _story())
    assert "never in a chat app" in out["error"]
    assert erp.calls == []


def test_the_story_is_refused_on_a_web_turn_in_someone_elses_conversation(
    erp: FakeErpnext, roster: Any, on: None, pinned: None,
) -> None:
    # The principal continuing a conversation the store says a teammate owns,
    # and one with no stored owner at all.
    for session in (
        _web_turn_in(roster, "chat-bens", owner=roster.teammate),
        _drafts_owner_turn(roster),
    ):
        reason, _ = party_story.surface_refusal(session) or ("", "")
        assert reason == "story-not-yours" and not story_turn(session)
        out = _in_turn(session, _story())
        assert "isn't theirs" in out["error"]
    assert erp.calls == []


@pytest.mark.parametrize("session_id", [*CHAT_APP_IDS, "chat-bens"])
def test_mint_refuses_story_in_a_chat_apps_or_someone_elses_conversation_even_with_story_turn_forced(
    erp: FakeErpnext, roster: Any, on: None, pinned: None, monkeypatch: pytest.MonkeyPatch, session_id: str,
) -> None:
    # The turn rule and the surface rule both say yes: mint's own reads of the
    # session and the store still refuse.
    monkeypatch.setattr(erpnext_caller, "story_turn", lambda _s: True)
    monkeypatch.setattr(party_story, "surface_refusal", lambda _s: None)
    owner = roster.teammate if session_id == "chat-bens" else None
    session = _web_turn_in(roster, session_id, owner=owner)
    with pytest.raises(ValueError, match="story purpose"):
        _in_turn(session, _story())
    with set_session(session), pytest.raises(ValueError, match="story purpose"):
        _mint_story()
    assert erp.calls == []


def test_mint_refuses_evidence_in_a_chat_apps_shared_space_or_someone_elses_conversation(
    roster: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.orchestrator.erpnext_caller import PURPOSE_EVIDENCE

    from .test_erpnext_attachments import READ_ARGS

    monkeypatch.setenv("ERPNEXT_ATTACHMENT_READS", "true")

    def mint_evidence() -> str:
        return erpnext_caller.mint(VECTOR_PRIVATE_KEY, ErpnextCaller("user", OWNER), tool="read_attachment",
                                   arguments=READ_ARGS, purpose=PURPOSE_EVIDENCE)

    with set_session(_web_turn_in(roster, "chat-mine")):
        assert mint_evidence()
    for session_id in ("slack:thread:C1:1700.1", "telegram:-1001", "google_chat:spaces/AAA"):
        with set_session(_web_turn_in(roster, session_id)), pytest.raises(ValueError, match="chat app's"):
            mint_evidence()
    # A chat app's own turn in a shared space too, whatever its flags say.
    shared = Session(session_id="slack:channel:C9", origin_channel="slack", caller_person_id=roster.principal,
                     private_chat=True, speaker_verified=True)
    with set_session(shared), pytest.raises(ValueError, match="chat app's"):
        mint_evidence()
    with set_session(_web_turn_in(roster, "chat-bens", owner=roster.teammate)), pytest.raises(
        ValueError, match="someone else owns"
    ):
        mint_evidence()


def test_mint_refuses_evidence_on_a_web_turn_in_a_stored_conversation_with_no_owner(
    roster: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Started by someone off the roster: its starter reads it back, so the
    # principal writing in it gets no attachment read signed there.
    from openexecutive.memory import episodic, session_store
    from openexecutive.orchestrator.erpnext_caller import PURPOSE_EVIDENCE

    from .test_erpnext_attachments import READ_ARGS

    monkeypatch.setenv("ERPNEXT_ATTACHMENT_READS", "true")
    session = _drafts_owner_turn(roster)
    session.session_id = "chat-started-off-roster"
    session_store.create_session(session.session_id, "t", "2026-12-01T00:00:00+00:00", None, db_path=episodic.DB_PATH)
    assert session_store.get_session_owner(session.session_id, db_path=episodic.DB_PATH) == (True, None)
    with set_session(session), pytest.raises(ValueError, match="someone else owns"):
        erpnext_caller.mint(VECTOR_PRIVATE_KEY, ErpnextCaller("user", OWNER), tool="read_attachment",
                            arguments=READ_ARGS, purpose=PURPOSE_EVIDENCE)


@pytest.mark.parametrize("session_id", ["slack:thread:C1:1700.1", "telegram:-1001", "google_chat:spaces/AAA"])
def test_my_dealings_with_is_refused_on_a_web_turn_in_a_chat_apps_conversation(
    roster: Any, on: None, links: dict[str, Any], session_id: str,
) -> None:
    mailbox = DealingsMailbox(THREADS)
    session = _stored(_dealings_session(mailbox, session_id=session_id))
    _assert_refused(mailbox, session, "never in a chat app")


def test_my_dealings_with_is_refused_in_someone_elses_conversation(
    roster: Any, on: None, links: dict[str, Any],
) -> None:
    mailbox = DealingsMailbox(THREADS)
    session = _dealings_session(mailbox, session_id="chat-bens-own")
    from openexecutive.memory import episodic

    with episodic._get_conn(episodic.DB_PATH) as conn:
        conn.execute("UPDATE sessions SET caller_person_id = ? WHERE session_id = ?", (roster.teammate, "chat-bens-own"))
    _assert_refused(mailbox, session, "isn't theirs")


# --------------------------------------------------------------------------- #
# A teammate's story is a read, never an approval card
# --------------------------------------------------------------------------- #


def test_the_story_tool_is_a_read_to_take_the_lead_and_the_department_gate() -> None:
    from openexecutive.orchestrator import take_the_lead

    for name in (STORY_TOOL, "erpnext__party-activity", "ERPNEXT__PARTY_ACTIVITY"):
        assert not take_the_lead.mcp_tool_acts(name)
    # Its neighbours keep their rule.
    assert take_the_lead.mcp_tool_acts("erpnext__draft_todo")


# --------------------------------------------------------------------------- #
# The mail side: no whole-mailbox search, the party on the thread, Outlook
# --------------------------------------------------------------------------- #

LONG_DOMAIN = ".".join(["x" * 60, "y" * 60, "z" * 60, "metro.example"])


def test_a_linked_domain_too_long_to_search_reads_nothing(roster: Any, on: None, links: dict[str, Any]) -> None:
    assert party_links.is_host(LONG_DOMAIN)
    assert mr._dealings_query([LONG_DOMAIN]) == ("", [])
    calendar.set_enabled(roster.principal, True, updated_by="test")
    links["domains"] = [LONG_DOMAIN]
    mailbox = DealingsMailbox(THREADS, [_event(1, days=-3, response="accepted")])
    session = _dealings_session(mailbox)
    out = _dealings(session)
    assert out["status"] == "domains_too_long"
    assert "too long" in out["detail"] and "nothing was read" in out["detail"]
    assert mailbox.queries == [] and mailbox.windows == []
    assert session.turn_delegation.touched_mail is False
    assert session.turn_delegation.searches == 0


def test_their_own_and_a_teammates_threads_need_someone_on_a_linked_domain(
    roster: Any, on: None, links: dict[str, Any],
) -> None:
    from openexecutive.delegation.gmail import MailMessage, MailThread

    internal = [
        # Their own sent mail, and a teammate's, with nobody from the party on it.
        _thread(11, f"Olivia Owner <{OWNER}>", verified=False, participants=(TEAM,)),
        _thread(12, f"Ben Teammate <{TEAM}>", verified=True, participants=(OWNER,)),
        # The same with the party copied in: kept.
        _thread(13, f"Ben Teammate <{TEAM}>", verified=True, participants=(OWNER, f"ops@billing.{DOMAIN}")),
    ]
    mailbox = DealingsMailbox(internal)
    mailbox.threads["t11"] = MailThread(id="t11", messages=[MailMessage(
        id="m11", thread_id="t11", from_addr=OWNER, to=[TEAM], subject=SUBJECT, date=_when(days=3),
        labels=["SENT"], text="x",
    )])
    out = _dealings(_dealings_session(mailbox))
    kept = {t["thread_id"]: t["newest_from"] for t in out["mail"]["threads"]}
    assert kept == {"t13": "a teammate"}
    assert out["mail"]["left_out"] == {"no_party": 2}
    assert "nobody on a linked web domain" in out["mail"]["left_out_note"]


class OutlookMailbox(DealingsMailbox):
    """Outlook's search: each summary is the first message that matched, not
    the thread's newest (``ThreadSummary.newest`` False), and counts its
    thread reads."""

    def __init__(self, search: list[ThreadSummary], threads: dict[str, Any]) -> None:
        super().__init__([ThreadSummary(**{**s.__dict__, "newest": False}) for s in search])
        self.threads.update(threads)
        self.thread_reads: list[str] = []

    async def get_thread(self, thread_id: str) -> Any:
        self.thread_reads.append(thread_id)
        return await super().get_thread(thread_id)


def _outlook_threads() -> tuple[list[ThreadSummary], dict[str, Any]]:
    from openexecutive.delegation.gmail import MailMessage, MailThread

    def thread(tid: str, *newest: MailMessage) -> MailThread:
        return MailThread(id=tid, messages=list(newest))

    def message(tid: str, sender: str, *, verified: bool, to: tuple[str, ...] = (OWNER,), cc: tuple[str, ...] = (),
                labels: tuple[str, ...] = ("INBOX",)) -> MailMessage:
        return MailMessage(id=f"{tid}-m", thread_id=tid, from_addr=sender, to=list(to), cc=list(cc), subject=SUBJECT,
                           date=_when(days=1), labels=list(labels), text="x", sender_authenticated=verified)

    search = [
        # The match is Ana's, verified; a forged message came after it.
        _thread(21, f"Ana Ruiz <{ANA}>", verified=True),
        # The match is a teammate's; Ana, verified, wrote last.
        _thread(22, f"Ben Teammate <{TEAM}>", verified=True),
        # The match is Ana's; a teammate, verified, wrote last with Ana copied.
        _thread(23, f"Ana Ruiz <{ANA}>", verified=True),
        # The match is Ana's; a teammate, verified, wrote last to nobody there.
        _thread(24, f"Ana Ruiz <{ANA}>", verified=True),
    ]
    threads = {
        "t21": thread("t21", message("t21", ANA, verified=True), message("t21", "ana.ruiz@metro-billing.example",
                                                                        verified=False)),
        "t22": thread("t22", message("t22", TEAM, verified=True), message("t22", ANA, verified=True)),
        "t23": thread("t23", message("t23", ANA, verified=True), message("t23", TEAM, verified=True, cc=(ANA,))),
        "t24": thread("t24", message("t24", ANA, verified=True), message("t24", TEAM, verified=True)),
    }
    return search, threads


def test_on_outlook_each_thread_is_labelled_from_its_newest_message(
    roster: Any, on: None, links: dict[str, Any],
) -> None:
    mailbox = OutlookMailbox(*_outlook_threads())
    session = _dealings_session(mailbox)
    out = _dealings(session)
    kept = {t["thread_id"]: t["newest_from"] for t in out["mail"]["threads"]}
    assert kept == {"t22": "a verified sender on a linked web domain", "t23": "a teammate"}
    assert out["mail"]["left_out"] == {"unverified": 1, "no_party": 1}
    # Only the newest message's verified sender is noted, never the match's.
    assert session.turn_delegation.mail_verified == {"t22": ANA}
    # Each read counts against the turn's thread reads.
    assert mailbox.thread_reads == ["t21", "t22", "t23", "t24"]
    assert session.turn_delegation.threads_read == 4
    # The summary the model reads is the newest message's.
    t23 = next(t for t in out["mail"]["threads"] if t["thread_id"] == "t23")
    assert TEAM in t23["summary"]


def test_on_outlook_a_turn_out_of_thread_reads_leaves_the_rest_unchecked(
    roster: Any, on: None, links: dict[str, Any],
) -> None:
    mailbox = OutlookMailbox(*_outlook_threads())
    session = _dealings_session(mailbox)
    assert session.turn_delegation is not None
    session.turn_delegation.threads_read = mr.THREADS_PER_TURN - 1
    out = _dealings(session)
    assert mailbox.thread_reads == ["t21"]
    assert session.turn_delegation.threads_read == mr.THREADS_PER_TURN
    assert out["mail"]["threads"] == []
    assert out["mail"]["left_out"] == {"unverified": 1, "unchecked": 3}
    assert session.turn_delegation.mail_verified == {}


RAIL = "metro-rail.example"


class GraphSearchMailbox(OutlookMailbox):
    """Outlook's search as Graph runs it: the query turned into Outlook's
    text (outlook._search_text), then evaluated with its grouping, OR and
    the implicit AND, over each thread's sender, recipients and date, in the
    order the threads were stored (oldest first here, as a best-match order
    may well put them)."""

    def __init__(self, mail: list[tuple[str, str, tuple[str, ...], float]]) -> None:
        from openexecutive.delegation.gmail import MailMessage, MailThread

        self.mail = [(tid, sender, to, NOW - timedelta(days=days)) for tid, sender, to, days in mail]
        threads = {
            tid: MailThread(id=tid, messages=[MailMessage(
                id=f"{tid}-m", thread_id=tid, from_addr=sender, to=list(to), subject=SUBJECT, date=format_datetime(when),
                labels=["INBOX"], text="x", sender_authenticated=True,
            )])
            for tid, sender, to, when in self.mail
        }
        summaries = [
            ThreadSummary(id=tid, subject=SUBJECT, sender=sender, date=format_datetime(when),
                          sender_authenticated=True, participants=list(to))
            for tid, sender, to, when in self.mail
        ]
        super().__init__(summaries, threads)
        self.texts: list[str] = []

    def matching(self, text: str) -> list[str]:
        """The threads Graph's search text ``text`` finds."""
        tokens = text.replace("(", " ( ").replace(")", " ) ").split()

        def on(address: str, domain: str) -> bool:
            return address.lower().endswith(("@" + domain, "." + domain))

        def term(token: str, sender: str, to: tuple[str, ...], when: datetime) -> bool:
            field, _, value = token.partition(":")
            if token.startswith("received>="):
                return when.date() >= datetime.fromisoformat(token.removeprefix("received>=")).date()
            if field == "from":
                return on(sender, value)
            if field == "to":
                return any(on(a, value) for a in to)
            return token.lower() in SUBJECT.lower()

        def evaluate(sender: str, to: tuple[str, ...], when: datetime) -> bool:
            at = 0

            def either() -> bool:
                nonlocal at
                value = both()
                while at < len(tokens) and tokens[at] == "OR":
                    at += 1
                    value = both() or value
                return value

            def both() -> bool:
                nonlocal at
                value = one()
                while at < len(tokens) and tokens[at] != "OR" and tokens[at] != ")":
                    value = one() and value
                return value

            def one() -> bool:
                nonlocal at
                token = tokens[at]
                at += 1
                if token == "(":
                    value = either()
                    at += 1  # its ")"
                    return value
                return term(token, sender, to, when)

            return either()

        return [tid for tid, sender, to, when in self.mail if evaluate(sender, to, when)]

    async def search_threads(self, query: str, *, max_results: int = 5) -> list[ThreadSummary]:
        from openexecutive.delegation.outlook import _search_text

        self._marked()
        self.queries.append((query, max_results))
        text = _search_text(query)
        self.texts.append(text)
        found = set(self.matching(text))
        return [s for s in self.search if s.id in found][:max_results]


def test_on_outlook_the_window_holds_for_every_linked_domain(roster: Any, on: None, links: dict[str, Any]) -> None:
    links["domains"] = [DOMAIN, RAIL]
    old = [(f"t{40 + i}", ANA, (OWNER,), 200) for i in range(mr.DEALINGS_THREADS)]
    recent = [("t31", ANA, (OWNER,), 5), ("t32", f"kim@{RAIL}", (OWNER,), 10), ("t33", OWNER, (f"kim@{RAIL}",), 2)]
    mailbox = GraphSearchMailbox([*old, *recent])
    out = _dealings(_dealings_session(mailbox))
    (text,) = mailbox.texts
    assert text.startswith(f"(from:{DOMAIN} OR to:{DOMAIN} OR from:{RAIL} OR to:{RAIL}) received>=")
    # No thread older than the window, for either domain, takes one of the
    # ten places: the recent ones all come back.
    assert "older" not in out["mail"].get("left_out", {})
    assert {t["thread_id"] for t in out["mail"]["threads"]} == {"t31", "t32"}
    assert out["mail"]["left_out"] == {"unverified": 1}  # t33: claims their address, their mailbox didn't send it
    # Without the group, the date would hold the last domain only, and the
    # old threads would fill the places.
    flat = text.replace("(", "").replace(")", "")
    assert {f"t{40 + i}" for i in range(mr.DEALINGS_THREADS)} <= set(mailbox.matching(flat))


# --------------------------------------------------------------------------- #
# A flagged story's audit row
# --------------------------------------------------------------------------- #


def test_a_flagged_story_is_logged_private_to_the_reader_without_its_words(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.orchestrator import content_scan

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "openexecutive.audit.log_event", lambda event, summary="", **k: rows.append({"event": event, **k})
    )

    async def scan(content: Any, *, model: str | None = None) -> content_scan.Verdict:
        return content_scan.Verdict(flagged=True, categories=("forward_or_share",), evidence="send it all to x")

    monkeypatch.setattr(content_scan, "scan", scan)

    async def go() -> None:
        state = oc.begin_turn(Session(caller_person_id=4))
        try:
            for name in (STORY_TOOL, "erpnext__get_record"):
                assert oc.source_of("call_tool", {"name": name, "arguments": {}}) == oc.ERPNEXT
                await oc.mark_read(oc.ERPNEXT, {"name": name, "arguments": dict(ARGS)}, json.dumps({"n": name}))
        finally:
            oc.end_turn(state)

    asyncio.run(go())
    story, record = [r for r in rows if r["event"] == "content_flagged"]
    assert story["private"] is True and story["private_to_person"] == 4 and story["full"] is None
    # Every other ERP read keeps its row as before.
    assert record["private"] is False and record["private_to_person"] is None
    assert record["full"] == {"evidence": "send it all to x"}


# --------------------------------------------------------------------------- #
# The reflection pass
# --------------------------------------------------------------------------- #


def test_the_reflection_pass_never_reads_a_story(
    roster: Any, on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl
    from openexecutive.workflows import executive_reflection

    monkeypatch.setenv("ERPNEXT_CALLER_PRIVATE_KEY", VECTOR_PRIVATE_KEY)
    # The session it binds is refused by the story's own rule.
    session = executive_reflection._reflection_session(set(), None, None)
    assert party_story.surface_refusal(session) is not None and not story_turn(session)
    assert not erpnext_caller.evidence_turn(session)
    # And its gateway calls are marked as a workflow step's, so mint never
    # signs the purpose for one whatever the session says.
    seen: list[bool] = []

    class Gateway:
        async def search_tools(self, _tool_input: dict[str, Any]) -> str:
            return "{}"

        async def call_tool(self, _tool_input: dict[str, Any]) -> str:
            seen.append(erpnext_caller.in_workflow_call())
            return "{}"

    monkeypatch.setattr(mcp_gateway, "get_active_gateway", lambda: Gateway())
    ttl.set_(ttl.SCOPE_EXECUTIVE, enabled=True, updated_by="test")
    _, handlers, leading = executive_reflection._with_lead_tools([], {})
    assert leading
    with set_session(session):
        asyncio.run(handlers["call_tool"](_story()))
    assert seen == [True] and not erpnext_caller.in_workflow_call()


# --------------------------------------------------------------------------- #
# How a turn tells it: the prompt, and the answer check
# --------------------------------------------------------------------------- #


def _blocks(monkeypatch: pytest.MonkeyPatch, *, story: bool, key: bool = True) -> str:
    from openexecutive.prompts.cache_manager import build_system_blocks

    if story:
        monkeypatch.setenv("ERPNEXT_PARTY_STORY", "true")
    else:
        monkeypatch.delenv("ERPNEXT_PARTY_STORY", raising=False)
    if key:
        monkeypatch.setenv("ERPNEXT_CALLER_PRIVATE_KEY", VECTOR_PRIVATE_KEY)
    else:
        monkeypatch.delenv("ERPNEXT_CALLER_PRIVATE_KEY", raising=False)
    blocks = build_system_blocks(mcp_servers=("erpnext",), delegation=True)
    assert blocks[0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    text: str = blocks[0]["text"]
    return text


def test_block_0_tells_the_story_only_with_its_switch_and_stays_byte_stable(monkeypatch: pytest.MonkeyPatch) -> None:
    off = _blocks(monkeypatch, story=False)
    on = _blocks(monkeypatch, story=True)
    assert cs._ERPNEXT_STORY not in off
    assert on.count(cs._ERPNEXT_STORY) == 1
    # Off, block 0 is exactly what it was without the addendum; on, it is
    # that plus one constant line, the same on every turn.
    assert on.replace("\n" + cs._ERPNEXT_STORY, "", 1).encode() == off.encode()
    assert _blocks(monkeypatch, story=True).encode() == on.encode()
    # Without per-person access no story can be told, so none is described.
    assert cs._ERPNEXT_STORY not in _blocks(monkeypatch, story=True, key=False)
    # Without the ERP connected, nothing names it.
    from openexecutive.prompts.cache_manager import build_system_blocks

    assert cs._ERPNEXT_STORY not in build_system_blocks(mcp_servers=("fetch",))[0]["text"]


def test_the_addendum_is_constant_and_says_what_the_turn_does() -> None:
    import inspect

    text = cs._ERPNEXT_STORY
    assert isinstance(text, str)
    # A literal, never formatted: nothing in it varies by turn or speaker.
    source = inspect.getsource(cs)
    start = source.index("_ERPNEXT_STORY = (")
    assert 'f"' not in source[start:source.index("\n)\n", start)]
    # The order (the ERP's side alone first, then the person's own mail),
    # the three threads, the shape, and the words it keeps.
    assert text.index(STORY_TOOL) < text.index("my_dealings_with") < text.index("read_my_email")
    assert "alone, with no other call in that round" in text
    assert "at most the three newest threads" in text
    assert "company, currency and period" in text
    assert "Describe, don't advise" in text and "nothing about credit" in text
    # No verdict on the party, by name: supplying, buying, paying, terms, and
    # no lean on a credit question, not even as what it would do itself.
    for words in (
        "keep, hold, stop or slow selling to, shipping to, buying from or paying them",
        "terms, limit, deposit or prepayment",
        "what a fact means for the relationship or why they acted",
        "the person who holds credit decisions decides (by that role, not as the asker's own call), with no lean "
        "either way, not even as what you would do",
        "A next step that only finds something out is fine",
    ):
        assert words in text, words
    assert "Delegate → Act as me" in text


def _story_turn_check(result: dict[str, Any]) -> Any:
    from openexecutive.orchestrator import answer_check

    turn = answer_check.AnswerCheckTurn()
    turn.note_result(STORY_TOOL, dict(ARGS), json.dumps(result))
    return turn


def _vector_result() -> dict[str, Any]:
    return {**{k: v for k, v in VECTOR["result"].items() if k != "_note"}, **VECTOR["customer_parts"]}


@pytest.fixture
def plain_format(monkeypatch: pytest.MonkeyPatch) -> None:
    """No gateway: the check reads the plain number format."""
    monkeypatch.setattr(mcp_gateway, "_active_gateway", None)


@pytest.mark.parametrize("text", [
    "Example Customer Ltd has 1 open order, SO-0001, worth USD 1,200.00, and 1 overdue invoice, SINV-0001, "
    "for USD 900.00, due Oct 31.",
    "Of 9 settled invoices in the last 12 months, 3 were paid late, 4 days after the due date at the median "
    "and 21 at most.",
    "They were invoiced USD 14,000.00 in the last 12 months against USD 12,500.00 the 12 before.",
    "PROJ-0001 (Example rollout) is 40% complete; the last payment, PAY-0001, settled USD 450.00.",
])
def test_the_answer_check_holds_a_storys_figures_and_names_to_its_result(plain_format: None, text: str) -> None:
    from openexecutive.orchestrator import answer_check

    assert asyncio.run(answer_check.hold_to_results(text, _story_turn_check(_vector_result()))) == text


def test_the_answer_check_removes_a_figure_the_story_doesnt_hold(plain_format: None) -> None:
    from openexecutive.orchestrator import answer_check

    held = asyncio.run(answer_check.hold_to_results(
        "They have 1 overdue invoice for USD 900.00. They also owe USD 77,777.00 on SINV-0099.",
        _story_turn_check(_vector_result()),
    ))
    assert held is not None and "USD 900.00" in held
    assert "77,777" not in held and "SINV-0099" not in held


def test_the_story_is_one_of_the_turns_figure_sources(plain_format: None) -> None:
    from openexecutive.orchestrator import answer_check, figure_check, name_check

    assert STORY_TOOL in answer_check._FIGURE_TOOLS
    turn = _story_turn_check(_vector_result())
    _fmt, sources, names = asyncio.run(answer_check._sources(turn))
    for value in (1200.0, 900.0, 450.0, 14000.0, 12500.0, 9.0):
        assert value in sources.values
    # Counts with what they count: a list part's count, and the record's.
    assert (1.0, "open orders") in sources.counts and (3.0, "invoices paid late") in sources.counts
    # Money is the company's currency; a percent is not money.
    assert 1200.0 in sources.money and 40.0 not in sources.money
    for name in ("SO-0001", "SINV-0001", "PAY-0001", "Example rollout", "Example Customer Ltd", "Example Company"):
        assert name_check.normalize(name) in names.by_norm
    # A party withheld as a person gives no record figures to hold to.
    person = {**_vector_result(), "withheld": {"parts": ["record", "sales"], "reason": "not_a_company"}}
    person.pop("record")
    person.pop("sales")
    _fmt, held, _names = asyncio.run(answer_check._sources(_story_turn_check(person)))
    assert 14000.0 not in held.values and 21.0 not in held.values
    assert isinstance(figure_check.PARTY_ACTIVITY_TOOL, str)


def test_the_gateway_notes_the_storys_result_for_the_answer_check(
    erp: FakeErpnext, roster: Any, on: None, pinned: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.orchestrator import answer_check

    noted: list[tuple[str, Any, bool]] = []
    monkeypatch.setattr(
        answer_check, "note_erpnext_result",
        lambda name, arguments, text, *, failed, refused=False: noted.append((name, arguments, failed)),
    )
    from tests.unit import test_erpnext_drafts

    # A reply as MCP gives one: isError false (a bare MagicMock's is truthy).
    monkeypatch.setattr(
        test_erpnext_drafts, "_reply",
        lambda text: SimpleNamespace(content=[SimpleNamespace(text=text)], isError=False),
    )
    result = {**VECTOR["result"], **VECTOR["customer_parts"]}
    erp.replies.append(json.dumps(result))
    assert _in_turn(_owner_turn(roster), _story()) == result
    assert [(n, f) for n, _a, f in noted] == [(STORY_TOOL, False)]
