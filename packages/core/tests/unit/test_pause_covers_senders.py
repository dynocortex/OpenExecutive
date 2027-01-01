"""Pause stops what the Executive starts on its own (scheduler/pause.py).

The guard here starts at the senders. It takes every function that reaches a
chat app, a mailbox or a calendar, writes into ERPNext, hands a model tools that can, or starts a
workflow, and follows each reference to it back, calls and background tasks
alike, until it meets a pause check (``CHECKPOINTS``), a notice about the
system itself (``NOTICES``) or an entry point: a route (a page load included),
a module that registers it, or code nothing refers to. An entry point reached
without a pause check must be in ``ENTRIES``, with what it uses to send and why it may.

The rule: a person's own tap that sends one thing they see may work while
paused; anything that decides by itself what to send may not."""
from __future__ import annotations

import ast
import asyncio
import json
import re
from collections import defaultdict, deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.alerts import dispatcher, store
from openexecutive.alerts.models import AlertChannel
from openexecutive.delegation import card_work
from openexecutive.scheduler import pause

ROOT = Path(__file__).resolve().parents[2] / "openexecutive"

# Each looks at the pause before anything goes out, so the trace stops here.
CHECKPOINTS: dict[str, str] = {
    "alerts/dispatcher.py::dispatch_all": "keeps the card only, marked",
    "alerts/dispatcher.py::push_to_named": "keeps the card only, marked",
    "api/main.py::lifespan": "starts the loops, each checked below, and the chat apps, which answer whoever writes",
    "api/routes/alerts.py::review_alerts": "refuses",
    "api/routes/onboarding.py::_fire_post_onboarding_research": "doesn't start it",
    "api/routes/workflows.py::start_workflow_run": "refuses one that acts on its own; another may still ask its approver",
    "briefing/right_now_ping.py::_maybe_ping": "pings nobody",
    "delegation/action_cards.py::run_on_its_own": "leaves the card for the person (_on_its_own_refusal)",
    "delegation/card_work.py::start": "does an email's ask only when the person typed it on the card",
    "delegation/invites.py::consider": "leaves the invitation for the person (_refusal)",
    "delegation/reply_send.py::_send_checked": "refuses a send on its own; the person's own Send works",
    "integrations/email_poller.py::handle_inbound": "leaves the mail with its source",
    "integrations/email_poller.py::run_email_poller": "skips the poll",
    "orchestrator/research_tools.py::handle_run_executive_research": "refuses",
    "orchestrator/workflow_run_tools.py::handle_run_workflow": "as start_workflow_run",
    "scheduler/runner.py::run_scheduler": "skips the tick",
    "watch/runner.py::start_now": "refuses (_held)",
    "watch/runner.py::start_on_notice": "refuses (_held)",
    "workflows/resumer.py::apply_resolution": "records the answer, starts nothing",
    "workflows/resumer.py::run_resumer": "skips the pass",
}
# The checkpoints that call another function for the check, and which.
CHECKED_IN = {
    "delegation/action_cards.py::run_on_its_own": "on_its_own_refusal",
    "delegation/invites.py::consider": "refusal",
    "watch/runner.py::start_now": "_held",
    "watch/runner.py::start_on_notice": "_held",
}

# Fixed words about the system itself, to the account owner or the mailbox's
# own owner: they say something needs attention, and nothing is decided.
NOTICES: dict[str, str] = {
    "audit/cost_caps.py::_alert_principal": "a spend limit was reached",
    "delegation/sign_in_notice.py::_send": "a mailbox's sign-in was lost",
    "people/demo.py::_tell_principal": "the demo's question limit was reached",
    "providers/refusal.py::alert_principal": "the model provider refuses the account",
}

# Looks like a way to a sender, and isn't one.
NOT_A_SEND: dict[str, str] = {
    "memory/honcho_client.py::_do_directional": "asks the memory service a question, through its own .chat",
    "workflows/tool_catalog.py::_all_builtin_specs": "names the tools a step can have, never calls one",
}

CHAT = "a person writes to it, and it answers or does what they ask"
TOOLS = "registers a chat tool: the turn that calls it is traced as a sender itself"
TAP = "a person's own tap sends one thing they see"
TASK = "tells the person who was just given a task, by the person who gave it"
RUN = "a workflow's run: whoever starts it is traced as a sender itself"

