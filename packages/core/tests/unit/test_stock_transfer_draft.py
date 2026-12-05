"""A transfer between two of the company's warehouses as an ERPNext draft
(a Material Transfer Stock Entry, oe_connector's draft_stock_transfer):
the fields a card may carry (integrations/erpnext_drafts.py)."""
from __future__ import annotations

from typing import Any

import pytest

from openexecutive.integrations import erpnext_drafts as drafts

TRANSFER: dict[str, Any] = {
    "company": "Aurora Components (Demo)",
    "from_warehouse": "Stores - ACD",
    "to_warehouse": "Denver Branch - ACD",
    "items": [{"item_code": "DEMO-LED-40", "qty": 30}],
}


@pytest.fixture(autouse=True)
def stock_entry_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERPNEXT_DRAFT_DOCTYPES", "ToDo,Material Request,Stock Entry")


def test_a_transfer_takes_its_warehouses_and_lines() -> None:
    got = drafts.check_fields("Stock Entry", {**TRANSFER, "remarks": " Top up Denver "})
    assert got == {**TRANSFER, "remarks": "Top up Denver"}
    assert drafts.DRAFT_TOOLS["Stock Entry"] == "erpnext__draft_stock_transfer"


@pytest.mark.parametrize(("change", "said"), [
    ({"to_warehouse": "Stores - ACD"}, "two different warehouses"),
    ({"stock_entry_type": "Material Issue"}, "takes only"),
    ({"posting_date": "2026-12-01"}, "takes only"),
    ({"items": []}, "list of"),
    ({"items": [{"item_code": "DEMO-LED-40", "qty": 0}]}, "positive"),
    ({"items": [{"item_code": "DEMO-LED-40", "qty": True}]}, "positive"),
    ({"items": [{"item_code": "DEMO-LED-40", "qty": 2_000_000}]}, "positive"),
    ({"items": [{"item_code": "DEMO-LED-40", "qty": 1, "basic_rate": 9}]}, "exactly item_code and qty"),
    ({"items": [{"item_code": "DEMO-LED-40", "qty": 1, "s_warehouse": "X"}]}, "exactly item_code and qty"),
    ({"items": [{"item_code": "DEMO-LED-40", "qty": 1}, {"item_code": "DEMO-LED-40", "qty": 2}]}, "one line per item"),
    ({"items": [{"item_code": f"I-{n}", "qty": 1} for n in range(21)]}, "At most 20"),
    ({"remarks": ["x"]}, "must be text"),
    ({"remarks": "x" * 1001}, "longer than"),
    ({"from_warehouse": ""}, "required"),
])
def test_a_transfer_refuses_anything_else(change: dict[str, Any], said: str) -> None:
    got = drafts.check_fields("Stock Entry", {**TRANSFER, **change})
    assert isinstance(got, str) and said in got, got


def test_a_transfer_is_offered_only_where_the_install_lists_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERPNEXT_DRAFT_DOCTYPES", "ToDo,Material Request")
    assert isinstance(drafts.check_fields("Stock Entry", TRANSFER), str)
    tool = drafts.propose_tool(("Material Request", "ToDo"))["description"]
    assert "Stock Entry fields" not in tool
    assert "Stock Entry fields" in drafts.propose_tool(("Stock Entry", "ToDo"))["description"]


def test_the_transfer_is_pinned_at_oe_connectors_definition() -> None:
    from openexecutive.orchestrator import erpnext_tool_pin as pin

    # oe_connector's draft_stock_transfer, draft_check with Stock Entry among
    # its DocTypes, and confirm_figure with stock_beyond_cover among its measures.
    assert pin.TOOL_DIGESTS["draft_stock_transfer"] == "bf965d56a70bb804bc657d4e2fbcdd4bf520af2640e9cef201ce127325de3230"
    # draft_check lists Stock Entry; later pairs move it (each holds its own).
    assert pin.TOOL_DIGESTS["draft_check"] != "ce9e6a8bf930742f1b08a5fbb6d671310361554ae6f2fa5515f22bba76f7a5bd"
    assert pin.TOOL_DIGESTS["confirm_figure"] == "3680631db90ef5811ffeae4883eeb8ff5fad7af48d3a1b18731045ead70cbcd3"
    # In the digest of every pin since (a later pair moves the digest).
    assert pin.tools_digest(pin.TOOL_DIGESTS) == pin.TOOLS_DIGEST
