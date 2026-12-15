"""Pause stops what the Executive starts on its own (scheduler/pause.py).

``SENDERS`` lists every function that calls something that sends, or starts
a workflow, with what holds it while paused or why it may send. A new one
fails here until it is listed: give it a pause check, or say why it needs
none. The rule: a person's own tap that sends one thing they see may work
while paused; anything that decides by itself what to send may not."""
from __future__ import annotations

import ast
import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.alerts import dispatcher, store
from openexecutive.alerts.models import AlertChannel
from openexecutive.scheduler import pause

ROOT = Path(__file__).resolve().parents[2] / "openexecutive"

_SENDS = re.compile(
    r"^(handle_message_person|message_person|_?deliver_to_person|_?deliver_to_principal|_send_on_plan"
    r"|handle_send_(telegram_message|slack_dm|discord_dm|department_message|company_broadcast)"
    r"|send_from_executive|send_message|send_channel_message|send_dm|send_dm_card|send_card|chat_postMessage"
    r"|post_notification|post_department_notice|dispatch_(all|slack_dm|email|department_channel|company_broadcast)"
    r"|push_to_named|push_title|notify_assignee|send_draft|send_approved_reply|send_for_workflow|send_chat_draft"
    r"|send_on_its_own|accept_on_its_own|send_email_ack|run_alert_review|_?execute_tool_calls)$"
)

# The function checks the pause itself, or the only way in does.
CHECKS = "checks"
# Reached from the scheduler's tick, the email poller or the workflow
# resumer, each of which checks the pause before it starts anything.
LOOP = "loop"
# Carries a send for a caller that is itself listed here.
PIPE = "pipe"
# May send while paused, and why.
ASKED = "answers the person who wrote in"
TAP = "a person's own tap or request sends one thing they see"
NOTICE = "fixed words about the system itself, to the account owner or the mailbox's owner"
STARTED = "work that had started before the pause finishes"

