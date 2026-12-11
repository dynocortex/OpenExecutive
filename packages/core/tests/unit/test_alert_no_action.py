"""A model's "none" as a suggested action reads as no action on every card."""
from __future__ import annotations

import pytest

from openexecutive.alerts.models import Alert, TriageDecision, no_action_to_empty


@pytest.mark.parametrize("word", ["none", "None.", " N/A ", "no action", "n/a", "NA", "Nothing", "-", "—",
                                  "No action needed.", "null", ""])
def test_a_no_action_word_reads_as_empty(word: str) -> None:
    assert no_action_to_empty(word) == ""
    assert TriageDecision(alert=True, suggested_action=word).suggested_action == ""
    alert = Alert(source="email", severity="low", headline="h", body="b", created_at="2026-12-08",
                  suggested_action=word, recommended_move=word)
    assert alert.suggested_action == "" and alert.recommended_move == ""


@pytest.mark.parametrize("action", ["Reply to Dana with the revised quote.", "None of the invoices is late: check them",
                                    "Pay the $300 invoice"])
def test_a_real_action_is_kept(action: str) -> None:
    assert no_action_to_empty(action) == action
    assert TriageDecision(alert=True, suggested_action=action).suggested_action == action


def test_a_stored_none_reads_as_empty_in_the_turn_an_approval_starts() -> None:
    from openexecutive.api.routes.alerts import _approved_turn_message

    alert = Alert(source="email", severity="low", headline="h", body="The card", created_at="2026-12-08",
                  suggested_action="none")
    assert "Action to perform" not in _approved_turn_message(alert, None)
