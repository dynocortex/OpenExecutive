"""Records of decisions lose their words 183 days after the decision
(audit/decision_retention.py): the audit log's decision rows, closed cards
counted from their closing time, and watched sources' signals. The hold stops
it; codes-only rows and sealed drafts never change; open cards never clear."""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from openexecutive.alerts import approvals as alert_approvals
from openexecutive.alerts import store as alerts_store
from openexecutive.audit import decision_retention as dr
from openexecutive.audit import text_retention
from openexecutive.audit.kept_text import CODES_ONLY, DECISION_RECORDS
from openexecutive.audit.logger import AuditLogger, set_audit_logger
from openexecutive.config import get_settings
from openexecutive.memory import episodic
from openexecutive.monitoring import store as monitoring_store
from openexecutive.monitoring.models import OUTCOME_HELD_DIGEST

NOW = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
DUE = NOW - timedelta(days=183, seconds=1)
NOT_DUE = NOW - timedelta(days=183) + timedelta(seconds=1)
MARKER = "zq-decision-4b1e-supplier-terms"


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "episodic_memory.db"
    monkeypatch.setattr(episodic, "DB_PATH", path)
    monkeypatch.setattr(alerts_store, "DB_PATH", path)
    monkeypatch.delenv("CHAT_TURN_TEXT_DAYS", raising=False)
    episodic.initialize_db(path)
    alerts_store.initialize_db(path)
    monitoring_store.initialize_db(path)
    conn = sqlite3.connect(path)
    alert_approvals.ensure_schema(conn)
    conn.commit()
    conn.close()
    set_audit_logger(AuditLogger(path))
    monkeypatch.setattr(text_retention, "_cleared_on", None)
    monkeypatch.setattr(text_retention, "_slot_copies", lambda: [])
    yield path
    set_audit_logger(None)


def _audit(db: Path, event_type: str, at: datetime) -> int:
    conn = sqlite3.connect(db)
    try:
        cur = conn.execute(
            "INSERT INTO audit_log (ts, event_type, session_id, turn_id, actor, summary, details_json, full_json)"
            " VALUES (?, ?, 's1', 't1', 'user', ?, ?, ?)",
            (
                _stamp(at), event_type, f"{event_type}: {MARKER}",
                json.dumps({"reason": MARKER, "count": 3, "tool": "mcp:erpnext__get_doc", "seal": MARKER}),
                json.dumps({"text": MARKER}),
            ),
        )
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def _row(db: Path, table: str, row_id: int, key: str = "id") -> dict[str, Any]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return dict(conn.execute(f"SELECT * FROM {table} WHERE {key} = ?", (row_id,)).fetchone())  # noqa: S608
    finally:
        conn.close()


def _holds_marker(row: dict[str, Any]) -> bool:
    return any(MARKER in str(v) for v in row.values())


def _run(db: Path, now: datetime = NOW) -> int:
    return text_retention.clear_old_text(now, force=True)


# --------------------------------------------------------------------------- #
# 1, 2: the audit log
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("kind", sorted(DECISION_RECORDS))
def test_a_decision_row_loses_its_words_after_183_days_and_not_before(db: Path, kind: str) -> None:
    due, kept = _audit(db, kind, DUE), _audit(db, kind, NOT_DUE)
    _run(db)
    cleared = _row(db, "audit_log", due)
    assert not _holds_marker(cleared), "searched in every column"
    assert cleared["full_json"] is None
    assert cleared["summary"].endswith("(text cleared after 6 months)")
    assert json.loads(cleared["details_json"])["text_cleared"] == "decision_period"
    # The row, its time, kind, session, turn and actor stay; numbers too.
    assert (cleared["event_type"], cleared["session_id"], cleared["turn_id"], cleared["actor"]) == (
        kind, "s1", "t1", "user"
    )
    assert cleared["ts"] == _stamp(DUE) and json.loads(cleared["details_json"])["count"] == 3
    assert _holds_marker(_row(db, "audit_log", kept))


