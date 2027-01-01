"""Records of decisions lose their words 183 days after the decision.

The audit log keeps the words of the kinds ``audit.kept_text`` lists as
``DECISION_RECORDS`` (a company fact, a card and what became of it, a
department or goal, what is watched and why, what a watched public source
said, a document's or workflow's name, the reason typed when pausing), so
that a decision says what it was. After ``DECISION_DAYS`` those words go
too, from three places, the row itself staying:

- **The audit log's decision rows**, counted from the row's own time: cleared
  as the period clears the others (``logger.redact_decision_rows``), with the
  reason ``decision_period``: ``full_json`` emptied, the summary cut to the
  kind of row and "(text cleared after 6 months)", the details to numbers,
  flags and names.
- **Closed cards** (``alerts``: decided, dismissed, done or lapsed, see
  ``alerts.store.CLOSED_STATUSES``), counted from when the card closed
  (``closed_at``). A card is itself a record of its decision, so it loses the
  same words: its headline becomes "Card (text cleared after 6 months)", and
  its text, suggested action, review notes, question and choices are
  emptied, with its approvals' edited text and typed outcome. Its kind,
  status, times, people and codes stay. An open or snoozed card is never
  touched, whatever its age, nor a drafted document (``source = 'artifact'``),
  which its owner keeps. A card with no readable closing time is not yet due.
- **Signals from watched public sources** (``external_signals``), counted
  from when they were dealt with (``processed_at``): the summary, the page's
  payload and its enrichment. Their link, times, outcome and dedup key stay,
  so nothing fires twice. A signal held for a digest
  (``monitoring.models.OUTCOME_HELD_DIGEST``) is kept until it is sent.

In a cleared card's dedup key, an address (an outside sender's can be there)
is replaced by its hash; the key's prefixes stay, as readers match on them. A cleared card can't be
reopened (``alerts.store.reopen_alert``).

``CODES_ONLY`` rows (sealed drafts among them) are never touched, so a seal is
still checked against whole rows. Tables that hold what is true today (a
fact, goal or department as it is now) keep their words: the app uses them.

It runs in the daily pass (``text_retention.clear_old_text``) on the live
files, with the same ``secure_delete`` and write-ahead-log checkpoint, and on
a client slot's copy whenever ``text_retention.clear_file`` clears one: on
the first run after the upgrade, and when a copy is saved or restored. A legal hold (``CHAT_TURN_TEXT_DAYS=keep``)
stops it, and a hold that can't be read counts as on.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

DECISION_DAYS = 183
REASON = "decision_period"
WHY = " after 6 months"
CLEARED = "(text cleared after 6 months)"
CARD_HEADLINE = f"Card {CLEARED}"


@dataclass(frozen=True)
class Cleared:
    """How many rows lost their words, by place."""

    audit: int = 0
    cards: int = 0
    approvals: int = 0
    signals: int = 0

    @property
    def total(self) -> int:
        return self.audit + self.cards + self.approvals + self.signals

    def __add__(self, other: Cleared) -> Cleared:
        return Cleared(
            self.audit + other.audit, self.cards + other.cards,
            self.approvals + other.approvals, self.signals + other.signals,
        )


# An address in a card's dedup key ("raised_by:<email>:..."). Only the
# address is replaced, so the key's prefixes ("private:", a job's own) still
# say what they say: several readers match on them.
_ADDRESS_RE = re.compile(r"[^\s:()<>,;@]+@[^\s:()<>,;@]+")


def _hashed_address(match: re.Match[str]) -> str:
    return "addr-" + hashlib.sha256(match.group(0).strip().lower().encode()).hexdigest()[:16]


def cutoff(now: datetime) -> datetime:
    return now.astimezone(UTC) - timedelta(days=DECISION_DAYS)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}


def clear_audit(conn: sqlite3.Connection, now: datetime) -> int:
    if "ts" not in _columns(conn, "audit_log"):
        return 0
    from openexecutive.audit.logger import redact_decision_rows

    return redact_decision_rows(conn, _stamp(cutoff(now)), why=WHY, reason=REASON)


def clear_cards(conn: sqlite3.Connection, now: datetime) -> tuple[int, int]:
    """(cards, approval rows) whose words were cleared."""
    cols = _columns(conn, "alerts")
    if not {"closed_at", "text_cleared_at"} <= cols:
        return 0, 0
    from openexecutive.alerts.store import CLOSED_STATUSES

    marks = ",".join("?" for _ in CLOSED_STATUSES)
    ids = [r[0] for r in conn.execute(
        f"SELECT id FROM alerts WHERE status IN ({marks}) AND source != 'artifact'"  # noqa: S608
        " AND text_cleared_at IS NULL AND julianday(closed_at) < julianday(?)",
        (*CLOSED_STATUSES, _stamp(cutoff(now))),
    )]
    if not ids:
        return 0, 0
    emptied = [c for c in ("body", "suggested_action", "review_note", "recommended_move", "why_now", "question")
               if c in cols]
    sets = ", ".join(
        ["headline = ?", "text_cleared_at = ?", *(f"{c} = ''" for c in emptied)]
        + (["choices = '[]'"] if "choices" in cols else [])
    )
    approvals = 0
    has_approvals = {"edited_body", "outcome"} <= _columns(conn, "alert_approvals")
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        q = ",".join("?" * len(chunk))
        if "dedup_key" in cols:
            conn.executemany("UPDATE alerts SET dedup_key = ? WHERE id = ?", [
                (_ADDRESS_RE.sub(_hashed_address, str(key)), card)
                for card, key in conn.execute(f"SELECT id, dedup_key FROM alerts WHERE id IN ({q})", chunk)  # noqa: S608
                if key and _ADDRESS_RE.search(str(key))
            ])
        conn.execute(f"UPDATE alerts SET {sets} WHERE id IN ({q})", (CARD_HEADLINE, _stamp(now), *chunk))  # noqa: S608
        if has_approvals:
            approvals += conn.execute(
                f"UPDATE alert_approvals SET edited_body = NULL, outcome = '' WHERE alert_id IN ({q})"  # noqa: S608
                " AND (edited_body IS NOT NULL OR outcome != '')",
                chunk,
            ).rowcount
    return len(ids), approvals


def clear_signals(conn: sqlite3.Connection, now: datetime) -> int:
    cols = _columns(conn, "external_signals")
    if not {"captured_at", "processed_at", "normalized_summary"} <= cols:
        return 0
    from openexecutive.monitoring.models import OUTCOME_HELD_DIGEST

    extra = [f"{c} = '{{}}'" for c in ("raw_payload_json", "enrichment_json") if c in cols]
    return conn.execute(
        f"UPDATE external_signals SET {', '.join(['normalized_summary = ?', *extra])}"  # noqa: S608
        " WHERE processed_at IS NOT NULL AND COALESCE(processed_outcome, '') != ?"
        " AND julianday(processed_at) < julianday(?) AND normalized_summary != ?",
        (CLEARED, OUTCOME_HELD_DIGEST, _stamp(cutoff(now)), CLEARED),
    ).rowcount


def clear_connection(conn: sqlite3.Connection, now: datetime, *, audit: bool = True, rest: bool = True) -> Cleared:
    """Every place on ``conn`` that has the tables; the caller has checked
    the hold, set ``secure_delete`` and commits. Raises on a database error."""
    cards, approvals = clear_cards(conn, now) if rest else (0, 0)
    return Cleared(
        audit=clear_audit(conn, now) if audit else 0,
        cards=cards,
        approvals=approvals,
        signals=clear_signals(conn, now) if rest else 0,
    )


def clear_live(now: datetime) -> Cleared:
    """The live files: the audit log's, and the one the cards and signals are
    in (the same file unless configured apart). Raises on a database error."""
    from openexecutive.alerts import store as alerts_store
    from openexecutive.audit.logger import get_audit_logger
    from openexecutive.monitoring import store as monitoring_store

    audit_path = Path(get_audit_logger()._db_path)
    places: dict[Path, tuple[bool, bool]] = {}
    for path, flags in (
        (audit_path, (True, False)),
        (Path(alerts_store._resolve_db_path(None)), (False, True)),
        (Path(monitoring_store._resolve_db_path(None)), (False, True)),
    ):
        key = path.resolve()
        audit, rest = places.get(key, (False, False))
        places[key] = (audit or flags[0], rest or flags[1])
    total = Cleared()
    for path, (audit, rest) in places.items():
        if not path.exists():
            continue
        conn = sqlite3.connect(str(path), timeout=30.0)
        try:
            conn.execute("PRAGMA secure_delete=ON")
            done = clear_connection(conn, now, audit=audit, rest=rest)
            conn.commit()
            if done.total:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        total = total + done
    return total
