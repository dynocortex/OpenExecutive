"""Which audit rows carry people's words, and that every clearing takes the
words out of every one that isn't kept for a reason (audit/kept_text.py)."""
from __future__ import annotations

import ast
import json
import re
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from openexecutive.audit import logger as audit_logger
from openexecutive.audit import text_retention
from openexecutive.audit.kept_text import CODES_ONLY, DECISION_RECORDS, KEPT_EVENT_TYPES
from openexecutive.audit.logger import (
    EVENT_TYPES,
    PERSON_TEXT_EVENT_TYPES,
    SIGN_IN_EVENT_TYPES,
    AuditLogger,
    set_audit_logger,
)
from openexecutive.config import get_settings
from openexecutive.memory import episodic, session_store
from openexecutive.people import store as people_store

ROOT = Path(audit_logger.__file__).resolve().parents[1]
NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=91)
NEW = NOW - timedelta(days=10)
QUESTION = "could we zqfernwood the Larkspur lease before the auditors notice"
WORD = "zqfernwood"

# The kinds that hold what someone said, asked, sent or was sent: all cleared.
CLEARED = (
    "alert", "answer_check_changes", "artifact_attached", "artifact_attachment_refused", "attunement",
    "chat_review", "chat_turn", "claim_check", "committee_review", "content_flagged", "delegation_inbox_mail",
    "grounding", "human_resolution", "integration_inbound", "integration_outbound",
    "integration_outbound_blocked", "knowledge_question", "knowledge_retrieval", "memory_extraction",
    "memory_snapshot", "peer_memory", "roster_request_created", "scheduled_action", "scheduled_action_cancelled", "specialist_consult",
    "tool_invocation", "workflow_tool_call",
)

# Not event types: a tool's name, an operation or a reason, passed first to a
# module's own ``_audit`` helper, which writes a ``tool_invocation`` (or
# another listed) row.
NOT_EVENT_TYPES = frozenset("""
    archive_person close_open_loop create_goal list_department_goals list_people list_workflows
    mark_draft_sent run_workflow set_department_head update_department_goal upsert_person
    watchlist.create watchlist.delete watchlist.patch check_amount_cap check_fields
    demo_site_limit rate_limited tools_unverified
    add_watchlist_entry apply_failed assign_open_loop auto_reply_ignored awaiting_human cancel_followup
    expired_unkept forget_fact learn_lesson leave_out_of_brief likely_stale list_watchlist loop_assigned
    loop_closed loop_opened move_followup never_checked no_answer no_live_token open_loops_deleted
    propose_watch
    refused_unauthenticated remember_fact remove_watchlist_entry reopen_open_loop reopened_by_owner
    replay_run retire_lesson style_conversation style_edit style_pass task_reopened task_updated
    tune_watchlist_entry update_company_profile update_open_loop
""".split())  # noqa: SIM905

_TYPE_RE = re.compile(r"^[a-z][a-z0-9]*(?:[_.][a-z0-9]+)+$|^(?:alert|attunement|grounding)$")
_NOT_A_WRITE = re.compile(r"tool_input|tool_result|_rows|_count|_text|_events|get_audit|recipients|redact")


def _texts(value: ast.expr) -> set[str]:
    """The texts ``value`` can be: itself, either side of a choice, or what
    a table holds or is looked up for."""
    if isinstance(value, ast.Constant):
        return {value.value} if isinstance(value.value, str) else set()
    if isinstance(value, ast.IfExp):
        return _texts(value.body) | _texts(value.orelse)
    if isinstance(value, ast.Dict):
        return {text for item in value.values for text in _texts(item)}
    if isinstance(value, ast.Subscript):
        return _texts(value.value)
    return set()


