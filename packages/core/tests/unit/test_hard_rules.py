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
        "server_side_fetch", "not_the_owner_runs_at_balanced", "demo_person_reads_only", "money_and_hiring",
        "mail_read_and_private_turns",
    } <= hard_rules.NAMES


def test_a_bare_module_is_never_enough() -> None:
    import pytest

    with pytest.raises(AttributeError):
        hard_rules._resolve("openexecutive.delegation.caps.no_such_thing")
    with pytest.raises(ImportError):
        hard_rules._resolve("openexecutive")
    import openexecutive.delegation.workflow_email  # noqa: F401  (imported: getattr would find it)

    with pytest.raises(ImportError):
        hard_rules._resolve("openexecutive.delegation.workflow_email")