SENDERS: dict[str, str] = {
    "alerts/dispatcher.py::dispatch_all": CHECKS,
    "alerts/dispatcher.py::push_to_named": CHECKS,
    "alerts/dispatcher.py::dispatch_slack_dm": PIPE,
    "alerts/dispatcher.py::dispatch_department_channel": PIPE,
    "alerts/dispatcher.py::dispatch_company_broadcast": PIPE,
    "alerts/dispatcher.py::push_title": STARTED,
    "alerts/pipeline.py::evaluate_and_dispatch": PIPE,
    "alerts/pipeline.py::_push_once_a_day": PIPE,
    "alerts/review.py::_dm": PIPE,
    "api/routes/alerts.py::review_alerts": CHECKS,
    "api/routes/decisions.py::_send_reply": TAP,
    "api/routes/decisions.py::_send_reply_from_chat": TAP,
    "api/routes/onboarding.py::_post_onboarding_research": CHECKS,
    "api/routes/people.py::assign_person_open_loop": TAP,
    "api/routes/people.py::create_task_route": TAP,
    "api/routes/people.py::update_task_route": TAP,
    "api/routes/workflows.py::start_workflow_run": CHECKS,
    "attunement/assignment_notice.py::_notify": PIPE,
    "audit/cost_caps.py::_alert_principal": NOTICE,
    "briefing/right_now_ping.py::_maybe_ping": CHECKS,
    "briefing/value_summary.py::send_monthly": LOOP,
    "clients/rotation.py::_run_quiet_work_for_live_client": LOOP,
    "delegation/action_cards.py::_do": TAP,  # its on-its-own path checks (on_its_own_refusal)
    "delegation/inbox.py::_send_on_its_own": CHECKS,  # reply_send.send_on_its_own does
    "delegation/invites.py::consider": CHECKS,  # invites.refusal does
    "delegation/mail_watch.py::_check_one": LOOP,
    "delegation/reminders.py::send_due": LOOP,
    "delegation/reply_send.py::_send_checked": PIPE,
    "delegation/reply_send.py::send_for_workflow": PIPE,
    "delegation/reply_send.py::_send_chat_draft": TAP,
    "delegation/sign_in_notice.py::_send": NOTICE,
    "delegation/workflow_email.py::_write": PIPE,
    "evals/runner.py::_make_workflow_runner": "an eval run the operator starts, on stubbed tools",
    "integrations/channel_cards.py::_send": LOOP,
    "integrations/discord_bot.py::_hold_unknown_sender": ASKED,
    "integrations/discord_bot.py::_replay_held": ASKED,
    "integrations/discord_bot.py::_send_cards": ASKED,
    "integrations/discord_bot.py::handle_card_tap": ASKED,
    "integrations/discord_bot.py::create_discord_bot": ASKED,
    "integrations/email_poller.py::_hold_for_roster": LOOP,
    "integrations/fact_confirmation.py::_send": ASKED,
    "integrations/roster_intake.py::_notify_principal": NOTICE,
    "integrations/roster_intake.py::_email_principal": NOTICE,
    "integrations/roster_intake.py::_reply_to_principal": ASKED,
    "integrations/slack_bot.py::_send_cards": ASKED,
    "integrations/slack_bot.py::send_dm_card": PIPE,
    "integrations/slack_bot.py::create_slack_app": ASKED,
    "integrations/telegram_bot.py::_send_cards": ASKED,
    "integrations/telegram_bot.py::_process_and_reply": ASKED,
    "integrations/telegram_bot.py::_start_fresh_and_reply": ASKED,
    "integrations/telegram_bot.py::_hold_unknown_sender": ASKED,
    "memory/history_reminders.py::remind_due": LOOP,
    "monitoring/research/scheduler.py::run_watchlist_research_scan": LOOP,
    "orchestrator/broadcast_tools.py::_post_slack_channel": PIPE,
    "orchestrator/broadcast_tools.py::_post_discord_channel": PIPE,
    "orchestrator/broadcast_tools.py::_post_telegram_chat": PIPE,
    "orchestrator/open_loop_tools.py::handle_assign_open_loop": TAP,
    "orchestrator/open_loop_tools.py::handle_update_open_loop": TAP,
    "orchestrator/research_tools.py::handle_run_executive_research": CHECKS,
    "orchestrator/schedule_tools.py::handle_send_telegram_message": PIPE,
    "orchestrator/schedule_tools.py::handle_send_slack_dm": PIPE,
    "orchestrator/schedule_tools.py::handle_send_discord_dm": PIPE,
    "orchestrator/schedule_tools.py::handle_message_person": PIPE,
    "orchestrator/schedule_tools.py::message_person": PIPE,
    "orchestrator/workflow_run_tools.py::handle_run_workflow": CHECKS,
    "people/demo.py::_tell_principal": NOTICE,
    "people/held_messages.py::release_due": LOOP,
    "providers/refusal.py::alert_principal": NOTICE,
    "scheduler/runner.py::_execute_action": LOOP,
    "scheduler/runner.py::_run_teammate_followup": LOOP,
    "scheduler/runner.py::_run_dynamic_workflow": LOOP,
    "scheduler/runner.py::_run_principal_brief": LOOP,
    "scheduler/runner.py::_reflect": LOOP,
    "scheduler/runner.py::_email_principal": PIPE,
    "scheduler/runner.py::_deliver_to_principal": PIPE,
    "scheduler/runner.py::deliver_to_person": PIPE,
    "scheduler/runner.py::_send_on_plan": PIPE,
    "watch/notice_ping.py::_tell": STARTED,
    "watch/runner.py::_readers_done": STARTED,
    "workflows/executive_reflection.py::ExecutiveReflectionWorkflow": PIPE,
    "workflows/executive_research.py::_executive_synthesis_loop": PIPE,
    "workflows/executive_research.py::_watchlist_analysis_loop": PIPE,
    "workflows/gate_delivery.py::deliver_gate_question": "a step asks the one person the workflow names",
    "workflows/resumer.py::_deliver_artifact": LOOP,
}


def _starts_a_workflow(call: ast.Call) -> bool:
    return getattr(call.func, "attr", None) == "run" and (
        any(k.arg == "store" for k in call.keywords)
        or (len(call.args) == 2 and getattr(call.args[1], "id", "") == "store")
    )