def _written_types() -> dict[str, set[str]]:
    """Every event type the app's code writes by name, and where."""
    found: dict[str, set[str]] = {}
    sources = {path: path.read_text(encoding="utf-8") for path in ROOT.rglob("*.py")}
    # A type written through a constant another module defines.
    shared = {
        m.group(1): m.group(2) for source in sources.values()
        for m in re.finditer(r'^([A-Z_]*_EVENT) = "([a-z0-9_]+)"', source, re.MULTILINE)
    }
    for path, source in sources.items():
        if "audit" not in source and "log_event" not in source:
            continue
        tree = ast.parse(source)
        constants: dict[str, set[str]] = {name: {text} for name, text in shared.items()}
        # Every text a name in this file is ever given, in any function: an
        # event type is often picked first ("done" or "failed") and passed on.
        for node in ast.walk(tree):
            target = node.targets[0] if isinstance(node, ast.Assign) else getattr(node, "target", None)
            value = getattr(node, "value", None)
            if isinstance(target, ast.Name) and isinstance(value, ast.expr):
                constants.setdefault(target.id, set()).update(_texts(value))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            on_logger = name == "log" and "audit" in (ast.get_source_segment(source, func) or "")
            if not (on_logger or name == "log_event" or "audit" in name.lower()) or _NOT_A_WRITE.search(name):
                continue
            first = [*node.args, *(k.value for k in node.keywords if k.arg in ("event", "event_type"))]
            for arg in first:
                for part in (arg.body, arg.orelse) if isinstance(arg, ast.IfExp) else (arg,):
                    texts = constants.get(part.id, set()) if isinstance(part, ast.Name) else _texts(part)
                    for text in texts:
                        if _TYPE_RE.match(text):
                            found.setdefault(text, set()).add(path.relative_to(ROOT).as_posix())
    return found


def test_every_kind_of_row_says_whether_it_carries_peoples_words() -> None:
    """Fails on a new event type until it is listed: in CLEARED above when a
    row holds what someone said, asked or was sent, else in
    ``audit/kept_text.py``, which says how to choose."""
    written = _written_types()
    # The scan still finds what it should.
    assert {"memory_snapshot", "knowledge_retrieval", "integration_inbound", "human_resolution",
            "watch_job_check", "erpnext_rule_checked", "alert_approval_done", "alert_approval_failed"} <= set(written)
    known = {*CLEARED, *KEPT_EVENT_TYPES, *NOT_EVENT_TYPES}
    unlisted = {t: sorted(where) for t, where in written.items() if t not in known}
    unlisted |= {t: ["audit/logger.EVENT_TYPES"] for t in EVENT_TYPES if t not in known}
    assert unlisted == {}


def test_no_kind_is_listed_twice() -> None:
    lists: list[set[str]] = [set(CLEARED), set(DECISION_RECORDS), set(CODES_ONLY), set(NOT_EVENT_TYPES)]
    assert sum(map(len, lists)) == len(set().union(*lists))
    assert set(PERSON_TEXT_EVENT_TYPES) <= set(CLEARED)


# --------------------------------------------------------------------------- #
# One made-up question, in every kind of row, then searched for everywhere
# --------------------------------------------------------------------------- #


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """One file for the audit log, sessions and people, as in production."""
    path = tmp_path / "episodic_memory.db"
    for module in (episodic, session_store, people_store):
        monkeypatch.setattr(module, "DB_PATH", path)
    episodic.initialize_db(path)
    people_store.initialize_db(path)
    set_audit_logger(AuditLogger(path))
    monkeypatch.setattr(text_retention, "_cleared_on", None)
    monkeypatch.setattr(text_retention, "_slot_copies", lambda: [])
    yield path
    set_audit_logger(None)