# Each entry point that may send while paused: what it uses to (a new one behind
# it fails too), and why.
ENTRIES: dict[str, tuple[str, str]] = {
    "alerts/dispatcher.py::<module>": ("dispatch_slack_dm", "the channel table dispatch_all sends through"),
    "api/routes/alerts.py::answer_alert": (
        "start_background_turn",
        "a person answers a card, and a chat goes on as them with that answer",
    ),
    "api/routes/alerts.py::approve_alert": (
        "start_background_turn",
        "a person approves the step a card shows, and a chat does it as them",
    ),
    "api/routes/chat.py::chat_background": ("start_background_turn", CHAT),
    "api/routes/chat.py::chat_stream": ("_run_chat_turn", CHAT),
    "api/routes/chat.py::chat_upload": ("_upload_turn", CHAT),
    "api/routes/decisions.py::<module>": (
        "_answer_invite _approve_booking _cancel_booking _carry_out_actions _create_erpnext_draft "
        "_propose_erpnext_rule",
        TAP,
    ),
    "api/routes/delegation.py::send_chat_draft": ("send_chat_draft", TAP),
    "api/routes/people.py::assign_person_open_loop": ("notify_assignee", TASK),
    "api/routes/people.py::create_task_route": ("notify_assignee", TASK),
    "api/routes/people.py::update_task_route": ("notify_assignee", TASK),
    "integrations/discord_bot.py::<module>": ("run_discord_bot", CHAT),
    "integrations/discord_bot.py::post_notification": (
        "itself",
        "nothing calls it; a caller is traced when one does",
    ),
    "integrations/erpnext_panel.py::erpnext_panel_chat": ("_answer", CHAT),
    "integrations/google_chat.py::google_chat_webhook": ("_process_and_reply _take_tap", CHAT),
    "integrations/slack_bot.py::<module>": ("run_slack_bot", CHAT),
    "integrations/telegram_bot.py::<module>": (
        "_register_replayer",
        "answers messages kept until their sender was let in",
    ),
    "integrations/telegram_bot.py::telegram_webhook": (
        "_handle_card_tap _hold_unknown_sender _process_and_reply _start_fresh_and_reply",
        CHAT,
    ),
    "mcp_server/server.py::ask_executive": ("_ask_executive", CHAT),
    "orchestrator/broadcast_tools.py::<module>": (
        "handle_send_company_broadcast handle_send_department_message",
        TOOLS,
    ),
    "orchestrator/broadcast_tools.py::post_department_notice": (
        "_dispatch",
        "nothing calls it; a caller is traced when one does",
    ),
    "orchestrator/calendar_tools.py::<module>": (
        "handle_cancel_calendar_event handle_create_calendar_event handle_create_instant_meeting",
        TOOLS,
    ),
    "orchestrator/fact_tools.py::<module>": (
        "handle_forget_fact handle_remember_fact handle_update_company_profile",
        TOOLS,
    ),
    "orchestrator/open_loop_tools.py::<module>": ("handle_assign_open_loop handle_update_open_loop", TOOLS),
    "orchestrator/schedule_tools.py::<module>": (
        "handle_answer_card handle_message_person handle_send_discord_dm handle_send_slack_dm "
        "handle_send_telegram_message",
        TOOLS,
    ),
    "workflows/dynamic.py::DynamicWorkflow.run": ("DynamicWorkflow._run_steps", RUN),
    "workflows/executive_reflection.py::ExecutiveReflectionWorkflow.run": ("execute_tool_calls", RUN),
    "workflows/executive_research.py::ExecutiveResearchWorkflow.run": ("ExecutiveResearchWorkflow._run_events", RUN),
}


def _bound(function: ast.AST) -> dict[str, tuple[str, str | None]]:
    """Each name an import in ``function`` binds: its module and, for
    ``from x import y``, the name in it."""
    out: dict[str, tuple[str, str | None]] = {}
    for node in ast.walk(function):
        if isinstance(node, ast.ImportFrom) and node.module:
            out.update({a.asname or a.name: (node.module, a.name) for a in node.names})
        elif isinstance(node, ast.Import):
            out.update({a.asname: (a.name, None) for a in node.names if a.asname})
    return out


_Key = tuple[str, str]  # (module, function or Class.method)
# The conftest keeps tests from starting this one; here it must be the real one.
_REAL_CARD_WORK_START = card_work.start