def _senders(tree: ast.AST, where: str) -> set[str]:
    found: set[str] = set()

    def walk(node: ast.AST, top: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = top
            if not top and isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                name = child.name
            if isinstance(child, ast.Call):
                called = getattr(child.func, "attr", None) or getattr(child.func, "id", None) or ""
                if _SENDS.match(called) or _starts_a_workflow(child):
                    found.add(f"{where}::{top}")
            walk(child, name)

    walk(tree, "")
    return found


def test_every_sender_is_held_or_says_why_not() -> None:
    found: set[str] = set()
    for path in ROOT.rglob("*.py"):
        found |= _senders(ast.parse(path.read_text(encoding="utf-8")), path.relative_to(ROOT).as_posix())
    assert found - SENDERS.keys() == set(), "new ways to send: hold them while paused, or list them with a reason"
    assert SENDERS.keys() - found == set(), "no longer send: take them off the list"


def test_the_scan_sees_a_new_sender() -> None:
    tree = ast.parse("async def tell(p):\n    async def go():\n        await runner.deliver_to_person(p, 'x')\n")
    assert _senders(tree, "new.py") == {"new.py::tell"}
    assert _senders(ast.parse("async def go(w):\n    w.run(inputs=i, store=s)\n"), "new.py") == {"new.py::go"}


def test_what_is_listed_as_checking_the_pause_does() -> None:
    """Each module listed as checking names one of the pause's checks."""
    for key in (k for k, v in SENDERS.items() if v == CHECKS):
        text = (ROOT / key.split("::")[0]).read_text(encoding="utf-8")
        assert "is_paused" in text or "held_by_pause" in text, key


# --------------------------------------------------------------------------- #
# One test per path
# --------------------------------------------------------------------------- #


@pytest.fixture
def paused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OE_PRODUCT_NAME", "Acme")
    monkeypatch.setattr(pause, "is_paused", lambda: True)


def test_the_sentence_says_what_is_paused_and_who_can_resume_it(paused: None) -> None:
    assert pause.refusal() == (
        "Acme is paused, so it isn't doing anything on its own. Only the account owner can resume it."
    )


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "alerts.db"
    store.initialize_db(path)
    return path


def _alert(db: Path, severity: str) -> Any:
    alert_id = store.insert_alert(
        source="erpnext", external_id=f"x-{severity}", severity=severity, headline="Credit hold", body="b",
        suggested_action="", topic_tags=[], dedup_key="", db_path=db,
    )
    assert alert_id is not None
    return store.get_alert(alert_id, db_path=db)


_EVERYWHERE = [
    AlertChannel.WEB, AlertChannel.PERSISTED, AlertChannel.SLACK_DM, AlertChannel.EMAIL,
    AlertChannel.DEPARTMENT_CHANNEL, AlertChannel.COMPANY_BROADCAST,
]


def _spy_dispatchers(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []

    def spy(name: str) -> Any:
        async def send(*_: Any, **__: Any) -> bool:
            sent.append(name)
            return True
        return send

    for channel in (AlertChannel.SLACK_DM, AlertChannel.EMAIL):
        monkeypatch.setitem(dispatcher._SIMPLE_DISPATCHERS, channel.value, spy(channel.value))
    monkeypatch.setattr(dispatcher, "dispatch_department_channel", spy("department"))
    monkeypatch.setattr(dispatcher, "dispatch_company_broadcast", spy("company"))
    return sent


def test_an_alert_raised_while_paused_is_kept_and_pushed_to_nobody(
    db: Path, paused: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _spy_dispatchers(monkeypatch)
    alert = _alert(db, "urgent")
    asyncio.run(dispatcher.dispatch_all(alert, _EVERYWHERE, db_path=db, department_slug="ops", broadcast_integration="slack"))
    assert sent == []
    kept = store.get_alert(alert.id, db_path=db)
    assert kept is not None and kept.status == "unread"
    assert dispatcher.held_note(kept) == "This came in while Acme was paused, so nobody was messaged about it."

    # Resumed: pushed as usual if it is raised again, and the note goes.
    monkeypatch.setattr(pause, "is_paused", lambda: False)
    asyncio.run(dispatcher.dispatch_all(kept, _EVERYWHERE, db_path=db, department_slug="ops", broadcast_integration="slack"))
    assert len(sent) == 4
    again = store.get_alert(alert.id, db_path=db)
    assert again is not None and dispatcher.held_note(again) == ""


def test_a_card_that_would_not_have_been_pushed_says_nothing(db: Path, paused: None) -> None:
    alert = _alert(db, "low")
    asyncio.run(dispatcher.dispatch_all(
        alert, [AlertChannel.WEB, AlertChannel.PERSISTED, AlertChannel.SLACK_DM], db_path=db))
    kept = store.get_alert(alert.id, db_path=db)
    assert kept is not None and dispatcher.held_note(kept) == ""


def test_the_people_an_alert_names_are_not_messaged_while_paused(
    db: Path, paused: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.scheduler import runner

    async def never(*_: Any, **__: Any) -> Any:
        raise AssertionError("sent while paused")

    monkeypatch.setattr(runner, "deliver_to_person", never)
    alert = _alert(db, "high")
    for _ in range(2):
        assert asyncio.run(dispatcher.push_to_named(alert, [7], db_path=db)) == 0
    kept = store.get_alert(alert.id, db_path=db)
    assert kept is not None and kept.channels_attempted == [dispatcher.HELD_WHILE_PAUSED]

    # Raised again after the resume, on Home only: still nobody was messaged.
    monkeypatch.setattr(pause, "is_paused", lambda: False)
    asyncio.run(dispatcher.dispatch_all(kept, [AlertChannel.WEB, AlertChannel.PERSISTED], db_path=db))
    kept = store.get_alert(alert.id, db_path=db)
    assert kept is not None and dispatcher.held_note(kept) != ""


def test_home_pings_nobody_about_a_new_point_while_paused(paused: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.briefing import right_now_ping
    from openexecutive.people import notifications
    from openexecutive.people import store as people
    from openexecutive.scheduler import runner

    async def never(*_: Any, **__: Any) -> Any:
        raise AssertionError("sent while paused")

    monkeypatch.setattr(people, "find_principal_person", lambda *a, **k: SimpleNamespace(id=1))
    monkeypatch.setattr(notifications, "get_notification_settings", lambda *a, **k: SimpleNamespace(right_now="everything"))
    monkeypatch.setattr(runner, "deliver_to_person", never)
    result = asyncio.run(right_now_ping.maybe_ping(["A supplier raised its price."], set(), earlier_today=True))
    assert result.status == "paused"


def test_research_after_onboarding_is_not_started_while_paused(paused: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.api.routes import onboarding

    ran: list[str] = []

    async def research(session_id: str) -> None:
        ran.append(session_id)

    monkeypatch.setattr(onboarding, "_post_onboarding_research", research)
    asyncio.run(onboarding._fire_post_onboarding_research("s1"))
    assert ran == []
    monkeypatch.setattr(pause, "is_paused", lambda: False)
    asyncio.run(onboarding._fire_post_onboarding_research("s1"))
    assert ran == ["s1"]


def _saved(*tools: str) -> Any:
    from openexecutive.workflows.dynamic import DynamicWorkflow
    from openexecutive.workflows.dynamic_models import ActionStepSpec, DynamicWorkflowDef

    return DynamicWorkflow(DynamicWorkflowDef(
        name="mine", title="Mine", steps=[ActionStepSpec(id="a", title="A", goal="g", tools=list(tools))],
    ))


def test_which_workflows_act_on_their_own() -> None:
    from openexecutive.workflows import WORKFLOW_REGISTRY
    from openexecutive.workflows.base import acts_on_its_own

    assert {n for n, w in WORKFLOW_REGISTRY.items() if acts_on_its_own(w)} >= {"executive_reflection", "executive_research"}
    assert not acts_on_its_own(WORKFLOW_REGISTRY["morning_brief"])
    for tool in (
        "oe__message_person", "oe__send_slack_dm", "oe__create_alert", "oe__run_workflow", "oe__send_email_as_me",
        "oe__an_extensions_tool", "google_workspace__send_gmail_message", "sheets__append_rows", "fetch__fetch_and_post",
    ):
        assert acts_on_its_own(_saved("oe__search_knowledge", tool)), tool
    assert not acts_on_its_own(_saved("oe__search_knowledge", "oe__read_file", "oe__draft_artifact", "google_workspace__list_calendars"))


@pytest.mark.parametrize("name", ["executive_research", "executive_reflection", "mine"])
def test_a_workflow_that_acts_on_its_own_is_not_started_from_its_page(
    name: str, paused: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.api.routes import workflows as route
    from openexecutive.workflows import get_workflow

    monkeypatch.setattr(route, "get_workflow", lambda n: _saved("oe__message_person") if n == "mine" else get_workflow(n))
    monkeypatch.setattr(route, "refuse_principal_only_run", lambda *a, **k: None)
    monkeypatch.setattr(route, "create_run", lambda **k: pytest.fail("started while paused"))
    app = FastAPI()
    app.include_router(route.router)
    res = TestClient(app).post(f"/workflows/{name}/runs", json={})
    assert res.status_code == 409
    assert res.json()["detail"] == {"code": "paused", "message": pause.refusal()}


def test_a_workflow_that_only_reads_still_starts(paused: None) -> None:
    from openexecutive.workflows.base import held_by_pause

    assert held_by_pause(_saved("oe__search_knowledge")) is None
    assert held_by_pause(_saved("oe__message_person")) == pause.refusal()


def test_a_chat_cannot_start_one_either(paused: None, monkeypatch: pytest.MonkeyPatch) -> None:
    import openexecutive.workflows as workflows
    from openexecutive.orchestrator import workflow_run_tools
    from openexecutive.orchestrator.research_tools import handle_run_executive_research

    monkeypatch.setattr(workflows, "get_workflow", lambda n: _saved("oe__message_person"))
    monkeypatch.setattr(workflow_run_tools, "_principal_only_refusal", lambda *a: None)
    out = json.loads(asyncio.run(workflow_run_tools.handle_run_workflow({"workflow": "mine"})))
    assert pause.refusal() in json.dumps(out, ensure_ascii=False)
    out = json.loads(asyncio.run(handle_run_executive_research({})))
    assert pause.refusal() in json.dumps(out, ensure_ascii=False)