def _ask_everywhere(db: Path, *, at: datetime, session: str | None, person: int | None = None,
                    kinds: tuple[str, ...] = CLEARED, about: int | None = None) -> None:
    """A row of each kind with QUESTION in the summary, in details under the
    keys the real rows use (strings, lists, nested) and in the full payload."""
    details: dict[str, Any] = {
        key: QUESTION for key in (
            "user_message_preview", "query", "subject", "preview", "from", "from_name", "result_preview",
            "context_preview", "intent_preview", "reply_text", "body_preview", "item", "text_preview", "error",
            "reason", "op", "kind", "source", "outcome", "channel", "phase", "relation", "run_id", "failure",
        )
    }
    details |= {
        "dropped_items": [{"text": QUESTION}], "critiques": [{"critique": QUESTION}],
        "parsed_decision": {"note": QUESTION}, "proposed": [QUESTION], "targets": {"to": QUESTION}, "person_id": about, "msg_len": 61, "ok": True,
    }
    conn = sqlite3.connect(db)
    for kind in kinds:
        conn.execute(
            "INSERT INTO audit_log (ts, event_type, session_id, turn_id, actor, summary, details_json, full_json,"
            " private_to_person) VALUES (?, ?, ?, 't1', 'executive', ?, ?, ?, ?)",
            (at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), kind, session, f"{kind}: {QUESTION}", json.dumps(details),
             json.dumps({"query": QUESTION, "nested": [{"claim": QUESTION}]}), person),
        )
    conn.commit()
    conn.close()


def _rows_with_the_word(db: Path) -> set[str]:
    """The kinds of every row with the question's word in any column at all."""
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM audit_log").fetchall()
    finally:
        conn.close()
    return {row["event_type"] for row in rows if any(WORD in str(row[column]) for column in tuple(row.keys()))}


def _count(db: Path) -> int:
    conn = sqlite3.connect(db)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM audit_log WHERE event_type != ?",
                                (text_retention.MARKER_EVENT,)).fetchone()[0])
    finally:
        conn.close()


def test_the_period_leaves_no_word_of_the_question(db: Path) -> None:
    _ask_everywhere(db, at=OLD, session="s1")
    assert _rows_with_the_word(db) == set(CLEARED)
    assert text_retention.clear_old_text(NOW, force=True) == len(CLEARED)
    assert _rows_with_the_word(db) == set()
    assert _count(db) == len(CLEARED)  # the rows stay


def test_a_deleted_conversation_leaves_no_word_of_the_question(db: Path) -> None:
    session_store.create_session("s1", "t", "2026-12-01T00:00:00", db_path=db)
    _ask_everywhere(db, at=NEW, session="s1")
    session_store.delete_session("s1", db_path=db, clear_audit_text=True)
    assert _rows_with_the_word(db) == set()
    assert _count(db) == len(CLEARED)


def test_a_removed_person_leaves_no_word_of_the_question(db: Path) -> None:
    gone = people_store.upsert_person(full_name="Robin Leaver", email="robin@fernway.example")
    session_store.create_session("robin", "t", "2026-12-01T00:00:00", caller_person_id=gone, db_path=db)
    _ask_everywhere(db, at=NEW, session="robin")                       # in their conversation
    _ask_everywhere(db, at=NEW, session="shared", person=gone)         # private to them
    _ask_everywhere(db, at=NEW, session=None, about=gone, kinds=PERSON_TEXT_EVENT_TYPES)  # named as theirs
    assert people_store.archive_person(gone)
    assert _rows_with_the_word(db) == set()


def test_someone_elses_row_about_a_removed_person_keeps_its_words(db: Path) -> None:
    gone = people_store.upsert_person(full_name="Robin Leaver", email="robin@fernway.example")
    _ask_everywhere(db, at=NEW, session="sam", about=gone, kinds=("tool_invocation", "scheduled_action"))
    assert people_store.archive_person(gone)
    assert _rows_with_the_word(db) == {"tool_invocation", "scheduled_action"}


def test_the_daily_run_reaches_a_person_removed_before(db: Path) -> None:
    gone = people_store.upsert_person(full_name="Robin Leaver", email="robin@fernway.example")
    _ask_everywhere(db, at=NEW, session=None, about=gone, kinds=PERSON_TEXT_EVENT_TYPES)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE people SET archived = 1 WHERE id = ?", (gone,))
    conn.commit()
    conn.close()
    text_retention.clear_old_text(NOW, force=True)
    assert _rows_with_the_word(db) == set()


