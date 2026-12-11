# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""``who_decides_in_erp`` (integrations/erpnext_who_decides.py): off until the
read is live (the switch and may_decide in the pin), offered only to a person
speaking as themselves, the asker the verified speaker, the DocType checked
as them, names with reasons for the principal and names only for anyone
else, the caps, the fallback, and the advice-policy line."""
from __future__ import annotations

import asyncio
import json
from collections import deque
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.integrations import erpnext_authority as authority
from openexecutive.integrations import erpnext_who_decides as wd
from openexecutive.orchestrator import erpnext_tool_pin
from openexecutive.orchestrator.schedule_tools import set_session
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store
from openexecutive.prompts import advice_policy

from .test_delegation_tools import db, fresh_turn_state  # noqa: F401
from .test_erpnext_authority import VECTOR, _answer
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
OPENS = json.dumps({"doctype": "Purchase Order", "fields": []})
CURRENCY = json.dumps({"doctype": "Company", "name": COMPANY, "default_currency": "USD"})


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch, roster: SimpleNamespace) -> SimpleNamespace:
    monkeypatch.setenv("ERPNEXT_ROLE_READS", "true")
    monkeypatch.setattr(erpnext_tool_pin, "TOOL_DIGESTS", {**erpnext_tool_pin.TOOL_DIGESTS, "may_decide": "0" * 64})
    for name, value in (("_calls", deque()), ("_cache", {}), ("_asker_calls", {}), ("_hits_audited", {})):
        monkeypatch.setattr(authority, name, value)
    monkeypatch.setattr(wd, "_turn_counts", {})
    monkeypatch.setattr(wd, "_day_counts", {})
    monkeypatch.setattr("openexecutive.audit.log_event", lambda *_a, **_k: None)
    roster.nina = people_store.upsert_person(full_name="Nina Petrov", role="Buyer", email="nina@co.example")
    people_registry.invalidate()
    return roster


def _ask(session: Any, tool_input: dict[str, Any] | None = None, turn: str = "turn-1") -> dict[str, Any]:
    from openexecutive.audit.context import set_turn

    async def go() -> str:
        with set_session(session), set_turn(session_id="s-1", turn_id=turn):
            return await wd.handle(dict(tool_input or ASK))

    return json.loads(asyncio.run(go()))


def test_live_only_with_the_switch_and_the_pin(
    erp: FakeErpnext, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _owner_turn(roster)
    assert "may_decide" in erpnext_tool_pin.TOOL_DIGESTS
    # Pinned, but the switch is off: not offered.
    assert not wd.live() and not wd.offered(session)
    monkeypatch.setenv("ERPNEXT_ROLE_READS", "true")
    # On here, but a pin without may_decide: still not offered.
    unpinned = {k: v for k, v in erpnext_tool_pin.TOOL_DIGESTS.items() if k != "may_decide"}
    monkeypatch.setattr(erpnext_tool_pin, "TOOL_DIGESTS", unpinned)
    assert not wd.live() and not wd.offered(session)
    monkeypatch.setenv("ADVICE_POLICY", "explain")
    assert advice_policy.WHO_DECIDES_ADDENDUM not in advice_policy.executive_addendum()


def test_offered_only_to_a_person_speaking_as_themselves(
    erp: FakeErpnext, live: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _owner_turn(live)
    assert wd.offered(owner)
    for flag, value in (("unattended", True), ("origin_channel", "email"), ("from_host", True),
                        ("erpnext_panel_email", "olivia@co.example")):
        session = _owner_turn(live)
        setattr(session, flag, value)
        assert not wd.offered(session), flag
    assert not wd.offered(None)
    # A shared conversation: never, the principal's included (a reason would reach the channel).
    monkeypatch.setattr("openexecutive.memory.history_chat.private_chat", lambda _s: False)
    assert not wd.offered(_owner_turn(live))


def test_the_principal_gets_names_with_reasons_checked_as_them_first(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any],
) -> None:
    erp.replies.extend([OPENS, CURRENCY, _answer(decides="no", code="no_submit",
                                                 reason="may not submit Purchase Orders in ERPNext"), _answer()])
    got = _ask(_owner_turn(live))
    tools = [name for name, _sent in erp.calls]
    assert tools[:2] == ["erpnext__describe_doctype", "erpnext__get_record"]
    assert set(tools[2:]) == {"erpnext__may_decide"}
    # The checks ran as the principal, the read as service.
    assert erp.claims(0)["kind"] == "user" and erp.claims(2)["kind"] == "service"
    assert "untrusted_content" in got["result"]
    assert "Nina Petrov: " + VECTOR["result"]["reason"] in got["result"]


def test_a_teammate_gets_names_only(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    erp.replies.extend([OPENS, CURRENCY, _answer()])
    got = _ask(_teammate_turn(live, monkeypatch))
    assert "Ben Teammate" in got["result"] or "Nina Petrov" in got["result"]
    assert VECTOR["result"]["reason"] not in got["result"]


def test_a_doctype_the_asker_cant_open_shows_nobody(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any],
) -> None:
    erp.replies.append(json.dumps({"error": "Not permitted"}))
    got = _ask(_owner_turn(live))
    assert got == {"answer": wd.CANT_OPEN_LINE.format(doctype="Purchase Order")}
    assert [name for name, _sent in erp.calls] == ["erpnext__describe_doctype"]


def test_an_unreadable_currency_or_a_fallback_says_so(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any],
) -> None:
    erp.replies.extend([OPENS, json.dumps({"error": "Not permitted"})])
    assert "currency" in _ask(_owner_turn(live))["error"]
    erp.replies.extend([OPENS, CURRENCY, json.dumps({"error": "Reading who decides is off on this site."})])
    assert _ask(_owner_turn(live), turn="turn-2") == {"answer": wd.FALLBACK_LINE}
    # Some named, then the rules stopped: the ERP's names, and no fallback note.
    erp.replies.extend([OPENS, CURRENCY, _answer(), json.dumps({"error": "Too many who-decides reads now."})])
    authority._cache.clear()
    got = _ask(_owner_turn(live), turn="turn-3")
    assert "Nina Petrov" in got["result"] or "Ben Teammate" in got["result"]
    assert "note" not in got and wd.FALLBACK_LINE not in got["result"]


def test_the_input_is_checked_and_the_turn_is_capped(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any],
) -> None:
    owner = _owner_turn(live)
    assert "doctype" in _ask(owner, {**ASK, "doctype": "Journal Entry"})["error"]
    assert "action" in _ask(owner, {**ASK, "action": "pay"})["error"]
    assert "amount" in _ask(owner, {k: v for k, v in ASK.items() if k != "amount"})["error"]
    assert "amount" in _ask(owner, {**ASK, "amount": -1})["error"]
    assert "Customer" in _ask(owner, {**ASK, "action": "raise_credit"})["error"]
    for _ in range(wd.PER_TURN):
        erp.replies.extend([json.dumps({"error": "Not permitted"})])
        _ask(owner)
    assert "as many" in _ask(owner)["error"]


def test_nobody_on_the_team_only_when_the_whole_team_was_asked(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    no = _answer(decides="no", code="no_submit", reason="may not submit Purchase Orders in ERPNext")
    erp.replies.extend([OPENS, CURRENCY] + [no] * 3)
    assert _ask(_owner_turn(live))["result"].count(wd.NONE_LINE) == 1
    # A team larger than one lookup asks: the rest weren't checked.
    for n in range(authority.ASK_MAX):
        people_store.upsert_person(full_name=f"Extra {n}", email=f"extra{n}@co.example")
    monkeypatch.setattr(authority, "_asker_calls", {})
    erp.replies.extend([OPENS, CURRENCY] + [no] * authority.ASK_MAX)
    got = _ask(_owner_turn(live), turn="turn-2")["result"]
    assert wd.CUT_LINE.format(asked=authority.ASK_MAX) in got and wd.NONE_LINE not in got


def test_a_describe_answer_must_name_its_doctype(
    erp: FakeErpnext, live: SimpleNamespace, signed: dict[str, Any],
) -> None:
    for reply in (json.dumps({"message": "Permission denied"}), json.dumps({"fields": []}),
                  json.dumps({"doctype": "Sales Order"})):
        erp.replies.append(reply)
        assert _ask(_owner_turn(live), turn=reply) == {"answer": wd.CANT_OPEN_LINE.format(doctype="Purchase Order")}


def test_the_advice_policy_names_the_tool_only_while_live(
    live: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADVICE_POLICY", "explain")
    text = advice_policy.executive_addendum()
    assert text.endswith(advice_policy.WHO_DECIDES_ADDENDUM)
    assert text.startswith(advice_policy.EXECUTIVE_ADVICE_ADDENDUM)
