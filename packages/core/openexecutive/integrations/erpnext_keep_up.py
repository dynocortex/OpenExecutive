"""``POST /webhook/erpnext/alert-updates``: ERPNext saying an alert's
document moved, so the alert closes, updates or applies again.

**Who is speaking.** The site, with the key it signs the panel with
(``ERPNEXT_PANEL_PUBLIC_KEYS``), over the exact body, for its own audience
``AUDIENCE``, so an alert's or a change notice's assertion is no good here
and this one is no good there. oe_connector runs the alert's own rule again
for the one document that moved, as the service user that raised it, and
sends the answer; nothing runs unattended here.

**What crosses.** Fixed shapes only (the shared ``keep_up_vector.json``):
a kind both apps list (``ERPNEXT_KEEP_UP`` here), the alert's own key, a
state, a reason code from the kind's list, a day, a document name (in
change notices' name shape), a sequence number and the kind's figures. No
free text: nothing reaches triage, and only that name, on the principal's
own row's note, can reach a model that reads the board.

**What it does,** for every alert row of the ref (the principal's, each
named copy, each reader group's copy, a demo's shared one), in one write
transaction:

- **cleared:** an open row closes as ``resolved`` with the verdict
  ``erp_moved`` and a reason line in code's words ("Paid on Dec 2"); its
  outreach is voided, as an expired alert's is. A row a person reopened by
  hand never closes again: it only gets the line as a note.
- **current:** an open row gets a note of what changed ("Now 3,200.00 USD
  outstanding, was 8,320.00 USD (Dec 2)") and its TTL runs again from now; a
  row this module closed applies again and is reopened.

**Order.** Each update carries oe_connector's ``seq``, never reused; so do
the events that raise these kinds. Per ref, an update applies only when its
``seq`` is larger than the last one applied, and a "cleared" only when it is
larger than the raising event's too, so a "cleared" retried late never
closes an alert raised again since. A "current" never closes anything, so
an event triage folds into an existing row can't make it stale.

**Who sees what.** Figures, and the document that moved, go only on the
principal's own row; a row that names readers (a named copy or a reader
group's), or a shared demo row, gets a line without them.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import sqlite3
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from openexecutive.api.caller import CallerKeysError, JtiLedger
from openexecutive.integrations import erpnext_panel
from openexecutive.integrations.erpnext_panel import (
    PanelRefused,
    panel_keys,
    verify_panel_assertion,
)

logger = logging.getLogger(__name__)

router = APIRouter()

PATH = "/webhook/erpnext/alert-updates"
ASSERTION_HEADER = erpnext_panel.ASSERTION_HEADER
AUDIENCE = "openexecutive-erpnext-alert-updates"
MAX_UPDATES = 50
MAX_BODY_BYTES = 128 * 1024
POSTS_PER_MINUTE = 60
UPDATES_PER_HOUR = 1000
# At most this many alerts closed an hour: past it, closing stops for the
# hour (logged, audited); the rest close on a later answer or at their TTL.
CLOSES_PER_HOUR = 100
_MAX_SEQ = 2**63 - 1

VERDICT = "erp_moved"
NOTED_VERDICT = "erp_noted"
SOURCE = "erpnext"

_ledger = JtiLedger()
_posts: deque[float] = deque()
_updates: deque[float] = deque()
_closes: deque[float] = deque()


@dataclass(frozen=True)
class KindSpec:
    """A kind's fixed lists, as keep_up_vector.json gives them."""

    reasons: dict[str, str]
    figures: tuple[str, ...]
    by: frozenset[str]
    # Whether an update may name no document (the hourly credit check).
    by_optional: bool = False