def test_keep_holds_every_kind(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAT_TURN_TEXT_DAYS", "keep")
    assert get_settings().chat_turn_text_days == "keep"
    gone = people_store.upsert_person(full_name="Robin Leaver", email="robin@fernway.example")
    session_store.create_session("s1", "t", "2026-12-01T00:00:00", caller_person_id=gone, db_path=db)
    _ask_everywhere(db, at=OLD, session="s1", person=gone)
    assert text_retention.clear_old_text(NOW, force=True) == 0
    people_store.archive_person(gone)
    session_store.delete_session("s1", db_path=db, clear_audit_text=True)
    assert _rows_with_the_word(db) == set(CLEARED)


def test_a_cleared_row_keeps_its_codes_and_counts(db: Path) -> None:
    """What the monthly summary, the timeline and the checks count on."""
    audit = AuditLogger(db)
    cases: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
        "integration_inbound": (
            {"channel": "telegram", "chat_id": 555, "decision_id": 7, "choice": "approve", "outcome": "approved",
             "person_id": 3, "sender": QUESTION},
            {"channel": "telegram", "decision_id": 7, "choice": "approve", "outcome": "approved", "person_id": 3}),
        "scheduled_action": (
            {"phase": "delivered", "action_id": 4, "kind": "principal_morning_brief", "intent_preview": QUESTION},
            {"phase": "delivered", "action_id": 4, "kind": "principal_morning_brief"}),
        "attunement": (
            {"op": "loop_closed", "reason": "done", "loop_id": 9, "dropped_items": [QUESTION]},
            {"op": "loop_closed", "reason": "done", "loop_id": 9}),
        "memory_snapshot": (
            {"model": "claude-sonnet-5", "episodic_chars": 12, "user_message_preview": QUESTION},
            {"model": "claude-sonnet-5", "episodic_chars": 12}),
    }
    ids = {kind: audit.log(kind, QUESTION, session_id="s1", details=given) for kind, (given, _) in cases.items()}
    audit.redact_text(datetime.now(UTC) + timedelta(minutes=1), days=90)
    for kind, (_, kept) in cases.items():
        event = audit.get(int(ids[kind] or 0))
        assert event is not None
        assert event.details == {**kept, "text_cleared": "period"}
        assert event.summary.endswith("(text cleared after 90 days)")
        # The brief quotes a row whose summary opens so.
        assert not event.summary.startswith("Inbound ")


def test_a_kind_nobody_listed_is_cleared(db: Path) -> None:
    _ask_everywhere(db, at=OLD, session="s1", kinds=("something_new",))
    text_retention.clear_old_text(NOW, force=True)
    assert _rows_with_the_word(db) == set()


def test_a_kept_kind_keeps_everything(db: Path) -> None:
    kinds = tuple(sorted(KEPT_EVENT_TYPES - {text_retention.MARKER_EVENT}))
    _ask_everywhere(db, at=OLD, session="s1", kinds=kinds)
    text_retention.clear_old_text(NOW, force=True)
    assert _rows_with_the_word(db) == set(kinds)


def test_an_inbound_row_is_named_by_its_channel_alone(db: Path) -> None:
    audit = AuditLogger(db)
    message = audit.log("integration_inbound", f"Inbound slack from user=U1: {QUESTION}", details={"channel": "slack"})
    tap = audit.log("integration_inbound", f"Slack card 7: tapped Approve: {QUESTION}",
                    details={"channel": "slack", "choice": "approve"})
    audit.redact_text(datetime.now(UTC) + timedelta(minutes=1), days=90)
    summaries = [event.summary for event in (audit.get(int(message or 0)), audit.get(int(tap or 0))) if event]
    assert summaries == [
        "Message received (slack) (text cleared after 90 days)", "Card answered (slack) (text cleared after 90 days)",
    ]


# --------------------------------------------------------------------------- #
# Who acted, by address: the person's number after the period
# --------------------------------------------------------------------------- #

CUTOFF = NOW - timedelta(days=90)


