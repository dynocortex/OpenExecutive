"""A question asked from ERPNext's panel never lands, word for word, in a row
the principal can read. The panel takes one of two routes today: its own
webhook (``integrations.erpnext_panel._log_inbound``: the asker's own row,
with the question's length only), or the web chat route behind oe_connector's
chat switch, where a team member's turn, a demo person's included, writes
every audit row as theirs alone (``api.routes.chat``'s ``own_rows``, through
``people_tools.team_member_id``)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from openexecutive.integrations import erpnext_panel
from openexecutive.orchestrator.people_tools import team_member_id

from .principal_gate_support import make_roster

QUESTION = "Which of Ana's invoices did Bob write off last week?"


def test_the_panel_row_is_the_askers_and_holds_no_question(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: list[tuple[str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "openexecutive.audit.log_event",
        lambda kind, summary, **kw: rows.append((kind, summary, kw)),
    )
    erpnext_panel._log_inbound(7, "erpnext:7:c1", QUESTION)
    [(kind, summary, kw)] = rows
    assert kind == "integration_inbound"
    assert "invoices" not in summary and "Bob" not in summary
    assert summary == f"Inbound erpnext panel from person 7 ({len(QUESTION)} characters)"
    assert kw["private"] is True and kw["private_to_person"] == 7
    assert kw["details"]["text_len"] == len(QUESTION)
    assert QUESTION not in repr(kw)


@pytest.mark.parametrize("who", ["teammate", "demo"])
def test_no_row_the_panel_writes_holds_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    from openexecutive.audit.logger import AuditLogger

    ids = make_roster(tmp_path, monkeypatch)
    logger = AuditLogger(db_path=Path("./episodic_memory.db").resolve())
    monkeypatch.setattr(
        "openexecutive.audit.log_event",
        lambda kind, summary, **kw: logger.log(kind, summary, **kw),
    )
    erpnext_panel._log_inbound(ids[who], f"erpnext:{ids[who]}:c1", QUESTION)
    # The principal's view (no owned_by) leaves a team member's own rows out.
    assert logger.query(event_type="integration_inbound", include_private=True, limit=10) == []
    # The asker's own view has the row, and even there not the question.
    rows = logger.query(
        event_type="integration_inbound", owned_by=ids[who], only_owned=True, limit=10,
    )
    assert len(rows) == 1
    assert "invoices" not in rows[0].summary
    assert QUESTION not in repr(rows[0])
    # Across every owner: no row anywhere holds it.
    every = logger.query(event_type="integration_inbound", all_owners=True, limit=10)
    assert len(every) == 1 and QUESTION not in repr(every)


@pytest.mark.parametrize("who", ["teammate", "demo"])
def test_the_chat_routes_rows_of_a_team_member_are_theirs_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    """The panel's chat route is the web chat: a team member's turn there,
    a demo person's included, keeps every row of it theirs, so the
    principal never reads the question in its chat_turn row."""
    ids = make_roster(tmp_path, monkeypatch)
    assert team_member_id(ids[who]) == ids[who]
    assert team_member_id(ids["principal"]) is None