def test_a_tool_rows_name_stays_first(db: Path) -> None:
    row_id = _audit(db, "dynamic_workflow", DUE)
    _run(db)
    assert json.loads(_row(db, "audit_log", row_id)["details_json"])["tool"] == "mcp:erpnext__get_doc"


@pytest.mark.parametrize("kind", sorted(CODES_ONLY))
def test_a_codes_only_row_never_changes(db: Path, kind: str) -> None:
    row_id = _audit(db, kind, NOW - timedelta(days=800))
    before = _row(db, "audit_log", row_id)
    _run(db)
    assert _row(db, "audit_log", row_id) == before


def test_sealed_drafts_keep_their_whole_rows() -> None:
    sealed = {k for k in CODES_ONLY if k.startswith("erpnext_draft")} | {"watch_proposal"}
    assert sealed and not sealed & set(DECISION_RECORDS)


def test_a_run_leaves_one_private_marker_with_counts(db: Path) -> None:
    _audit(db, "fact_edited", DUE)
    _run(db)
    conn = sqlite3.connect(db)
    rows = conn.execute(
        "SELECT summary, details_json, private_to_person FROM audit_log WHERE event_type = 'audit_text_cleared'"
    ).fetchall()
    conn.close()
    marks = [json.loads(d) for _, d, _ in rows if json.loads(d).get("reason") == "decision_period"]
    assert len(marks) == 1 and marks[0]["audit_rows"] == 1 and marks[0]["days"] == 183
    assert all(MARKER not in s for s, _, _ in rows)


# --------------------------------------------------------------------------- #
# 3: the hold
# --------------------------------------------------------------------------- #


