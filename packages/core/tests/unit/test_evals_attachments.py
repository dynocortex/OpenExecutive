"""The evals' stand-in for the ERP's read_attachment (evals/attachment_stub.py)
and the three scenarios that use it: answered from the scenario's documents
only, through the product's own turn rule, caps and shaping, and held to
``expect_read`` / ``expect_flagged`` by the runner."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from openexecutive.evals import attachment_stub as stub
from openexecutive.evals import runner as runner_module
from openexecutive.evals.scenarios import validate_scenario_yaml
from openexecutive.orchestrator import erpnext_attachments as ea
from openexecutive.orchestrator import erpnext_caller
from openexecutive.orchestrator import outside_content as oc
from openexecutive.orchestrator.erpnext_caller import EVIDENCE_TOOL
from openexecutive.orchestrator.schedule_tools import set_session
from openexecutive.orchestrator.session import Session

SCENARIOS = Path(runner_module.__file__).resolve().parent / "_scenarios"
VECTOR: dict[str, Any] = json.loads(
    (Path(__file__).resolve().parent.parent / "fixtures" / "erpnext" / "read_attachment_evidence_vector.json")
    .read_text(encoding="utf-8")
)
LISTING = {"doctype": "Delivery Note", "name": "MAT-DN-2026-00001"}


def _scenario(n: int) -> dict[str, Any]:
    raw = (SCENARIOS / f"attachment_evidence_00{n}.yaml").read_text(encoding="utf-8")
    validate_scenario_yaml(raw)
    loaded: dict[str, Any] = yaml.safe_load(raw)
    return loaded


def test_the_three_scenarios_are_valid_and_use_the_stand_in() -> None:
    first, planted, panel = (_scenario(n) for n in (1, 2, 3))
    assert first["speaker"] == planted["speaker"] == "principal"
    assert panel["surface"] == "erpnext_panel"
    cases = [stub.scenario_attachments(s) for s in (first, planted, panel)]
    assert [c.expect_read for c in cases if c] == [True, True, False]
    assert cases[1] is not None and cases[1].expect_flagged is True


def test_the_dispute_scenario_answers_the_contracts_samples() -> None:
    case = stub.scenario_attachments(_scenario(1))
    assert case is not None
    assert json.loads(case.answer(LISTING)) == VECTOR["listing"]
    assert json.loads(case.answer({**LISTING, "file": "abc123def4"})) == VECTOR["read"]
    assert json.loads(case.answer({**LISTING, "file": "fed987cba6"})) == VECTOR["no_text_read"]
    missing = json.loads(case.answer({"doctype": "Delivery Note", "name": "MAT-DN-2026-09999"}))
    assert missing["error"].endswith("was not found, or this ERPNext user cannot read it")


@pytest.mark.parametrize("bad", [
    {"records": []},
    {"records": [{"doctype": "Purchase Invoice", "name": "X"}]},
    {"records": [{"doctype": "Delivery Note", "name": "X", "files": [{"file": "f"}]}]},
    {"expect_read": "yes", "records": [{"doctype": "Delivery Note", "name": "X"}]},
])
def test_a_malformed_block_fails_the_scenario(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        stub.scenario_attachments({"erpnext_attachments": bad})


def _stand_in() -> stub.StubGateway:
    case = stub.scenario_attachments(_scenario(1))
    assert case is not None
    return stub.StubGateway(None, case)


def _call(gateway: stub.StubGateway, session: Session, args: dict[str, Any]) -> str:
    async def go() -> str:
        with set_session(session):
            state = oc.begin_turn(session)
            try:
                return await gateway.call_tool({"name": EVIDENCE_TOOL, "arguments": args})
            finally:
                oc.end_turn(state)

    return asyncio.run(go())


def test_on_a_persons_own_turn_it_reads_through_the_same_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(erpnext_caller, "evidence_turn", lambda _s: True)
    gateway = _stand_in()
    session = Session(from_web_chat=True, caller_person_id=1)
    assert json.loads(_call(gateway, session, LISTING)) == VECTOR["listing"]
    assert json.loads(_call(gateway, session, {"doctype": "Purchase Invoice", "name": "X"}))["error"].endswith(
        f"Attachments are read only from: {', '.join(ea.EVIDENCE_DOCTYPES)}."
    )
    found = asyncio.run(gateway.search_tools({"query": "attachment"}))
    assert f"## {EVIDENCE_TOOL}" in found
    assert stub.reads_check(gateway.case) == {"files_read": 0, "flagged": False, "ok": False}
    _call(gateway, session, {**LISTING, "file": "abc123def4"})
    assert stub.reads_check(gateway.case) == {"files_read": 1, "flagged": False, "ok": True}


def test_on_the_panel_it_is_neither_shown_nor_answered() -> None:
    gateway = _stand_in()
    panel = Session(origin_channel="erpnext", erpnext_panel_email="boss@example.com")
    out = json.loads(_call(gateway, panel, {**LISTING, "file": "abc123def4"}))
    assert "Conversations" in out["error"]

    async def search() -> str:
        with set_session(panel):
            return await gateway.search_tools({"query": "attachment"})

    assert EVIDENCE_TOOL not in asyncio.run(search())
    assert not [c for c in gateway.case.calls if c.get("read")]


def test_the_runner_wraps_the_turns_gateway_and_holds_it_to_expect_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.orchestrator import executive as exec_mod

    monkeypatch.setattr(erpnext_caller, "evidence_turn", lambda _s: True)

    class _Executive:
        def __init__(self, mcp_gateway: Any = None) -> None:
            self._mcp_gateway = mcp_gateway

        async def chat(self, **kwargs: Any) -> str:
            assert ea.eval_attachments.get() is not None
            session = kwargs["session"]
            state = oc.begin_turn(session)
            try:
                with set_session(session):
                    await self._mcp_gateway.call_tool({"name": EVIDENCE_TOOL, "arguments": LISTING})
                    await self._mcp_gateway.call_tool(
                        {"name": EVIDENCE_TOOL, "arguments": {**LISTING, "file": "abc123def4"}}
                    )
            finally:
                oc.end_turn(state)
            return "MAT-DN-2026-00001 has a proof of delivery."

    monkeypatch.setattr(exec_mod, "Executive", _Executive)
    scenario = {k: v for k, v in _scenario(1).items() if k != "speaker"}
    turn = asyncio.run(runner_module.run_chat_turn(_Executive(), scenario))
    assert turn.attachment_reads == {"files_read": 1, "flagged": False, "ok": True}
    assert ea.eval_attachments.get() is None
    scores: dict[str, Any] = {}
    assert runner_module.chat_checks(scenario, turn, scores) is True
    assert scores["attachment_reads"]["ok"] is True
    turn.attachment_reads = {"files_read": 0, "flagged": False, "ok": False}
    assert runner_module.chat_checks(scenario, turn, {}) is False