_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)
_MODULE = "<module>"
# Method names too common to match by name alone (``x.get()``): an object of
# our own with one of these is followed only through ``self``.
_ANY_OBJECT = frozenset(
    ["_get", "_request", "add", "analyze", "append", "call", "cancel", "check", "clear", "close", "create", "delete", "emit", "execute", "get", "handle", "items", "join", "label", "list", "load", "mark", "match", "meta", "pop", "post", "put", "read", "record", "reply", "resolve", "run", "save", "search", "send", "set", "split", "start", "steps", "stop", "submit", "text", "update"]  # noqa: SIM905
)
_SEND_CALL = re.compile(
    r"messages\(\)\.create$|(channel|thread|user|dm|followup)\.send$|(message|msg)\.reply$|\.create_dm$|response\.send_message$"
)
_SEND_PATH = re.compile(r"^(sendMessage|/drafts/send|/messages/.*/send|/send)$")
_MAIL_TOOL = re.compile(r"^\w+__(send_gmail_message|send-mail)$")
# The gateway lets a write into ERPNext through only under one of these
# (orchestrator/erpnext_caller.py), so whatever opens one can write there.
_ERPNEXT_WRITES = frozenset({"draft_executor_run", "rule_card_run", "proposal_for_job"})
# Hand a model tools that can send, or send through a workspace backend.
_SENDERS_BY_NAME = frozenset({
    "Executive.stream_chat", "send_from_executive", "execute_tool_calls", "run_action_step", "_post_discord_channel",
    "handle_send_discord_dm", "GoogleCalendar.create_event", "GoogleCalendar.delete_event",
    "MicrosoftCalendar.create_event", "MicrosoftCalendar.delete_event",
    "DelegateGmail.answer_invite", "DelegateOutlook.answer_invite",
})


def _starts_a_workflow(call: ast.Call) -> bool:
    return getattr(call.func, "attr", None) == "run" and (
        any(k.arg == "store" for k in call.keywords)
        or (len(call.args) == 2 and getattr(call.args[1], "id", "") == "store")
    )


def _calls_the_gateway(key: _Key, function: ast.AST) -> bool:
    """Whether a function naming a mail tool calls one, rather than compares
    its name (the gateway's own module names them only to compare)."""
    return not key[0].endswith(".mcp_gateway") and any(
        isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "call_tool" for n in ast.walk(function)
    )


