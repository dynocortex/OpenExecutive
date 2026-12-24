"""A leaver's saved workflows move to the account owner (workflows/leaver.py)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from openexecutive.alerts import store as alert_store
from openexecutive.memory import episodic
from openexecutive.people import store as people_store
from openexecutive.workflows import approved_targets, dynamic_store, leaver
from openexecutive.workflows.dynamic_models import DynamicWorkflowDef

READ_MAIL = "oe__read_my_email"
SEND_MAIL = "oe__send_email_as_me"
SHEET = "gws__append_sheet_rows"


@pytest.fixture(autouse=True)
def audited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    path = tmp_path / "episodic.db"
    for module in (episodic, people_store, dynamic_store, approved_targets, alert_store):
        monkeypatch.setattr(module, "DB_PATH", path)
    episodic.initialize_db(path)
    people_store.initialize_db(path)
    alert_store.initialize_db(path)
    dynamic_store.initialize_dynamic_workflows_db(path)
    approved_targets.initialize_approved_targets_db(path)
    audited: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "openexecutive.audit.logger.log_event",
        lambda event_type, summary, **kw: audited.append((event_type, kw)),
    )
    return audited


def _defn(name: str, tools: list[str] | None = None, **overrides: Any) -> DynamicWorkflowDef:
    steps: list[dict[str, Any]] = [{"kind": "synthesis", "id": "assemble", "title": "Assemble"}]
    if tools:
        steps.insert(0, {"kind": "action", "id": "act", "title": "Act", "goal": "Do it.", "tools": tools})
    return DynamicWorkflowDef.model_validate({"name": name, "title": name.replace("_", " ").title(),
                                              "steps": steps, **overrides})


def _team() -> tuple[int, int, int]:
    principal = people_store.upsert_person(full_name="Pat Principal", is_principal=True)
    dana = people_store.upsert_person(full_name="Dana Ops")
    ben = people_store.upsert_person(full_name="Ben Sales")
    return principal, dana, ben


def _cadence_rows(name: str) -> list[Any]:
    return [r for r in episodic.list_scheduled_actions(status="pending", limit=100)
            if r.kind == "dynamic_workflow" and r.channel_ref == name]


def test_only_the_leavers_workflows_move_and_ones_with_tool_steps_move_switched_off() -> None:
    principal, dana, ben = _team()
    dynamic_store.upsert_definition(_defn("weekly_summary"), owner_person_id=dana)
    dynamic_store.upsert_definition(_defn("mail_digest", [READ_MAIL]), owner_person_id=dana)
    dynamic_store.upsert_definition(_defn("auto_reply", [SEND_MAIL]), owner_person_id=dana)
    # A tool held for the leaver's department would go straight out as the principal's.
    dynamic_store.upsert_definition(_defn("all_hands", ["oe__send_company_broadcast"]), owner_person_id=dana)
    dynamic_store.upsert_definition(_defn("file_rows", [SHEET]), owner_person_id=dana)
    dynamic_store.upsert_definition(_defn("bens_report", [SHEET]), owner_person_id=ben)

    people_store.archive_person(dana)

    for name in ("weekly_summary", "mail_digest", "auto_reply", "all_hands", "file_rows"):
        assert dynamic_store.get_owner(name) == principal
    assert dynamic_store.get_owner("bens_report") == ben
    active = {d.name: d.is_active for d in dynamic_store.list_definitions(active_only=False)}
    assert active == {"weekly_summary": True, "mail_digest": False, "auto_reply": False, "all_hands": False,
                      "file_rows": False, "bens_report": True}


def test_an_approval_step_that_asked_the_leaver_now_asks_the_principal() -> None:
    principal, dana, ben = _team()
    gates = [
        {"kind": "approval_gate", "id": "okay", "title": "Okay?", "person_id": dana, "question": "Go?"},
        {"kind": "approval_gate", "id": "bens", "title": "Ben?", "person_id": ben, "question": "Go?"},
        {"kind": "synthesis", "id": "assemble", "title": "Assemble"},
    ]
    dynamic_store.upsert_definition(
        DynamicWorkflowDef.model_validate({"name": "gated", "title": "Gated", "steps": gates}), owner_person_id=dana,
    )
    people_store.archive_person(dana)
    moved = dynamic_store.get_definition("gated")
    assert moved is not None
    assert [getattr(s, "person_id", None) for s in moved.steps] == [principal, ben, None]


def test_a_scheduled_workflow_now_sends_its_results_to_the_principal() -> None:
    principal, dana, _ = _team()
    defn = _defn("daily_numbers", cadence="daily@07:00", cadence_person_id=dana)
    dynamic_store.upsert_definition(defn, owner_person_id=dana)
    from openexecutive.workflows.dynamic_cadence import schedule_dynamic_workflow_cadence

    schedule_dynamic_workflow_cadence(defn)
    assert [r.assigned_to_person_id for r in _cadence_rows("daily_numbers")] == [dana]

    people_store.archive_person(dana)

    moved = dynamic_store.get_definition("daily_numbers")
    assert moved is not None and moved.cadence_person_id == principal and moved.is_active
    assert [r.assigned_to_person_id for r in _cadence_rows("daily_numbers")] == [principal]


def test_a_scheduled_mail_workflow_is_switched_off_and_its_queued_run_dropped() -> None:
    _, dana, _ = _team()
    defn = _defn("inbox_watch", [READ_MAIL], cadence="daily@07:00", cadence_person_id=dana)
    dynamic_store.upsert_definition(defn, owner_person_id=dana)
    from openexecutive.workflows.dynamic_cadence import schedule_dynamic_workflow_cadence

    schedule_dynamic_workflow_cadence(defn)
    people_store.archive_person(dana)
    assert _cadence_rows("inbox_watch") == []


def test_someone_elses_workflow_sending_to_the_leaver_keeps_its_owner_and_sends_to_them() -> None:
    _, dana, ben = _team()
    dynamic_store.upsert_definition(
        _defn("bens_digest", cadence="weekly@MON@08:00", cadence_person_id=dana), owner_person_id=ben,
    )
    people_store.archive_person(dana)
    moved = dynamic_store.get_definition("bens_digest")
    assert dynamic_store.get_owner("bens_digest") == ben
    assert moved is not None and moved.cadence_person_id == ben


def test_the_leavers_approved_targets_are_not_inherited() -> None:
    _, dana, _ = _team()
    dynamic_store.upsert_definition(_defn("file_rows", [SHEET]), owner_person_id=dana)
    approved_targets.remember("file_rows", [("spreadsheet_id", "sheet-1")])
    assert approved_targets.approved_values("file_rows") == {"sheet-1"}
    people_store.archive_person(dana)
    assert approved_targets.approved_values("file_rows") == set()


def test_the_principal_gets_one_private_home_notice_naming_the_switched_off_ones() -> None:
    principal, dana, _ = _team()
    dynamic_store.upsert_definition(_defn("weekly_summary"), owner_person_id=dana)
    dynamic_store.upsert_definition(_defn("mail_digest", [READ_MAIL]), owner_person_id=dana)
    dynamic_store.upsert_definition(_defn("paused_report", is_active=False), owner_person_id=dana)
    people_store.archive_person(dana)
    alert = alert_store.get_alert_by_external(leaver.SOURCE, f"person:{dana}")
    assert alert is not None and alert.routed_to_person_id == principal
    assert alert.headline == "Dana Ops's 3 workflows are now yours"
    assert "Scheduled results that went to them come to you." in alert.body
    assert ("Switched off until you look at them, because their steps used Dana Ops's tools and approvals: "
            "Mail Digest.") in alert.body
    assert "Already switched off: Paused Report." in alert.body
    assert "Still running: Weekly Summary." in alert.body
    assert "private" in " ".join(alert.topic_tags)


def test_nothing_moves_and_no_notice_without_workflows() -> None:
    _, dana, _ = _team()
    people_store.archive_person(dana)
    assert alert_store.get_alert_by_external(leaver.SOURCE, f"person:{dana}") is None


def test_the_audit_row_names_the_workflows_never_their_steps(audited: list[tuple[str, dict[str, Any]]]) -> None:
    principal, dana, _ = _team()
    dynamic_store.upsert_definition(_defn("mail_digest", [READ_MAIL]), owner_person_id=dana)
    people_store.archive_person(dana)
    (row,) = [kw for event, kw in audited if event == "workflows_passed_to_principal"]
    assert row["principal_only"] is True
    assert row["details"] == {"person_id": dana, "to_person_id": principal, "owned": ["mail_digest"],
                              "switched_off": ["mail_digest"], "already_off": [], "recipient_only": []}


def test_one_failing_workflow_leaves_the_others_moved_and_itself_as_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    principal, dana, _ = _team()
    dynamic_store.upsert_definition(_defn("first_one", [SHEET], cadence="daily@07:00", cadence_person_id=dana),
                                    owner_person_id=dana)
    dynamic_store.upsert_definition(_defn("second_one"), owner_person_id=dana)
    approved_targets.remember("first_one", [("spreadsheet_id", "sheet-1")])
    real = dynamic_store.set_owner

    def flaky(name: str, person_id: int, db_path: Path | None = None, **kw: Any) -> bool:
        if name == "first_one":
            raise RuntimeError("locked")
        return real(name, person_id, db_path=db_path, **kw)

    monkeypatch.setattr(dynamic_store, "set_owner", flaky)
    assert people_store.archive_person(dana)
    assert dynamic_store.get_owner("second_one") == principal
    first = dynamic_store.get_definition("first_one")
    # Owner and body are one write: neither moved. Only the targets went, first.
    assert dynamic_store.get_owner("first_one") == dana
    assert first is not None and first.is_active and first.cadence_person_id == dana
    assert approved_targets.approved_values("first_one") == set()


def test_a_run_under_way_never_leaves_a_second_queued_run() -> None:
    principal, dana, _ = _team()
    defn = _defn("daily_numbers", cadence="daily@07:00", cadence_person_id=dana)
    dynamic_store.upsert_definition(defn, owner_person_id=dana)
    people_store.archive_person(dana)  # queues the principal's next run
    from openexecutive.workflows.dynamic_cadence import schedule_dynamic_workflow_cadence

    # The run that loaded the old copy before the archive chains at its end.
    assert schedule_dynamic_workflow_cadence(defn) is None
    assert [r.assigned_to_person_id for r in _cadence_rows("daily_numbers")] == [principal]


def test_a_queued_run_again_never_stops_the_schedule() -> None:
    _, dana, _ = _team()
    defn = _defn("daily_numbers", cadence="daily@07:00", cadence_person_id=dana)
    dynamic_store.upsert_definition(defn, owner_person_id=dana)
    # A Run again, due now, is a one-off: the scheduled run must still chain.
    episodic.insert_scheduled_action(
        run_at="2026-01-01T00:00:00+00:00", channel="__internal__", channel_ref="daily_numbers",
        intent_text="Run again", kind="dynamic_workflow", assigned_to_person_id=dana, scope_key="rerun:abc",
    )
    from openexecutive.workflows.dynamic_cadence import schedule_dynamic_workflow_cadence

    assert schedule_dynamic_workflow_cadence(defn) is not None
    assert len(_cadence_rows("daily_numbers")) == 2


def test_upsert_never_changes_an_owner_set_by_set_owner() -> None:
    principal, dana, _ = _team()
    dynamic_store.upsert_definition(_defn("weekly_summary"), owner_person_id=dana)
    assert dynamic_store.set_owner("weekly_summary", principal)
    dynamic_store.upsert_definition(_defn("weekly_summary", description="edited"), owner_person_id=dana)
    assert dynamic_store.get_owner("weekly_summary") == principal
    assert not dynamic_store.set_owner("no_such_workflow", principal)


@pytest.mark.parametrize(("tools", "acts"), [([READ_MAIL], True), ([SHEET], True), (None, False)])
def test_which_workflows_act_with_tools(tools: list[str] | None, acts: bool) -> None:
    assert leaver.acts_with_tools(_defn("w", tools)) is acts