KINDS: dict[str, KindSpec] = {
    "overdue_receivable": KindSpec(
        reasons={
            "paid": "Paid on {day}",
            "credited": "Credited on {day}",
            "cancelled": "Cancelled on {day}",
            "below_threshold": "Paid down below the alert's amount on {day}",
        },
        figures=("outstanding", "currency"),
        by=frozenset({"Sales Invoice", "Payment Entry", "Journal Entry"}),
    ),
    "credit_hold": KindSpec(
        reasons={
            "submitted": "Submitted on {day}",
            "deleted": "Deleted on {day}",
            "within_limit": "Within its credit limit since {day}",
            "check_off": "Credit check off for this customer since {day}",
        },
        figures=("over", "limit", "currency"),
        by=frozenset({"Sales Order", "Payment Entry"}),
        by_optional=True,
    ),
    "stock_below_reorder": KindSpec(
        reasons={
            "ordered": "Ordered on {day}",
            "requested": "Requested on {day}",
            "received": "Received on {day}",
            "above_reorder": "Back above its reorder level since {day}",
        },
        figures=("projected", "reorder_level"),
        by=frozenset({
            "Purchase Order", "Material Request", "Purchase Receipt", "Stock Entry", "Stock Reconciliation",
            "Delivery Note", "Sales Order",
        }),
    ),
}
_UPDATE_KEYS = frozenset({"kind", "key", "state", "reason", "on", "seq", "by", "figures"})
_CURRENCY_RE = re.compile(r"[A-Z]{3}")
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
# The readers a named alert's, or a reader group's copy's, dedup_key ends
# with (alerts.pipeline).
_NAMED_SUFFIX_RE = re.compile(r":(?:named|readers):[1-9][0-9]*(?:,[1-9][0-9]*)*\Z")


def enabled_kinds() -> frozenset[str]:
    """``ERPNEXT_KEEP_UP``: the kinds this install keeps up, of ours."""
    from openexecutive.config import get_settings

    return frozenset(get_settings().erpnext_keep_up) & frozenset(KINDS)


# --------------------------------------------------------------------------- #
# What an update is
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Update:
    kind: str
    key: str
    state: str
    reason: str | None
    on: date
    seq: int
    by_doctype: str
    by_name: str
    figures: dict[str, Any] | None

    @property
    def ref(self) -> str:
        return f"erpnext:{self.kind}:{self.key}"


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def parse_figures(kind: str, raw: object) -> dict[str, Any] | None:
    """The kind's figures, all present and within their bounds (the
    contract's), or None."""
    spec = KINDS.get(kind)
    if spec is None or not isinstance(raw, dict) or set(raw) != set(spec.figures):
        return None
    out: dict[str, Any] = {}
    for name in spec.figures:
        value = raw[name]
        if name == "currency":
            if not isinstance(value, str) or not _CURRENCY_RE.fullmatch(value):
                return None
            out[name] = value
            continue
        number = _number(value)
        if number is None or abs(number) > 1e15:
            return None
        if name in ("outstanding", "over", "reorder_level") and number <= 0:
            return None
        if name == "limit" and number < 0:
            return None
        out[name] = number
    return out


def _key_fits(kind: str, key: object) -> bool:
    from openexecutive.integrations.erpnext_events import _KEY_RE

    if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
        return False
    if ":named:" in key or ":readers:" in key:
        # A key ending as a named copy's or a reader group's copy's dedup_key
        # does would read as another ref's copy (pipeline: ``<ref>:named:<ids>``,
        # ``<ref>:readers:<ids>``), and as the principal's own row there.
        return False
    if kind == "credit_hold":
        company, _, order = key.rpartition(":")
        return bool(company.strip()) and bool(order.strip())
    if kind == "stock_below_reorder":
        item, _, warehouse = key.partition("@")
        return bool(item.strip()) and bool(warehouse.strip())
    return True