def _sign_in(db: Path, at: datetime, actor: str | None, summary: str, *, kind: str = "auth_login") -> int:
    conn = sqlite3.connect(db)
    try:
        cur = conn.execute(
            "INSERT INTO audit_log (ts, event_type, actor, summary, details_json) VALUES (?, ?, ?, ?, ?)",
            (at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), kind, actor, summary,
             json.dumps({"denied": True, "reason": "not_in_allowlist", "provider": "google"})),
        )
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def _who(row_id: int) -> tuple[str | None, str]:
    event = audit_logger.get_audit_logger().get(row_id)
    assert event is not None
    assert event.details == {"denied": True, "reason": "not_in_allowlist", "provider": "google"}
    return event.actor, event.summary


def test_an_old_sign_in_names_the_person_by_number(db: Path) -> None:
    pat = people_store.upsert_person(full_name="Pat Field", email="pat@fernway.example")
    known = _sign_in(db, OLD, "Pat@fernway.example", "Login: Pat@fernway.example")
    refused = _sign_in(db, OLD, "who@else.example", "Login denied: who@else.example (not in allowlist)")
    local = _sign_in(db, OLD, None, "Login: the owner, on this computer (local login)")
    out = _sign_in(db, OLD, "pat@fernway.example", "Logout: pat@fernway.example", kind="auth_logout")
    text_retention.clear_old_text(NOW, force=True)
    assert _who(known) == (f"person:{pat}", f"Login: person:{pat}")
    assert _who(refused) == ("unknown", "Login denied: unknown (not in allowlist)")
    assert _who(local) == (None, "Login: the owner, on this computer (local login)")
    assert _who(out) == (f"person:{pat}", f"Logout: person:{pat}")


def test_an_address_two_people_have_had_names_both(db: Path) -> None:
    gone = people_store.upsert_person(full_name="Robin Leaver", email="desk@fernway.example")
    assert people_store.archive_person(gone)
    now_here = people_store.upsert_person(full_name="Sam Desk", email="desk@fernway.example")
    row = _sign_in(db, OLD, "desk@fernway.example", "Login: desk@fernway.example")
    text_retention.clear_old_text(NOW, force=True)
    both = f"person:{gone}, person:{now_here}"
    assert _who(row) == (both, f"Login: {both}")


def test_the_address_goes_at_the_cutoff_to_the_second(db: Path) -> None:
    older = _sign_in(db, CUTOFF - timedelta(seconds=1), "a@else.example", "Login: a@else.example")
    younger = _sign_in(db, CUTOFF + timedelta(seconds=1), "a@else.example", "Login: a@else.example")
    _ask_everywhere(db, at=CUTOFF + timedelta(seconds=1), session="young")
    _ask_everywhere(db, at=CUTOFF - timedelta(seconds=1), session="old")
    assert text_retention.clear_old_text(NOW, force=True) == len(CLEARED)
    assert _who(older)[0] == "unknown"
    assert _who(younger) == ("a@else.example", "Login: a@else.example")


def test_only_age_takes_an_address(db: Path) -> None:
    gone = people_store.upsert_person(full_name="Robin Leaver", email="robin@fernway.example")
    row = _sign_in(db, NEW, "robin@fernway.example", "Login: robin@fernway.example")
    assert people_store.archive_person(gone)
    text_retention.clear_old_text(NOW, force=True)
    assert _who(row) == ("robin@fernway.example", "Login: robin@fernway.example")


