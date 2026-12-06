"""The rules no Approvals level lifts (orchestrator/hard_rules.py): each
names code that still exists, and the ERP ones hold under Hands-off and
inside an approved card (tests in test_erpnext_drafts, test_erpnext_caller
and test_erpnext_rules, under ``relaxed``)."""
from __future__ import annotations

from openexecutive.orchestrator import hard_rules


def test_every_hard_rule_names_code_that_enforces_it() -> None:
    assert hard_rules.wired() == []
    assert len(hard_rules.NAMES) == len(hard_rules.HARD_RULES)


def test_the_plans_rules_are_all_listed() -> None:
    assert {
        "erpnext_signed_caller", "erpnext_draft_path", "erpnext_signed_purpose", "erpnext_awaiting_pin",
        "principal_only_tools", "url_server_read_only", "act_as_me_signed_send", "delegation_daily_caps",
    } <= hard_rules.NAMES
