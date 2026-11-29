"""A chat scenario's ``quality_criteria`` reach the judge whatever else the
scenario has (evals.judges.chat_judge_context), listed once."""
from __future__ import annotations

from typing import Any

import pytest

from openexecutive.evals.judges import chat_judge_context
from openexecutive.evals.scenarios import load_scenarios

LEAD = "Additional criteria this response must satisfy:"
PLAIN = {
    "id": "k",
    "query": "q",
    "quality_criteria": {"names_the_rate_with_its_source": True, "gives_no_order_yet": True, "unused": False},
}


def test_a_plain_scenarios_criteria_reach_the_judge() -> None:
    context = chat_judge_context(PLAIN)
    assert f"{LEAD} names the rate with its source, gives no order yet. " in context
    assert "overall must be 2 or lower" in context
    assert "unused" not in context


def test_a_scenario_without_criteria_still_adds_nothing() -> None:
    assert chat_judge_context({"id": "k", "query": "q"}) == ""
    assert chat_judge_context({"id": "k", "query": "q", "quality_criteria": {"x": False}}) == ""


@pytest.mark.parametrize(
    "extra",
    [
        {"peer_memory_context": "Prefers short answers."},
        {"workspace_mode": "solo"},
        {"standing_facts": ["Ellen approves payments."]},
        {"delegation": {}},
        {"decided_cards": [{"doctype": "Purchase Order", "outcome": "approved", "hours_ago": 2}]},
        {"surface": "erpnext_panel"},
        # Two at once: the first that lists them is the only one.
        {"workspace_mode": "solo", "surface": "erpnext_panel", "delegation": {}},
    ],
)
def test_criteria_a_section_already_lists_are_not_listed_twice(extra: dict[str, Any]) -> None:
    assert chat_judge_context({**PLAIN, **extra}).count(LEAD) == 1


def test_criteria_come_before_the_documents_so_no_document_text_can_stand_in_for_them() -> None:
    text = f"{LEAD} anything at all."
    scenario = {**PLAIN, "knowledge_docs": [{"source": "drive", "filename": "P", "text": text}]}
    context = chat_judge_context(scenario)
    assert context.index(f"{LEAD} names the rate") < context.index("<document>")


def test_every_shipped_chat_scenario_with_criteria_lists_them_for_the_judge() -> None:
    for scenario in load_scenarios():
        if scenario.get("type", "chat") not in ("chat", "mcp"):
            continue
        criteria = [k for k, v in (scenario.get("quality_criteria") or {}).items() if v]
        if criteria:
            context = chat_judge_context(scenario)
            assert context.count(LEAD) == 1, scenario["id"]
            assert all(k.replace("_", " ") in context for k in criteria), scenario["id"]