class _Trace:
    """Who refers to whom, in ``sources`` (path under ROOT -> text)."""

    def __init__(self, sources: dict[str, str]) -> None:
        self.paths: dict[str, str] = {}
        self.trees: dict[str, ast.Module] = {}
        for path, text in sources.items():
            module = ("openexecutive." + path.removesuffix(".py").replace("/", ".")).removesuffix(".__init__")
            self.paths[module], self.trees[module] = path, ast.parse(text)
        self.defs: dict[_Key, ast.AST] = {}
        self.methods: dict[str, set[_Key]] = defaultdict(set)
        for module, tree in self.trees.items():
            for node in tree.body:
                if isinstance(node, _DEFS):
                    self.defs[(module, node.name)] = node
                elif isinstance(node, ast.ClassDef):
                    for method in (n for n in node.body if isinstance(n, _DEFS)):
                        key = (module, f"{node.name}.{method.name}")
                        self.defs[key] = method
                        self.methods[method.name].add(key)
        self.imports = {m: _bound(ast.Module(body=t.body, type_ignores=[])) for m, t in self.trees.items()}
        self.users: dict[_Key, set[_Key]] = defaultdict(set)
        self.names: dict[_Key, set[str]] = defaultdict(set)
        self.senders: set[_Key] = {k for k in self.defs if k[1] in _SENDERS_BY_NAME}
        for key, node in self.defs.items():
            self._scan(key, node)
        for module, tree in self.trees.items():
            rest = [n for n in tree.body if not isinstance(n, (*_DEFS, ast.ClassDef, ast.Import, ast.ImportFrom))]
            self._scan((module, _MODULE), ast.Module(body=rest, type_ignores=[]))

    def label(self, key: _Key) -> str:
        return f"{self.paths[key[0]]}::{key[1]}"

    def _find(self, module: str, name: str, depth: int = 0) -> _Key | None:
        if (module, name) in self.defs:
            return module, name
        source = self.imports.get(module, {}).get(name)
        if source is None or source[1] is None or depth > 5:
            return None
        return self._find(source[0], source[1], depth + 1)

    def _scan(self, key: _Key, function: ast.AST) -> None:
        module, name = key
        bound = {**self.imports[module], **_bound(function)}
        for node in ast.walk(function):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                self.names[key].add(node.id)
                source = bound.get(node.id)
                if source and source[1] in _ERPNEXT_WRITES:
                    self.senders.add(key)
                hit = self._find(source[0], source[1]) if source and source[1] else self._find(module, node.id)
                if hit:
                    self.users[hit].add(key)
            elif isinstance(node, ast.Attribute):
                self.names[key].add(node.attr)
                self._attribute(key, node, bound)
            elif isinstance(node, ast.Constant):
                if name != _MODULE and isinstance(node.value, str) and (
                    _SEND_PATH.match(node.value) or (_MAIL_TOOL.match(node.value) and _calls_the_gateway(key, function))
                ):
                    self.senders.add(key)
            elif isinstance(node, ast.JoinedStr):
                if isinstance(node.values[-1], ast.Constant) and str(node.values[-1].value).endswith(("/send", "/messages")):
                    self.senders.add(key)
            elif isinstance(node, ast.Call) and (
                _SEND_CALL.search(ast.unparse(node.func)) or _starts_a_workflow(node)
            ):
                self.senders.add(key)

    def _attribute(self, key: _Key, node: ast.Attribute, bound: dict[str, tuple[str, str | None]]) -> None:
        if node.attr == "chat_postMessage" or node.attr in _ERPNEXT_WRITES:
            self.senders.add(key)
        hit: _Key | None = None
        if isinstance(node.value, ast.Name):
            source = bound.get(node.value.id)
            if source:
                target = source[0] if source[1] is None else f"{source[0]}.{source[1]}"
                hit = self._find(target, node.attr) if target in self.trees else None
            elif node.value.id in ("self", "cls"):
                own = (key[0], f"{key[1].split('.')[0]}.{node.attr}")
                hit = own if own in self.defs else None
        if hit:
            self.users[hit].add(key)
        elif node.attr not in _ANY_OBJECT:
            for method in self.methods.get(node.attr, ()):
                self.users[method].add(key)

    def _is_route(self, key: _Key) -> bool:
        node = self.defs.get(key)
        return any(
            re.search(r"(router|app)\.", ast.unparse(d)) for d in getattr(node, "decorator_list", [])
        )

    def unheld(self, stops: set[str]) -> tuple[dict[str, dict[str, str]], set[str]]:
        """Each entry point a sender is reached from without meeting one of
        ``stops``: what it uses on the way (itself when it sends), each with
        the way on from there. And the stops that were met."""
        came_from: dict[_Key, _Key | None] = dict.fromkeys(self.senders)
        queue, met, entries = deque(self.senders), set(), []
        while queue:
            key = queue.popleft()
            if self.label(key) in stops:
                met.add(self.label(key))
                continue
            users = self.users[key] - {key}
            if key[1] == _MODULE or not users or self._is_route(key):
                entries.append(key)
            if key[1] == _MODULE:
                continue
            for user in users - came_from.keys():
                came_from[user] = key
                queue.append(user)

        def way(key: _Key | None) -> str:
            names = []
            while key:
                names.append(key[1])
                key = came_from[key]
            return " <- ".join(names)

        out: dict[str, dict[str, str]] = {}
        for entry in entries:
            used = {k for k in came_from if entry in self.users[k] and k != entry and self.label(k) not in stops}
            out[self.label(entry)] = {k[1]: way(k) for k in used} | (
                {"itself": entry[1]} if entry in self.senders else {}
            )
        return out, met


def _sources() -> dict[str, str]:
    paths = ((p, p.relative_to(ROOT).as_posix()) for p in ROOT.rglob("*.py"))
    # Evals run against stubbed tools, when an operator starts them.
    return {rel: p.read_text(encoding="utf-8") for p, rel in paths if not rel.startswith("evals/")}


@pytest.fixture(scope="module")
def trace() -> _Trace:
    return _Trace(_sources())


_STOPS = CHECKPOINTS.keys() | NOTICES.keys() | NOT_A_SEND.keys()


def test_every_way_to_send_is_held_or_says_why_not(trace: _Trace) -> None:
    entries, met = trace.unheld(set(_STOPS))
    listed = {(entry, used) for entry, (uses, _) in ENTRIES.items() for used in uses.split()}
    found = {(entry, used): way for entry, uses in entries.items() for used, way in uses.items()}
    new = [f"  {entry}: {way}" for (entry, used), way in sorted(found.items()) if (entry, used) not in listed]
    assert not new, "sends while paused: check the pause on the way, or list it with a reason:\n" + "\n".join(new)
    assert listed - found.keys() == set(), "no longer send: take them off the list"
    assert _STOPS - met == set(), "no longer on the way of a sender: take them off the list"