def _seq(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= _MAX_SEQ:
        return None
    return value


def parse_update(raw: object, kinds: frozenset[str]) -> Update | None:
    """One update in its exact shape, of a kind both apps list, or None."""
    from openexecutive.integrations.erpnext_change_notices import _NAME_RE

    if not isinstance(raw, dict) or set(raw) != _UPDATE_KEYS:
        return None
    kind, key, state, reason = raw["kind"], raw["key"], raw["state"], raw["reason"]
    if not isinstance(kind, str) or kind not in kinds or kind not in KINDS or not _key_fits(kind, key):
        return None
    spec = KINDS[kind]
    on_raw, seq = raw["on"], _seq(raw["seq"])
    if not isinstance(on_raw, str) or not _DAY_RE.fullmatch(on_raw) or seq is None:
        return None
    try:
        on = date.fromisoformat(on_raw)
    except ValueError:
        return None
    by = raw["by"]
    if by is None:
        if not spec.by_optional:
            return None
        by_doctype = by_name = ""
    else:
        if not isinstance(by, dict) or set(by) != {"doctype", "name"}:
            return None
        by_doctype, by_name = by["doctype"], by["name"]
        if (
            not isinstance(by_doctype, str) or by_doctype not in spec.by or not isinstance(by_name, str)
            or not _NAME_RE.fullmatch(by_name)
        ):
            return None
    if state == "cleared":
        if not isinstance(reason, str) or reason not in spec.reasons or raw["figures"] is not None:
            return None
        figures = None
    elif state == "current":
        figures = parse_figures(kind, raw["figures"])
        if reason is not None or figures is None:
            return None
    else:
        return None
    return Update(kind=kind, key=str(key), state=str(state), reason=reason, on=on, seq=seq,
                  by_doctype=str(by_doctype), by_name=str(by_name), figures=figures)


def parse_envelope(raw: Any) -> list[Any]:
    """The updates of a well-formed ``{"updates": [...]}``, at most
    ``MAX_UPDATES``; raises ValueError otherwise (the route's 400)."""
    if not isinstance(raw, dict) or set(raw) != {"updates"} or not isinstance(raw["updates"], list):
        raise ValueError('The body is {"updates": [...]}.')
    if len(raw["updates"]) > MAX_UPDATES:
        raise ValueError(f"At most {MAX_UPDATES} updates a request.")
    return list(raw["updates"])


# --------------------------------------------------------------------------- #
# What this install keeps per ref
# --------------------------------------------------------------------------- #

_DDL = (
    """CREATE TABLE IF NOT EXISTS erpnext_keep_up (
        ref TEXT PRIMARY KEY,
        raised_seq INTEGER NOT NULL DEFAULT 0,
        applied_seq INTEGER NOT NULL DEFAULT 0,
        figures TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS erpnext_keep_up_reopened (
        alert_id INTEGER PRIMARY KEY,
        reopened_at TEXT NOT NULL
    )""",
)


def _ensure(conn: sqlite3.Connection) -> None:
    for statement in _DDL:
        conn.execute(statement)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def raised(kind: str, key: str, seq: object, figures: object, db_path: Path | None = None) -> None:
    """An event of a kept-up kind arrived: keep its ``seq`` (the larger of
    what's kept and this, so a resend of an open alert's event never lowers
    it; an event from before seqs counts as 0) and its figures, the "was" of
    a later update. Never raises."""
    from openexecutive.alerts import store

    if kind not in KINDS:
        return
    number = _seq(seq)
    if number is None:
        # An event from before seqs, or a bad one: its alert keeps no order,
        # so only a later update's own seq decides.
        logger.warning("erpnext keep-up: an event of kind=%s carried no usable seq", kind)
        number = 0
    try:
        kept = parse_figures(kind, figures)
        ref = f"erpnext:{kind}:{key}"
        store.initialize_db(db_path)
        with store._get_conn(db_path) as conn:
            _ensure(conn)
            conn.execute(
                "INSERT INTO erpnext_keep_up (ref, raised_seq, figures, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(ref) DO UPDATE SET raised_seq = MAX(raised_seq, excluded.raised_seq), "
                "figures = CASE WHEN excluded.figures != '' THEN excluded.figures ELSE figures END, "
                "updated_at = excluded.updated_at",
                (ref, number, json.dumps(kept, sort_keys=True) if kept else "", _now()),
            )
    except Exception:
        logger.exception("erpnext keep-up: couldn't keep an event's seq")


def reopened_by_hand(alert_id: int, db_path: Path | None = None) -> None:
    """A person reopened this alert: keep-up never closes it again (a later
    "cleared" only adds a note). Never raises."""
    from openexecutive.alerts import store

    try:
        with store._get_conn(db_path) as conn:
            _ensure(conn)
            conn.execute(
                "INSERT OR REPLACE INTO erpnext_keep_up_reopened (alert_id, reopened_at) VALUES (?, ?)",
                (alert_id, _now()),
            )
    except sqlite3.Error:
        logger.exception("erpnext keep-up: couldn't mark a hand reopen")


# --------------------------------------------------------------------------- #
# The words
# --------------------------------------------------------------------------- #


def _day(day: date) -> str:
    return f"{day:%b} {day.day}"


def _amount(value: float) -> str:
    return f"{value:,.2f}"


def _qty(value: float) -> str:
    text = f"{round(value, 3):.3f}".rstrip("0").rstrip(".")
    return text or "0"


def reason_line(update: Update, *, own: bool) -> str:
    """A cleared update in code's words; the document that moved only on the
    principal's own row (``own``)."""
    line = KINDS[update.kind].reasons[str(update.reason)].format(day=_day(update.on))
    return f"{line} · {update.by_name}" if own and update.by_name else line


def figures_line(update: Update, was: dict[str, Any] | None, *, own: bool) -> str:
    """A current update in code's words: its figures (and what they were)
    on the principal's own row only."""
    when = _day(update.on)
    if not own:
        return f"Still applies; changed on {when}"
    now = update.figures or {}
    if update.kind == "overdue_receivable":
        currency = now["currency"]
        text = f"Now {_amount(now['outstanding'])} {currency} outstanding"
        if was and was.get("currency") == currency:
            text += f", was {_amount(was['outstanding'])} {currency}"
    elif update.kind == "credit_hold":
        currency = now["currency"]
        text = f"Now {_amount(now['over'])} {currency} over its limit of {_amount(now['limit'])} {currency}"
        if was and was.get("currency") == currency:
            text += f", was {_amount(was['over'])} {currency} over"
    else:
        text = f"Projected now {_qty(now['projected'])}"
        if was:
            text += f", was {_qty(was['projected'])}"
        text += f" (reorder level {_qty(now['reorder_level'])})"
    return f"{text} ({when})"


def again_line(update: Update) -> str:
    return f"Applies again since {_day(update.on)}"


# --------------------------------------------------------------------------- #
# Applying an update
# --------------------------------------------------------------------------- #


def _rows(conn: sqlite3.Connection, ref: str) -> list[sqlite3.Row]:
    """Every alert row of ``ref``: the principal's (``private:<ref>``), each
    named copy (``private:<ref>:named:<ids>``) and reader group's copy
    (``private:<ref>:readers:<ids>``, alerts.readers), matched exactly, and
    a demo's shared one (``<ref>``). Never a bare prefix: keys hold colons."""
    private = f"private:{ref}"
    rows = conn.execute(
        "SELECT * FROM alerts WHERE source = ? AND (dedup_key IN (?, ?) OR substr(dedup_key, 1, ?) = ? "
        "OR substr(dedup_key, 1, ?) = ?)",
        (SOURCE, private, ref, len(private) + 7, private + ":named:", len(private) + 9, private + ":readers:"),
    ).fetchall()
    return [
        r for r in rows
        if r["dedup_key"] in (private, ref) or _NAMED_SUFFIX_RE.fullmatch(r["dedup_key"][len(private):])
    ]


def _own(row: sqlite3.Row, ref: str) -> bool:
    """The principal's own row: private, naming no readers."""
    return bool(row["dedup_key"] == f"private:{ref}")


def _room_to_close(now: float, count: int) -> bool:
    while _closes and now - _closes[0] > 3600:
        _closes.popleft()
    return len(_closes) + count <= CLOSES_PER_HOUR


@dataclass
class Applied:
    """What one update did, by alert id: closed, noted, updated, reopened."""

    outcome: str
    closed: list[int]
    noted: list[int]
    updated: list[int]
    reopened: list[int]


def apply(update: Update, db_path: Path | None = None) -> Applied:
    """Apply ``update`` to every row of its ref, in one write transaction;
    ``outcome`` is ``stale`` (an older or repeated seq: nothing done),
    ``capped`` (the hour's closes used up), ``none`` (no row) or ``done``."""
    from openexecutive.alerts import store

    out = Applied("done", [], [], [], [])
    store.initialize_db(db_path)
    with store._get_conn(db_path) as conn:
        _ensure(conn)
        conn.execute("BEGIN IMMEDIATE")
        kept = conn.execute(
            "SELECT raised_seq, applied_seq, figures FROM erpnext_keep_up WHERE ref = ?", (update.ref,)
        ).fetchone()
        raised_seq = int(kept["raised_seq"]) if kept else 0
        applied_seq = int(kept["applied_seq"]) if kept else 0
        # A "cleared" must also be newer than the event that raised the
        # alert; a "current" only newer than the last answer applied.
        floor = max(raised_seq, applied_seq) if update.state == "cleared" else applied_seq
        if update.seq <= floor:
            out.outcome = "stale"
            return out
        was = json.loads(kept["figures"]) if kept and kept["figures"] else None
        rows = _rows(conn, update.ref)
        hand = {
            int(r["alert_id"]) for r in conn.execute(
                f"SELECT alert_id FROM erpnext_keep_up_reopened WHERE alert_id IN ({','.join('?' * len(rows))})",
                [r["id"] for r in rows],
            )
        } if rows else set()
        now = _now()
        if update.state == "cleared":
            open_rows = [r for r in rows if r["status"] == "unread"]
            to_close = [r for r in open_rows if int(r["id"]) not in hand]
            if to_close and not _room_to_close(time.monotonic(), len(to_close)):
                # Nothing applied, so the seq isn't kept: a later answer may close it.
                out.outcome = "capped"
                return out
            for r in open_rows:
                own = _own(r, update.ref)
                line = reason_line(update, own=own)
                if int(r["id"]) in hand:
                    conn.execute(
                        "UPDATE alerts SET review_verdict = ?, review_note = ?, last_reviewed_at = ? WHERE id = ?",
                        (NOTED_VERDICT, line[:400], now, r["id"]),
                    )
                    out.noted.append(int(r["id"]))
                else:
                    conn.execute(
                        "UPDATE alerts SET status = 'resolved', review_verdict = ?, review_note = ?, "
                        "last_reviewed_at = ? WHERE id = ? AND status = 'unread'",
                        (VERDICT, line[:400], now, r["id"]),
                    )
                    _closes.append(time.monotonic())
                    out.closed.append(int(r["id"]))
        else:
            # The same figures again, or older than the event that raised
            # the alert (its figures are newer): an open row has nothing new
            # to say, and the kept figures stay.
            older = update.seq <= raised_seq
            same = older or was == update.figures
            # Of the rows this closed, only each copy's newest applies again
            # (a row a month: never last months' too, as duplicates).
            newest: dict[str, int] = {}
            for r in rows:
                if r["status"] == "resolved" and r["review_verdict"] == VERDICT:
                    newest[r["dedup_key"]] = max(newest.get(r["dedup_key"], 0), int(r["id"]))
            if any(r["status"] == "unread" and r["dedup_key"] in newest for r in rows):
                # A copy already open again (a new month's event): none reopens.
                newest = {k: v for k, v in newest.items()
                          if not any(r["status"] == "unread" and r["dedup_key"] == k for r in rows)}
            for r in rows:
                own = _own(r, update.ref)
                if r["status"] == "unread":
                    line = figures_line(update, was, own=own)
                    if same or r["review_note"] == line:
                        continue
                    conn.execute(
                        "UPDATE alerts SET review_verdict = ?, review_note = ?, last_reviewed_at = ?, "
                        "last_seen_at = ? WHERE id = ?",
                        (NOTED_VERDICT, line[:400], now, now, r["id"]),
                    )
                    out.updated.append(int(r["id"]))
                elif newest.get(r["dedup_key"]) == int(r["id"]):
                    # Only an alert this module closed applies again: never one
                    # a person dismissed or approved, nor one that expired.
                    conn.execute(
                        "UPDATE alerts SET status = 'unread', review_verdict = ?, review_note = ?, "
                        "last_reviewed_at = ?, last_seen_at = ?, snoozed_until = NULL WHERE id = ?",
                        (NOTED_VERDICT, again_line(update)[:400], now, now, r["id"]),
                    )
                    out.reopened.append(int(r["id"]))
        conn.execute(
            "INSERT INTO erpnext_keep_up (ref, applied_seq, figures, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(ref) DO UPDATE SET applied_seq = excluded.applied_seq, "
            "figures = CASE WHEN excluded.figures != '' THEN excluded.figures ELSE figures END, "
            "updated_at = excluded.updated_at",
            (
                update.ref, update.seq,
                json.dumps(update.figures, sort_keys=True)
                if update.figures and update.seq > raised_seq else "",
                now,
            ),
        )
        if not rows:
            out.outcome = "none"
    for alert_id in out.closed:
        _void_outreach(alert_id, db_path)
    return out


def _void_outreach(alert_id: int, db_path: Path | None) -> None:
    from openexecutive.alerts import lifecycle, store

    alert = store.get_alert(alert_id, db_path)
    if alert is not None:
        lifecycle.resolve_alert_outreach(alert, "expired")


# --------------------------------------------------------------------------- #
# The route
# --------------------------------------------------------------------------- #


def _error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=status, headers=headers)