def test_keep_holds_the_address_too(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAT_TURN_TEXT_DAYS", "keep")
    row = _sign_in(db, OLD, "a@else.example", "Login: a@else.example")
    text_retention.clear_old_text(NOW, force=True)
    assert _who(row) == ("a@else.example", "Login: a@else.example")


def test_every_kind_loses_the_address_of_who_acted(db: Path) -> None:
    pat = people_store.upsert_person(full_name="Pat Field", email="pat@fernway.example")
    for kind in (*CLEARED, *sorted(KEPT_EVENT_TYPES)):
        _sign_in(db, OLD, "pat@fernway.example", "x", kind=kind)
    text_retention.clear_old_text(NOW, force=True)
    conn = sqlite3.connect(db)
    try:
        actors = {r[0] for r in conn.execute("SELECT actor FROM audit_log WHERE ts < ?", (NOW.isoformat(),))}
    finally:
        conn.close()
    assert actors == {f"person:{pat}"}


def test_a_client_copy_loses_the_addresses_too(db: Path) -> None:
    row = _sign_in(db, OLD, "a@else.example", "Login denied: a@else.example (email not verified)")
    assert text_retention.clear_file(db, NOW) == 1
    assert _who(row) == ("unknown", "Login denied: unknown (email not verified)")


def _everything(path: Path) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()
    finally:
        conn.close()


def test_a_legal_hold_changes_no_row_and_its_end_starts_the_clearing(
    db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under ``keep``, not one column of one row of any kind changes, by the
    period, a deleted conversation, a removed person or in a client's copy,
    the sign-in addresses included, and nothing is marked as done. Once it's
    switched off, the next daily run does its whole first pass."""
    every = (*CLEARED, *sorted(KEPT_EVENT_TYPES - {text_retention.MARKER_EVENT}))
    gone = people_store.upsert_person(full_name="Robin Leaver", email="robin@fernway.example")
    session_store.create_session("s1", "t", "2026-01-01T00:00:00", caller_person_id=gone, db_path=db)
    _ask_everywhere(db, at=OLD, session="s1", kinds=every)
    _ask_everywhere(db, at=NEW, session="other", person=gone, kinds=every)
    for kind in every:
        text = "Login: robin@fernway.example" if kind in SIGN_IN_EVENT_TYPES else "x"
        _sign_in(db, OLD, "robin@fernway.example", text, kind=kind)
    copy = tmp_path / "state.db"
    monkeypatch.setattr(text_retention, "_slot_copies", lambda: [copy])
    before = _everything(db)

    monkeypatch.setenv("CHAT_TURN_TEXT_DAYS", "keep")
    assert text_retention.clear_old_text(NOW, force=True) == 0
    assert people_store.archive_person(gone)
    session_store.delete_session("s1", db_path=db, clear_audit_text=True)
    assert text_retention.clear_old_text(NOW + timedelta(days=200), force=True) == 0
    shutil.copy(db, copy)
    assert text_retention.clear_file(copy, NOW) == 0
    assert _everything(db) == before
    assert _everything(copy) == before

    monkeypatch.setenv("CHAT_TURN_TEXT_DAYS", "90")
    # What's past the period, and at any age what was the removed person's.
    assert text_retention.clear_old_text(NOW, force=True) == 3 * len(CLEARED)
    kept = KEPT_EVENT_TYPES - {text_retention.MARKER_EVENT}
    assert _rows_with_the_word(db) == set(kept)
    assert _rows_with_the_word(copy) == set(kept)
    assert not [row for row in _everything(db) if "robin@" in str(row)]
    assert not [row for row in _everything(copy) if "robin@" in str(row)]


def test_a_removed_persons_card_taps_and_chat_messages_are_cleared_at_once(db: Path) -> None:
    """They name the person but belong to no conversation of theirs."""
    gone = people_store.upsert_person(full_name="Robin Leaver", email="robin@fernway.example")
    sam = people_store.upsert_person(full_name="Sam Stays", email="sam@fernway.example")
    audit = AuditLogger(db)

    def tap(person: int) -> int:
        return int(audit.log(
            "integration_inbound", f"Slack card 7: tapped Approve: {QUESTION}", actor="slack",
            details={"channel": "slack", "decision_id": 7, "choice": "approve", "person_id": person},
        ) or 0)

    def message(person: int) -> int:
        return int(audit.log(
            "integration_inbound", f"Inbound google_chat from someone: {QUESTION}", actor="google_chat",
            details={"channel": "google_chat", "sender_person_id": person, "preview": QUESTION},
        ) or 0)

    theirs, others = (tap(gone), message(gone)), (tap(sam), message(sam))
    assert people_store.archive_person(gone)
    for row_id in theirs:
        event = audit.get(row_id)
        assert event is not None and WORD not in f"{event.summary}{event.details}"
    for row_id in others:
        event = audit.get(row_id)
        assert event is not None and WORD in event.summary
