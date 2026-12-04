"""Pin pair 1: oe_connector's check_readers is pinned at its own
definition digest and withheld. It tells, as oe_connector's own config
names them, which of a watch job's documents each reader may read. No
turn may call it, and no job is given it until one names readers beyond
its reviewer."""
from __future__ import annotations

from openexecutive.orchestrator import erpnext_tool_pin
from openexecutive.prompts import connected_systems as cs

CHECK_READERS = "7a70c76709317e4715843736fb7119e4baef690ad8ce16c648b13abdf7a1d7e6"


def test_check_readers_is_pinned_in_oe_connectors_tools_digest() -> None:
    assert erpnext_tool_pin.TOOL_DIGESTS["check_readers"] == CHECK_READERS
    assert len(erpnext_tool_pin.TOOL_DIGESTS) == 34
    # In the digest of every pin since (a later pair moves the digest).
    assert erpnext_tool_pin.tools_digest(erpnext_tool_pin.TOOL_DIGESTS) == erpnext_tool_pin.TOOLS_DIGEST


def test_check_readers_is_withheld_from_every_turn_and_every_job() -> None:
    assert "erpnext__check_readers" in cs.ERPNEXT_WITHHELD_TOOLS
    assert not any("erpnext__check_readers" in tools for tools in cs.JOB_WITHHELD_EXCEPTIONS.values())
    assert "erpnext__check_readers" not in cs.PINNED_ERPNEXT_TOOLS
    assert "erpnext__check_readers" not in cs.ERPNEXT_DISCOVERY_QUERIES