async def _read_capped(request: Request) -> bytes | None:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            return None
    return bytes(body)


def _room(count: int, now: float) -> bool:
    while _posts and now - _posts[0] > 60:
        _posts.popleft()
    while _updates and now - _updates[0] > 3600:
        _updates.popleft()
    if len(_posts) >= POSTS_PER_MINUTE or len(_updates) + count > UPDATES_PER_HOUR:
        return False
    _posts.append(now)
    _updates.extend([now] * count)
    return True


@router.post(PATH)
async def erpnext_alert_updates(request: Request) -> JSONResponse:
    kinds = enabled_kinds()
    if not kinds:
        return _error(503, "not_configured", "ERPNext alert updates are not set up on OpenExecutive.")
    try:
        keys = panel_keys()
    except CallerKeysError:
        logger.error("ERPNEXT_PANEL_PUBLIC_KEYS is malformed; refusing ERPNext alert updates")
        return _error(503, "not_configured", "ERPNext alert updates are not set up on OpenExecutive.")
    if not keys:
        return _error(503, "not_configured", "ERPNext alert updates are not set up on OpenExecutive.")
    body = await _read_capped(request)
    if body is None:
        return _error(413, "too_large", "Too many updates in one request.")
    tokens = request.headers.getlist(ASSERTION_HEADER)
    try:
        if len(tokens) != 1:
            raise PanelRefused("missing" if not tokens else "duplicate_header")
        verify_panel_assertion(
            tokens[0].strip(), keys=keys, body=body, now=int(time.time()), ledger=_ledger, audience=AUDIENCE
        )
    except PanelRefused as refused:
        logger.warning("erpnext alert updates refused reason=%s", refused.reason)
        return _error(401, "unauthorized", "This request was not signed by the ERPNext site.")
    try:
        raw_updates = parse_envelope(json.loads(body))
    except (ValueError, RecursionError) as bad:
        return _error(400, "bad_request", str(bad)[:200])
    if not _room(len(raw_updates), time.monotonic()):
        return _error(
            429, "rate_limited",
            f"At most {POSTS_PER_MINUTE} requests a minute and {UPDATES_PER_HOUR} updates an hour.",
            headers={"Retry-After": "60"},
        )
    from openexecutive.audit import log_event as audit_log

    counts: dict[str, int] = {}
    for raw in raw_updates:
        update = parse_update(raw, kinds)
        if update is None:
            counts["malformed"] = counts.get("malformed", 0) + 1
            continue
        try:
            done = await asyncio.to_thread(apply, update)
        except sqlite3.Error:
            logger.exception("erpnext alert updates: couldn't apply one")
            return _error(503, "store_busy", "Try again shortly.", headers={"Retry-After": "60"})
        tally = f"{update.kind}:{update.state}:{done.outcome}"
        counts[tally] = counts.get(tally, 0) + 1
        if done.outcome == "capped":
            logger.warning("erpnext alert updates: %d closes this hour; closing paused", CLOSES_PER_HOUR)
        try:
            from openexecutive.integrations import erpnext_card_keep_up as cards

            # The cards the closed alerts suggested close with them; a
            # Dunning card for the invoice only gets a flag, checked by its
            # approver's own card list.
            await asyncio.to_thread(cards.close_suggested, done.closed)
            if update.kind == "overdue_receivable" and done.outcome != "stale":
                await asyncio.to_thread(cards.flag_dunning, update.key)
        except Exception:
            logger.exception("erpnext alert updates: keeping the cards up failed")
        for action, ids in (("closed", done.closed), ("noted", done.noted), ("updated", done.updated),
                            ("reopened", done.reopened)):
            for alert_id in ids:
                audit_log(
                    "erpnext_alert_kept_up",
                    f"ERPNext alert {alert_id} {action}: {update.kind} {update.state}",
                    actor="erpnext_alert_updates",
                    details={
                        "alert_id": alert_id, "action": action, "kind": update.kind, "key": update.key,
                        "state": update.state, "reason": update.reason, "on": update.on.isoformat(),
                        "by": f"{update.by_doctype} {update.by_name}".strip(),
                    },
                    private=True,
                )
    audit_log(
        "integration_inbound",
        f"Inbound erpnext alert updates: {len(raw_updates)}",
        actor="erpnext_alert_updates",
        details={"channel": "erpnext", "kind": "erpnext_alert_updates", "counts": counts},
        private=True,
    )
    return JSONResponse({"received": len(raw_updates)})