def test_the_hold_stops_it_and_the_first_run_after_clears(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    row_id = _audit(db, "goal_updated", DUE)
    card = _card(db, "dismissed", closed=DUE)
    monkeypatch.setenv("CHAT_TURN_TEXT_DAYS", "keep")
    assert get_settings().chat_turn_text_days == "keep"
    assert text_retention.clear_old_text(NOW) == 0
    assert _holds_marker(_row(db, "audit_log", row_id)) and _holds_marker(_row(db, "alerts", card))
    # The hold ends the same day: that day's run still clears.
    monkeypatch.delenv("CHAT_TURN_TEXT_DAYS")
    assert text_retention.clear_old_text(NOW) > 0
    assert not _holds_marker(_row(db, "audit_log", row_id)) and not _holds_marker(_row(db, "alerts", card))


def test_a_hold_that_cant_be_read_clears_nothing(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    row_id = _audit(db, "goal_updated", DUE)

    def unreadable() -> int:
        raise ValueError("bad setting")

    readable = text_retention.text_days
    monkeypatch.setattr(text_retention, "text_days", unreadable)
    assert text_retention.clear_old_text(NOW) == 0
    assert _holds_marker(_row(db, "audit_log", row_id))
    # Not marked done: once readable, the same day's run clears.
    monkeypatch.setattr(text_retention, "text_days", readable)
    assert text_retention.clear_old_text(NOW) > 0


# --------------------------------------------------------------------------- #
# 4: readers keep working on a cleared log
# --------------------------------------------------------------------------- #


def test_the_log_still_lists_a_cleared_row_by_kind_and_time(db: Path) -> None:
    from openexecutive.audit.logger import get_audit_logger

    _audit(db, "watchlist_research_added", DUE)
    _run(db)
    found = get_audit_logger().query(event_type="watchlist_research_added")
    assert len(found) == 1 and MARKER not in found[0].summary


# --------------------------------------------------------------------------- #
# 5: a client slot copy
# --------------------------------------------------------------------------- #


def test_a_slot_copy_is_cleared_too(db: Path, tmp_path: Path) -> None:
    import shutil

    _audit(db, "department_updated", DUE)
    _card(db, "resolved", closed=DUE)
    copy = tmp_path / "slot" / "state.db"
    copy.parent.mkdir()
    shutil.copy(db, copy)
    assert text_retention.clear_file(copy, NOW) >= 2
    assert MARKER.encode() not in copy.read_bytes()


# --------------------------------------------------------------------------- #
# 7: cards
# --------------------------------------------------------------------------- #


def _card(db: Path, status: str, *, closed: datetime | str | None = None, snoozed: bool = False,
          source: str = "watch", created: datetime = NOW - timedelta(days=900)) -> int:
    conn = sqlite3.connect(db)
    try:
        cur = conn.execute(
            "INSERT INTO alerts (source, external_id, severity, headline, body, suggested_action, status, created_at,"
            " review_note, why_now, question, choices, snoozed_until) VALUES (?, ?, 'medium', ?, ?, ?, 'unread', ?,"
            " ?, ?, ?, ?, ?)",
            (
                source, f"x-{status}-{closed}-{snoozed}-{source}", f"Pay {MARKER}", f"Body {MARKER}",
                f"Do {MARKER}", _stamp(created), MARKER, MARKER, MARKER, json.dumps([MARKER]),
                _stamp(NOW + timedelta(days=3)) if snoozed else None,
            ),
        )
        card = int(cur.lastrowid or 0)
        conn.execute(
            "INSERT INTO alert_approvals (alert_id, approved_at, edited_body, status, outcome, finished_at)"
            " VALUES (?, ?, ?, 'done', ?, ?)", (card, _stamp(created), f"edited {MARKER}", f"sent {MARKER}", None),
        )
        conn.execute("UPDATE alerts SET status = ? WHERE id = ?", (status, card))
        if closed is not None:
            conn.execute(
                "UPDATE alerts SET closed_at = ? WHERE id = ?",
                (closed if isinstance(closed, str) else _stamp(closed), card),
            )
        conn.commit()
        return card
    finally:
        conn.close()


def _approval(db: Path, card: int) -> dict[str, Any]:
    return _row(db, "alert_approvals", card, key="alert_id")


@pytest.mark.parametrize("status", alerts_store.CLOSED_STATUSES)
def test_a_card_closed_183_days_ago_loses_its_words(db: Path, status: str) -> None:
    due, kept = _card(db, status, closed=DUE), _card(db, status, closed=NOT_DUE)
    _run(db)
    card = _row(db, "alerts", due)
    assert not _holds_marker(card) and not _holds_marker(_approval(db, due))
    assert card["headline"] == "Card (text cleared after 6 months)"
    assert (card["status"], card["source"], card["severity"]) == (status, "watch", "medium")
    assert card["text_cleared_at"] is not None and card["closed_at"] == _stamp(DUE)
    assert _approval(db, due)["status"] == "done"
    # A second less: kept whole.
    assert _holds_marker(_row(db, "alerts", kept)) and _holds_marker(_approval(db, kept))


@pytest.mark.parametrize(("status", "snoozed"), [("unread", False), ("read", False), ("unread", True)])
def test_an_open_or_snoozed_card_of_any_age_is_never_cleared(db: Path, status: str, snoozed: bool) -> None:
    card = _card(db, status, snoozed=snoozed, created=NOW - timedelta(days=2000))
    _run(db)
    assert _holds_marker(_row(db, "alerts", card)) and _holds_marker(_approval(db, card))


def test_a_closed_card_with_no_readable_closing_time_is_not_yet_due(db: Path) -> None:
    card = _card(db, "dismissed", closed="not a time")
    _run(db)
    assert _holds_marker(_row(db, "alerts", card))


def test_the_age_runs_from_closing_not_from_creation(db: Path) -> None:
    # Made two years ago, closed yesterday: kept.
    card = _card(db, "ack", closed=NOW - timedelta(days=1), created=NOW - timedelta(days=730))
    _run(db)
    assert _holds_marker(_row(db, "alerts", card))


def test_a_drafted_document_is_never_cleared(db: Path) -> None:
    card = _card(db, "dismissed", closed=DUE, source="artifact")
    _run(db)
    assert _holds_marker(_row(db, "alerts", card))


def test_closing_and_reopening_set_the_closing_time(db: Path) -> None:
    card = _card(db, "unread")
    assert _row(db, "alerts", card)["closed_at"] is None
    alerts_store.set_status(card, "dismissed", db_path=db)
    closed = _row(db, "alerts", card)["closed_at"]
    assert closed is not None and closed.endswith("Z")
    # Another closed status keeps the first closing time.
    alerts_store.set_status(card, "resolved", db_path=db)
    assert _row(db, "alerts", card)["closed_at"] == closed
    alerts_store.set_status(card, "unread", db_path=db)
    assert _row(db, "alerts", card)["closed_at"] is None


def test_cards_closed_before_the_upgrade_are_never_cleared_early(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, external_id TEXT, source TEXT NOT NULL,"
        " severity TEXT NOT NULL, headline TEXT NOT NULL, body TEXT NOT NULL, suggested_action TEXT DEFAULT '',"
        " topic_tags TEXT DEFAULT '[]', channels_attempted TEXT DEFAULT '[]', channels_delivered TEXT DEFAULT '[]',"
        " dedup_key TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'unread', created_at TEXT NOT NULL,"
        " UNIQUE(source, external_id))"
    )
    conn.execute(
        "CREATE TABLE alert_approvals (id INTEGER PRIMARY KEY AUTOINCREMENT, alert_id INTEGER NOT NULL,"
        " approved_by_person_id INTEGER, approved_at TEXT NOT NULL, edited_body TEXT,"
        " status TEXT NOT NULL DEFAULT 'running', outcome TEXT NOT NULL DEFAULT '', session_id TEXT, finished_at TEXT)"
    )
    old = _stamp(NOW - timedelta(days=900))
    for i, status in enumerate(("dismissed", "ack", "unread", "dismissed"), 1):
        conn.execute(
            "INSERT INTO alerts (id, source, severity, headline, body, status, created_at)"
            " VALUES (?, 'watch', 'low', 'h', 'b', ?, ?)", (i, status, old),
        )
    # The approved card's approval finished 400 days ago: its real closing time.
    conn.execute(
        "INSERT INTO alert_approvals (alert_id, approved_at, status, finished_at) VALUES (2, ?, 'done', ?)",
        (old, (NOW - timedelta(days=400)).isoformat()),
    )
    # A failed approval 400 days ago left card 4 open; it was dismissed later.
    conn.execute(
        "INSERT INTO alert_approvals (alert_id, approved_at, status, finished_at) VALUES (4, ?, 'failed', ?)",
        (old, (NOW - timedelta(days=400)).isoformat()),
    )
    conn.commit()
    conn.close()
    alerts_store.initialize_db(path)
    rows = {r["id"]: r["closed_at"] for r in (
        _row(path, "alerts", i) for i in (1, 2, 3, 4)
    )}
    assert rows[3] is None
    assert rows[2] == (NOW - timedelta(days=400)).isoformat()
    # No closing time to go by: from the upgrade, so never early.
    # No closing time to go by (a dismissed card, whatever its approvals
    # say): from the upgrade, so never early.
    for i in (1, 4):
        assert datetime.fromisoformat(rows[i].replace("Z", "+00:00")) > datetime.now(UTC) - timedelta(minutes=5)


# --------------------------------------------------------------------------- #
# Signals from watched public sources
# --------------------------------------------------------------------------- #


def _signal(db: Path, n: int, *, captured: datetime, outcome: str | None = "promoted",
            processed: datetime | None = None) -> int:
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO watchlist (id, slug, signal_type, target, created_at)"
            " VALUES (1, 'w', 'page_watch', 'https://example.com', ?)", (_stamp(NOW),),
        )
        cur = conn.execute(
            "INSERT INTO external_signals (watchlist_id, source_kind, source_external_id, captured_at,"
            " normalized_summary, raw_payload_json, provenance_url, dedup_key, processed_at, processed_outcome,"
            " enrichment_json) VALUES (1, 'page', ?, ?, ?, ?, 'https://example.com', ?, ?, ?, ?)",
            (
                f"e{n}", _stamp(captured), f"Page says {MARKER}", json.dumps({"text": MARKER}), f"d{n}",
                _stamp(processed or captured) if outcome else None, outcome, json.dumps({"note": MARKER}),
            ),
        )
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def test_a_dealt_with_signal_loses_its_words_after_183_days(db: Path) -> None:
    due = _signal(db, 1, captured=DUE)
    new = _signal(db, 2, captured=NOT_DUE)
    held = _signal(db, 3, captured=DUE, outcome=OUTCOME_HELD_DIGEST)
    waiting = _signal(db, 4, captured=DUE, outcome=None)
    # Captured long ago, dealt with recently: counted from when it was dealt with.
    late = _signal(db, 5, captured=NOW - timedelta(days=400), processed=NOT_DUE)
    _run(db)
    cleared = _row(db, "external_signals", due)
    assert not _holds_marker(cleared)
    assert (cleared["dedup_key"], cleared["provenance_url"], cleared["processed_outcome"]) == (
        "d1", "https://example.com", "promoted"
    )
    for kept in (new, held, waiting, late):
        assert _holds_marker(_row(db, "external_signals", kept))


def test_clearing_twice_changes_nothing_more(db: Path) -> None:
    _audit(db, "fact_edited", DUE)
    _card(db, "dismissed", closed=DUE)
    _signal(db, 1, captured=DUE)
    first = dr.clear_live(NOW)
    assert (first.audit, first.cards, first.approvals, first.signals) == (1, 1, 1, 1)
    assert dr.clear_live(NOW).total == 0


def test_a_cleared_card_cant_be_reopened(db: Path) -> None:
    card = _card(db, "dismissed", closed=DUE)
    _run(db)
    assert alerts_store.reopen_alert(card, db_path=db) is False
    assert _row(db, "alerts", card)["status"] == "dismissed"
    # One not yet cleared still can.
    other = _card(db, "dismissed", closed=NOT_DUE)
    assert alerts_store.reopen_alert(other, db_path=db) is True


def test_an_address_in_a_cleared_cards_dedup_key_is_hashed_and_its_prefix_kept(db: Path) -> None:
    card = _card(db, "dismissed", closed=DUE)
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE alerts SET dedup_key = 'private:raised_by:Sam.Out@Vendor.example:invoice' WHERE id = ?", (card,)
    )
    conn.commit()
    conn.close()
    _run(db)
    key = _row(db, "alerts", card)["dedup_key"]
    assert key.startswith("private:raised_by:addr-") and key.endswith(":invoice")
    assert "@" not in key and "vendor" not in key.lower()


def test_a_card_reopened_after_clearing_clears_again_when_it_next_closes(db: Path) -> None:
    card = _card(db, "dismissed", closed=DUE)
    _run(db)
    # Reopened outside reopen_alert (any status change), then given new words.
    conn = sqlite3.connect(db)
    conn.execute("UPDATE alerts SET status = 'unread', body = ? WHERE id = ?", (f"new {MARKER}", card))
    conn.commit()
    conn.close()
    assert _row(db, "alerts", card)["text_cleared_at"] is None
    conn = sqlite3.connect(db)
    conn.execute("UPDATE alerts SET status = 'dismissed' WHERE id = ?", (card,))
    conn.execute("UPDATE alerts SET closed_at = ? WHERE id = ?", (_stamp(DUE), card))
    conn.commit()
    conn.close()
    _run(db)
    assert not _holds_marker(_row(db, "alerts", card))


def test_the_first_run_marker_was_renamed_for_slot_copies_on_disk() -> None:
    assert text_retention.FIRST_RUN not in ("first_run_all_kinds",)