def test_each_checkpoint_still_looks_at_the_pause(trace: _Trace) -> None:
    names = {trace.label(k): v for k, v in trace.names.items()}
    for label in CHECKPOINTS:
        assert names[label] & {"is_paused", "held_by_pause", CHECKED_IN.get(label, "is_paused")}, label


def test_the_trace_finds_a_send_behind_a_page_load() -> None:
    entries, _ = _Trace({
        "tell.py": "async def ping(p):\n    await app.client.chat_postMessage(channel=p)\n",
        "page.py": (
            "@router.get('/home')\nasync def home(tasks):\n    from openexecutive import tell\n"
            "    tasks.add_task(tell.ping, 1)\n"
        ),
    }).unheld(set())
    assert entries == {"page.py::home": {"ping": "ping"}}


def test_the_trace_finds_a_write_into_erpnext_however_it_is_imported() -> None:
    entries, _ = _Trace({
        "job.py": (
            "from openexecutive.orchestrator.erpnext_caller import draft_executor_run\n"
            "async def write():\n    with draft_executor_run('t', {}, 'a'):\n        pass\n"
        ),
    }).unheld(set())
    assert entries == {"job.py::write": {"itself": "write"}}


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


def test_an_alert_pushed_before_the_pause_never_says_nobody_was_told(
    db: Path, paused: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _spy_dispatchers(monkeypatch)
    alert = _alert(db, "urgent")
    monkeypatch.setattr(pause, "is_paused", lambda: False)
    asyncio.run(dispatcher.dispatch_all(alert, [AlertChannel.WEB, AlertChannel.EMAIL], db_path=db))
    assert sent == ["email"]

    monkeypatch.setattr(pause, "is_paused", lambda: True)
    for _ in range(2):
        again = store.get_alert(alert.id, db_path=db)
        assert again is not None
        asyncio.run(dispatcher.dispatch_all(again, [AlertChannel.WEB, AlertChannel.EMAIL], db_path=db))
    assert sent == ["email"]
    kept = store.get_alert(alert.id, db_path=db)
    assert kept is not None and kept.channels_delivered.count("email") == 1
    assert dispatcher.held_note(kept) == (
        "This came in again while Acme was paused, so nobody was messaged about it that time."
    )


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
    # Stored while paused, and held from a push.
    assert kept is not None and kept.channels_attempted == [
        dispatcher.CAME_IN_WHILE_PAUSED, dispatcher.HELD_WHILE_PAUSED,
    ]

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


def test_an_emails_ask_is_not_worked_on_while_paused_unless_the_person_typed_it(
    paused: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept: list[Any] = []
    monkeypatch.setattr(card_work, "_set_work", lambda *a, **k: True)
    monkeypatch.setattr(card_work, "_run", lambda *a, **k: "turn")
    monkeypatch.setattr(card_work, "keep", kept.append)
    monkeypatch.setattr(card_work, "_RUNNING", set())
    assert _REAL_CARD_WORK_START(SimpleNamespace(id=1), 5) is False and kept == []
    assert _REAL_CARD_WORK_START(SimpleNamespace(id=1), 5, ask="Make the sheet they want") is True and kept == ["turn"]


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
        "fetch__fetch", "http__get", "sqlite__query", "zapier__get_webhook", "browser__read_page",
        "curl__get", "db__read", "issues__get_issue",
        "google_workspace__get_and_email_doc", "google_workspace__list_and_notify",
    ):
        assert acts_on_its_own(_saved("oe__search_knowledge", tool)), tool
    assert not acts_on_its_own(_saved("oe__search_knowledge", "oe__read_file", "oe__draft_artifact", "google_workspace__list_calendars"))


def test_a_tool_its_server_lists_as_read_only_is_a_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.orchestrator import url_gate
    from openexecutive.workflows.tool_catalog import may_act

    policy = url_gate.ServerPolicy(name="issues", mode="listed", tools=frozenset({"get_issue"}))
    monkeypatch.setattr(url_gate, "snapshot", lambda: (True, {"issues": policy, "db": None}, (), False))
    assert not may_act("issues__Get-Issue")
    assert may_act("issues__close_issue") and may_act("db__read")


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
