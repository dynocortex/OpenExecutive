"""SQLite-backed audit log writer + reader.

Design notes:
- Stores into the same `episodic_memory.db` SQLite file used by alerts/episodic
  memory so there is one place to look. New table only — no schema migrations
  for existing tables.
- `summary` is the searchable, human-readable column (max ~300 chars). It is
  what users grep for in the UI. `details_json` carries opaque structured
  fields (token counts, durations, channel refs) and is not searched.
- Writes swallow exceptions: an audit failure must never break a chat turn or
  a tool call. We log a warning and move on.
- A row can be private to the principal (`private_to_principal`): every row
  a turn about their private mail writes, and a row on their own turn that
  names one of their contacts (`people_tools.audit_row_private_to_principal`,
  decided at write time — the `audit.context` scopes included, for rows
  written before a turn binds its session), plus any row a caller marks
  `private=True`. The read API (`api.routes.audit`) leaves those rows out
  for anyone else.
- A row can also belong to one team member alone (`private_to_person`):
  what their own mailbox touched under Act as me (`audit.rows_for_person`, or
  a turn that read their mail). It is private and, unlike the principal's,
  left out of every read here unless the caller asks for that person's rows
  (``owned_by``) — the principal included. Only the usage totals count it.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DB_PATH = Path(os.environ.get("EPISODIC_DB_PATH") or "./episodic_memory.db")

# Cap summaries so a runaway tool input/output doesn't bloat the index.
_SUMMARY_MAX_LEN = 300

# Cap stored JSON so detail blobs stay reasonable in size.
_DETAILS_MAX_LEN = 4000

# Cap the un-truncated drill-down payload. memory_snapshot can carry whole
# episodic context dumps and knowledge_retrieval can carry many chunk
# previews — without a cap an active user generates GB-scale audit rows.
# 64 KB per row keeps a year of high-volume usage under a couple GB while
# still being large enough to capture realistic per-turn context.
_FULL_MAX_LEN = 64 * 1024

# Recognised event types — kept as a constant for validation and UI filter
# rendering. New types can be added without a migration, but they should be
# listed here so consumers know what to expect.
EVENT_TYPES: tuple[str, ...] = (
    "chat_turn",
    "answer_check",  # a reply's figures held to ERPNext's results that turn (counts only; orchestrator/answer_check.py)
    "answer_check_changes",  # the sentences that check changed, before and after, with each figure and why; private, text kept 30 days
    "erpnext_carried",  # a conversation took in an earlier chat that read ERPNext (a past-chat hit); it then counts as having read it (audit/erpnext_reads.py)
    "specialist_consult",
    "tool_invocation",
    "scheduled_action",
    "alert",
    "integration_inbound",
    "chat_card_sent",  # a card waiting outside any chat was sent to its person's chat app (integrations.channel_cards)
    "auth_login",
    "auth_logout",
    # Instrumentation events — surface what the agent saw on each turn so
    # /audit/session/{id} can render a flow chart with the full context.
    "knowledge_retrieval",  # RAG retrieve() — chunks, scores, source files
    "cache_event",          # per Anthropic-call token usage + cache stats
    "memory_snapshot",      # episodic context + company profile at turn entry
    "committee_review",     # committee-reviewed draft + critiques (pre-existing emit, now declared)
    "peer_memory",          # Honcho per-person memory — prefetch + sync_turn outcomes
    "memory_extraction",    # episodic extractor — proposed / stored / dropped per pass
    "attunement",           # open loops opened / closed / expired, 👍/👎 on replies
    "executive_paused",     # operator paused autonomous work (scheduler/pause.py)
    "executive_resumed",    # operator resumed it; held work released
    "scheduled_action_cancelled",  # a person cancelled a pending action (DELETE /scheduled/{id})
    "workspace_settings_changed",  # solo/team mode, the user's time zone or the principal's role changed (PUT /workspace)
    "decision_class_mode_changed",  # propose ↔ auto_execute for a decision class (PUT /decisions/classes/…)
    # Act as me (delegation/) — every one written private to the principal.
    "delegation_settings_changed",  # a person turned Act as me on or off (PUT /delegation)
    "delegation_gmail_verified",    # a person's own Gmail was checked and found usable when turning it on
    "delegation_voice_changed",     # "How I write" learned, edited, locked, reset or its signature re-read
    "delegation_voice_described",   # a person had their style written from their own words (nothing saved yet)
    "delegation_drafted",           # ghostwrite_email saved a draft in a person's own Gmail
    "delegation_draft_replaced",    # earlier chat drafts deleted: a redraft or the Executive's own send replaced them
    "delegation_inbox_changed",     # a person turned "Draft replies to my inbox" on or off (PUT /delegation/inbox)
    "delegation_inbox_scanned",     # the inbox watcher checked a person's inbox (counts only)
    "delegation_reply_drafted",     # it drafted a reply in their Gmail and left a card for them
    "delegation_reply_dismissed",   # they dismissed a card; details.draft says whether the draft was deleted
    "delegation_reply_closed",      # a card closed because Gmail settled it (sent, deleted, replied, expired)
    "delegation_reply_sent",        # the person tapped Send and their draft went, exactly as it was in Gmail
    "delegation_chat_draft_sent",   # the person tapped Send under a draft chat wrote as them, and it went as written
    "delegation_chat_draft_edited", # the person changed a chat draft on its card, by hand or by asking (no text in the row)
    "delegation_reminder_set",      # remind_me stored a reminder for the person who asked (no text in the row)
    "delegation_reminder_sent",     # a reminder went to the person who set it, as its stored text
    "delegation_mail_watch_set",    # watch_for_email set a watch on the person's own mailbox (no address in the row)
    "delegation_mail_watch_found",  # the awaited email landed and the person was told (sender name + subject only)
    "delegation_mail_watch_expired",  # nothing came before the watch ran out; the person was told
    "delegation_actions_proposed",  # propose_actions left a person a card of actions to approve (kinds only)
    "delegation_actions_approved",  # the person approved an action card; details.outcomes says what each did
    "delegation_actions_dismissed", # the person dismissed an action card
    "delegation_actions_allowed",   # Approve + allow (in training): those actions may happen on their own from now on
    "delegation_actions_handled",   # a card of actions they allowed was carried out on its own (in training)
    "delegation_actions_held",      # a card of allowed actions waited for them after all; details.reason says why
    "party_list_read",  # a person's own list of their ERPNext parties' web domains was read as them (outcome and a count only; people.party_links)
    "party_link_answered",  # a person answered which ERPNext party a web domain is (counts only; people.party_cards)
    "party_links_forgotten",  # a person deleted their own party links (people.party_links)
    "delegation_training_changed",  # a person put Act as me settings in or out of training (PUT /delegation/training)
    "delegation_disclosure_changed",  # a person changed the AI line on replies sent as them (PUT /delegation/disclosure)
    "delegation_calendar_changed",  # a person turned Read my calendar on or off (PUT /delegation/calendar, or off with Act as me)
    "delegation_invite_carded",     # an invite from someone they know became a card to accept or decline (delegation.invites)
    "delegation_invite_answered",   # the person tapped Accept or Decline; it answered in their own calendar
    "delegation_invite_handled",    # Handle it for me accepted an invite on its own (no clash, a sender they know)
    "delegation_invite_dismissed",  # the person dismissed an invite card (nothing answered)
    "fact_retired",                 # the principal (or the teammate who recorded it) retired a standing fact from the Pulse page (memory/facts.py)
    "fact_reviewed",                # the principal approved or declined a teammate's proposed standing fact
    "fact_approval_changed",        # the principal turned "needs my approval" on or off for a teammate's standing facts
    "fact_confirmation",            # an emailed standing-fact change held, confirmed, cancelled or refused (integrations/fact_confirmation.py)
    # People (people/store.py) — private to the principal.
    "person_suspended",  # someone was taken out of every access decision, reversibly (details.by: principal | directory)
    "person_data_erasure_started",  # an operator began that erasure (details: request_ref and the planned counts)
    "person_data_erased",  # an operator erased a former teammate's chats and notes on the client's request (people.erasure; details: request_ref and counts, never content)
    "person_restored",   # a suspended person was brought back with everything they had
    "delegation_credential_deleted",  # archiving someone deleted their Act as me credential file(s) (details.files)
    "cards_passed_to_principal",  # archiving someone passed the cards only they could decide to the principal, to read and dismiss (people/leaver_cards.py)
    "workflows_passed_to_principal",  # archiving someone moved their saved workflows to the principal, ones with tool steps switched off (workflows/leaver.py)
    "demo_person_archived",  # the demo admin console archived a demo person (integrations/erpnext_demo_people.py)
    "demo_person_archive_refused",  # it asked to archive someone it may not, or a non-principal signed it
    "demo_admin_refused",  # a demo admin console list request signed for someone other than the principal
    "principal_set",     # `openexecutive principal` named the principal (people/principal.py)
    # The directory sync (integrations/directory_sync.py) — private, never the token.
    "directory_sync",              # a run that changed something or stopped: counts, and why it stopped
    "directory_person_created",    # a team Person made for a new member of the group
    "directory_person_updated",    # a managed Person's name or email followed the directory (field names only)
    "directory_person_linked",     # an existing Person linked to their directory identity (details.relinked: re-pointed)
    "directory_person_unlinked",   # the directory no longer manages a Person (openexecutive directory-unlink)
    "directory_person_suspended",  # a managed Person no longer an active member: suspended, web sessions ended
    "directory_person_restored",   # back in the group: restored with everything they had
    "content_flagged",  # the content check flagged something a chat turn read (orchestrator/outside_content.py), with which item it was
    "grounding",  # unattended prose held back / refused / rewritten for naming people or figures not in its inputs
    "cost_cap_reached",  # a model call a cost cap refused (audit.cost_caps): scope, key (a People id, outside bucket, job or turn id; never a name), figures; the principal's alone
    # ERPNext drafts (integrations/erpnext_drafts.py) — written private to the card's person.
    "erpnext_draft_proposed",   # propose_erpnext_draft left a card; details name the DocType and card, never its fields
    "erpnext_draft_created",    # the person approved a card and ERPNext made the unsubmitted draft (details.name)
    "erpnext_draft_failed",     # an approved card's draft wasn't made; the card waits again, retried with the same key
    "erpnext_draft_dismissed",  # the person dismissed a draft card
    "erpnext_oversight_exported",  # the principal exported the drafts' oversight record (range, format, count); private
    # ERPNext A2A (integrations/erpnext_a2a.py) — private to the principal.
    "erpnext_a2a_exchange",  # a supplier's agent was answered: supplier, key id, tools called, lengths only
    "erpnext_a2a_refused",   # a request was refused: unknown key, bad signature, replay, rate limit (details.reason)
    # Watch jobs (watch/) — private to the principal.
    "watch_proposal",        # a watch job's proposal left in ERPNext (its name and seal), "unknown" when unanswered, "not_recorded" when its answer couldn't be right
    "watch_run",             # a job's daily run: status, a reason code and counts only, never ERPNext's figures
    "watch_job_configured",  # the principal turned a job on or off or changed it: before/after, setting keys, who
    "watch_job_run_notice",  # a change notice from ERPNext woke a job, or why not: the job and a code only
    # Promises from customers and suppliers (integrations/erpnext_promises.py) — private to
    # their owner; never a party's name, a quote or an amount.
    "promise_proposed",   # a card to record a promise was left: its id, maker, DocType and source
    "promise_recorded",   # a person recorded a promise: its id, maker, DocType and source
    "promise_refused",    # a record attempt was refused: its reason code only
    "promise_checked",    # a check read its document: the state and a reason code
    "promise_closed",     # it closed: state, reason, day and the type of the document that moved it
    "promise_reopened",   # its payment or receipt was canceled, or its owner reopened it
    "promise_forgotten",  # its owner forgot their promises: counts
    # Home's Meetings to prepare (briefing/meeting_brief.py) — private to the person.
    "meeting_brief_offered",  # once a day per person: how many meetings it listed, a count alone
    # A meeting's brief (briefing/meeting_press.py) — private to the person;
    # it also marks the brief's conversation as having read ERPNext, and is
    # deleted again when the brief doesn't land.
    "meeting_brief_prepared",  # a press made a brief: the tool and the party type only; never a name or the meeting
    # How long a conversation's words are kept (audit/text_retention.py) — private to the principal.
    "audit_text_cleared",  # conversation text was cleared from every row but those audit/kept_text.py lists: why, a count and the cutoff; never text
)


@dataclass(slots=True)
class AuditEvent:
    """One row in the audit_log table."""

    id: int
    ts: str
    event_type: str
    session_id: str | None
    turn_id: str | None
    actor: str | None
    summary: str
    details: dict[str, Any] = field(default_factory=dict)
    # Un-truncated drill-down payload. Only populated by `get(id)`; list/query
    # paths leave this as None so the scan view stays small over the wire.
    full: dict[str, Any] | None = None
    # Department slug owning this event. Added by the Departments feature
    # (Phase 1) so per-department check-ins can filter audit history.
    department: str | None = None
    # Readable by the principal alone (see the module docstring).
    private: bool = False
    # The team member this row belongs to alone, or None.
    private_to_person: int | None = None


def _checkpoint(conn: sqlite3.Connection) -> bool:
    """``wal_checkpoint(TRUNCATE)`` on ``conn``; whether it completed. A reader
    holding the log returns busy instead of raising: then the main file keeps
    the old pages until a later checkpoint, so it is logged and retried."""
    row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    busy = bool(row and row[0])
    if busy:
        logger.warning("audit.checkpoint_busy: a reader held the log; the next daily pass retries it")
    return not busy


@contextmanager
def _get_conn(db_path: Path) -> Generator[sqlite3.Connection, None, None]:
    # 5s busy_timeout + WAL so concurrent writers (FastAPI worker, scheduler
    # task, email poller task, Slack/Telegram webhook threads) don't hit
    # "database is locked". Audit writes swallow exceptions, so silent loss
    # under contention would be undetectable.
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _truncate(s: str, limit: int) -> str:
    if len(s) <= limit:
        return s
    return s[: limit - 1] + "…"


def _escape_like(s: str) -> str:
    """Escape LIKE metacharacters so user input can't match wildcards."""
    return s.replace("\\", r"\\").replace("%", r"\%").replace("_", r"\_")


def _row_to_event(row: sqlite3.Row) -> AuditEvent:
    raw_details = row["details_json"] or "{}"
    try:
        details = json.loads(raw_details)
        if not isinstance(details, dict):
            details = {"value": details}
    except (ValueError, TypeError):
        details = {"raw": raw_details}
    # `department` is an additive column on older DBs. Index access raises
    # IndexError if it was never SELECTed; use a guard so old call sites
    # (the LIST query, which still SELECTs explicit columns) keep working.
    try:
        department: str | None = row["department"]
    except (IndexError, KeyError):
        department = None
    try:
        private = bool(row["private_to_principal"])
    except (IndexError, KeyError):
        private = False
    try:
        owner = row["private_to_person"]
    except (IndexError, KeyError):
        owner = None
    return AuditEvent(
        id=int(row["id"]),
        ts=str(row["ts"]),
        event_type=str(row["event_type"]),
        session_id=row["session_id"],
        turn_id=row["turn_id"],
        actor=row["actor"],
        summary=str(row["summary"]),
        details=details,
        department=department,
        private=private or owner is not None,
        private_to_person=int(owner) if owner is not None else None,
    )


def _owner_clause(
    owned_by: int | None, params: list[Any], only_owned: bool = False, all_owners: bool = False
) -> str:
    """Leave out every team member's own rows but ``owned_by``'s — and, when
    ``only_owned``, every row that is not theirs. ``all_owners`` keeps every
    member's rows (the read API shows the principal their actions, redacted)."""
    if all_owners:
        return "1"
    if only_owned:
        if owned_by is None:
            return "0"
        params.append(int(owned_by))
        return "private_to_person = ?"
    if owned_by is None:
        return "private_to_person IS NULL"
    params.append(int(owned_by))
    return "(private_to_person IS NULL OR private_to_person = ?)"


def _mailbox_scope() -> bool:
    """Whether rows written now are someone's own mailbox work (a scope
    ``rows_for_person`` opened, or a turn that read their mail). Fails
    closed: a check that cannot run answers yes."""
    try:
        from openexecutive.audit.context import rows_owner
        from openexecutive.delegation.settings import turn_touched_delegate_mail

        return rows_owner() is not None or turn_touched_delegate_mail()
    except Exception:
        logger.warning("audit.mailbox_scope_check_failed — treated as mailbox work", exc_info=True)
        return True


def _row_owner(private_to_person: int | None) -> int | None:
    """The team member a row written now belongs to alone — see
    ``people_tools.audit_row_owner``. Fails closed: a check that cannot run
    keeps an owner it was given or found rather than show the row to the
    principal."""
    try:
        from openexecutive.orchestrator.people_tools import audit_row_owner

        return audit_row_owner(private_to_person)
    except Exception:
        logger.warning("audit.owner_check_failed — row kept to its owner", exc_info=True)
        if private_to_person is not None:
            return private_to_person
        from openexecutive.audit.context import rows_owner

        return rows_owner()


def _private_to_principal(
    summary: str, details: dict[str, Any] | None, full: dict[str, Any] | None
) -> bool:
    """Whether the row being written is the principal's alone — see
    ``people_tools.audit_row_private_to_principal``. Fails closed: a check
    that cannot run keeps the row to the principal rather than show it to
    everyone."""
    try:
        from openexecutive.orchestrator.people_tools import audit_row_private_to_principal

        return audit_row_private_to_principal(summary, details, full)
    except Exception:
        logger.warning("audit.private_check_failed — row kept to the principal", exc_info=True)
        return True


# Token + cost fields summed by usage_summary(). Tokens are integer counts;
# cost is fractional USD. Kept together so totals/by_day/by_model stay aligned.
_USAGE_INT_FIELDS: tuple[str, ...] = (
    "calls",
    "input_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "output_tokens",
    "web_search_requests",
)


# The audit rows of one run_script each: chat's ``kind: script`` row and a
# workflow step's ``tool: run_script`` row.
_SCRIPT_ROWS = (
    "((event_type = 'tool_invocation' AND json_extract(details_json,'$.kind') = 'script')"
    " OR (event_type = 'workflow_tool_call' AND json_extract(details_json,'$.tool') = 'run_script'))"
)


def _zero_scripts() -> dict[str, int]:
    return {"scripts": 0, "ok": 0, "calls": 0, "turns_avoided": 0, "duration_ms": 0, "in_workflows": 0}


_PYTHON_JOB_FIELDS = (
    "jobs", "ok", "saved_runs", "attachments", "duration_ms", "cpu_ms", "peak_mb_max",
    "bytes_in", "bytes_out", "turns", "input_tokens", "output_tokens",
    "cache_read_input_tokens",
)


def _zero_python_jobs() -> dict[str, float | int]:
    return {**{k: 0 for k in _PYTHON_JOB_FIELDS}, "cost_usd": 0.0}


# The ERPNext work `erpnext_usage()` counts, in the order a turn is claimed:
# a turn that left a draft card is a draft, a turn of ERPNext's panel
# (session `erpnext:<person>:<conversation>`) a panel question, any other
# turn that called `erpnext__party_activity` a customer's or supplier's story
# (orchestrator.party_story), any other turn that called an `erpnext__*`
# tool a question. The morning brief and
# the triage of ERPNext's alerts run unattended, each under a turn id of its
# own (`brief-…`, `erpnext-alert:…`). A meeting's brief is a person's own
# press (`meeting-brief:…`, its `meeting_brief_prepared` row), counted even
# when it made no model call.
ERPNEXT_USAGE_KINDS: tuple[str, ...] = (
    "watch_run_woken", "draft", "panel_question", "party_story", "question", "morning_brief", "alert_triage",
    "meeting_brief",
)

# `{scope}` is the window and, for a caller who may not read rows private to
# the principal, that filter too: a private row (an `erpnext_draft_proposed`
# row always is) must not say what a turn was.
_ERPNEXT_TURNS = """
    SELECT turn_id, 0 AS rank FROM audit_log
     WHERE event_type = 'watch_run' AND turn_id LIKE 'watch:%:notice@%' {scope}
    UNION ALL
    SELECT turn_id, 1 FROM audit_log
     WHERE event_type = 'erpnext_draft_proposed' AND turn_id IS NOT NULL {scope}
    UNION ALL
    SELECT turn_id, 2 FROM audit_log
     WHERE event_type = 'cache_event' AND session_id LIKE 'erpnext:%' AND turn_id IS NOT NULL {scope}
    UNION ALL
    SELECT turn_id, 3 FROM audit_log
     WHERE event_type = 'tool_invocation' AND turn_id IS NOT NULL
       AND json_extract(details_json,'$.kind') = 'mcp'
       AND json_extract(details_json,'$.tool') = 'erpnext__party_activity' {scope}
    UNION ALL
    SELECT turn_id, 4 FROM audit_log
     WHERE event_type = 'tool_invocation' AND turn_id IS NOT NULL
       AND json_extract(details_json,'$.kind') = 'mcp'
       AND json_extract(details_json,'$.tool') LIKE 'erpnext\\_\\_%' ESCAPE '\\' {scope}
    UNION ALL
    SELECT turn_id, 5 FROM audit_log
     WHERE event_type = 'cache_event' AND turn_id LIKE 'brief-%' {scope}
    UNION ALL
    SELECT turn_id, 6 FROM audit_log
     WHERE event_type = 'cache_event' AND turn_id LIKE 'erpnext-alert:%' {scope}
    UNION ALL
    SELECT turn_id, 7 FROM audit_log
     WHERE event_type = 'meeting_brief_prepared' AND turn_id LIKE 'meeting-brief:%' {scope}
"""
# A watch job's run that a change notice woke (watch.runner.start_on_notice):
# counted apart from scheduled runs, each run once, its model calls or none.
_WOKEN = ERPNEXT_USAGE_KINDS.index("watch_run_woken")
# Likewise each brief a person prepared (briefing.meeting_press).
_BRIEF = ERPNEXT_USAGE_KINDS.index("meeting_brief")
# How many times _ERPNEXT_TURNS repeats its window's parameters.
_ERPNEXT_TURN_PARTS = len(ERPNEXT_USAGE_KINDS)

_TOKEN_FIELDS = (
    "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens",
)


def _nearest_rank(values: list[float], share: float) -> float:
    """The nearest-rank percentile of ``values`` (non-empty, sorted)."""
    index = max(int(-(-share * len(values) // 1)) - 1, 0)
    return values[min(index, len(values) - 1)]


def _row_cost(details: dict[str, Any], table: Any) -> tuple[float | None, bool]:
    """A ``cache_event`` row's cost and whether it was estimated on read: a
    row written before rows recorded their cost is priced from its tokens
    now, at today's table."""
    cost = details.get("cost_usd")
    if cost is not None:
        try:
            value = float(cost)
        except (TypeError, ValueError, OverflowError):
            return None, False
        # "nan" or "inf" would turn the kind's every figure into NaN.
        return (value, False) if math.isfinite(value) else (None, False)
    if details.get("cost_source"):
        return None, False  # recorded as unpriced
    from openexecutive.audit.pricing import cost_from_tokens

    estimate = cost_from_tokens(str(details.get("model") or ""), details, table=table)
    return estimate, estimate is not None


def _kind_summary(kind: str, turns: list[dict[str, Any]]) -> dict[str, Any]:
    totals: dict[str, Any] = {
        "kind": kind, "count": len(turns), "calls": 0,
        **dict.fromkeys(_TOKEN_FIELDS, 0), "web_search_requests": 0,
        "cost_usd": 0.0, "estimated_calls": 0, "unpriced_calls": 0,
    }
    for turn in turns:
        for key in ("calls", *_TOKEN_FIELDS, "web_search_requests",
                    "estimated_calls", "unpriced_calls"):
            totals[key] += turn[key]
        totals["cost_usd"] += turn["cost_usd"]
    totals["cost_usd"] = round(totals["cost_usd"], 6)
    tokens = sorted(float(t["tokens"]) for t in turns)
    costs = sorted(float(t["cost_usd"]) for t in turns)
    totals["tokens"] = {
        "median": _nearest_rank(tokens, 0.5) if tokens else 0,
        "p90": _nearest_rank(tokens, 0.9) if tokens else 0,
    }
    totals["cost_per"] = {
        "median": round(_nearest_rank(costs, 0.5), 6) if costs else 0.0,
        "p90": round(_nearest_rank(costs, 0.9), 6) if costs else 0.0,
    }
    return totals


def _zero_usage() -> dict[str, float | int]:
    return {**{k: 0 for k in _USAGE_INT_FIELDS}, "cost_usd": 0.0}


def _row_to_usage(row: sqlite3.Row) -> dict[str, float | int]:
    # On an empty match the totals query still returns one row (COUNT(*)=0) but
    # every SUM(...) column is SQL NULL — the `or 0` / `or 0.0` coalescing is
    # what zeroes those out, so this stays correct with no caller-side None.
    out: dict[str, float | int] = {k: int(row[k] or 0) for k in _USAGE_INT_FIELDS}
    out["cost_usd"] = float(row["cost_usd"] or 0.0)
    return out


# SUM expression shared by every usage_summary() query. Token fields cast to
# INTEGER and cost to REAL; COALESCE(..., 0) tolerates NULL/garbled JSON the
# same way _compute_cost_summary's _as_int does in the per-session path.
_USAGE_SUM_COLS = """
    COUNT(*) AS calls,
    SUM(COALESCE(CAST(json_extract(details_json,'$.input_tokens') AS INTEGER),0)) AS input_tokens,
    SUM(COALESCE(CAST(json_extract(details_json,'$.cache_read_input_tokens') AS INTEGER),0)) AS cache_read_input_tokens,
    SUM(COALESCE(CAST(json_extract(details_json,'$.cache_creation_input_tokens') AS INTEGER),0)) AS cache_creation_input_tokens,
    SUM(COALESCE(CAST(json_extract(details_json,'$.output_tokens') AS INTEGER),0)) AS output_tokens,
    SUM(COALESCE(CAST(json_extract(details_json,'$.web_search_requests') AS INTEGER),0)) AS web_search_requests,
    SUM(COALESCE(CAST(json_extract(details_json,'$.cost_usd') AS REAL),0)) AS cost_usd
"""


# The only rows ``AuditLogger.withdraw`` may remove: a meeting brief's row,
# written before the brief lands and withdrawn when it doesn't.
WITHDRAWABLE = frozenset({"meeting_brief_prepared"})

# A conversation's words, and everyone's, are cleared from every row but those
# of ``audit.kept_text.KEPT_EVENT_TYPES``: after the set period, when a
# conversation is deleted and when a person is removed
# (audit/text_retention.py).

# The cleared rows whose ``details.person_id`` (a Google Chat message's is
# ``sender_person_id``) says whose words they hold, or who tapped the card:
# cleared with that person, though no conversation of theirs is named. Never
# a turn's rows, where it can be someone the conversation was about.
PERSON_TEXT_EVENT_TYPES: tuple[str, ...] = (
    "attunement", "chat_review", "delegation_inbox_mail", "human_resolution", "integration_inbound",
    "peer_memory",
)

# What a cleared row keeps of its details: numbers, flags and these few
# labels, each only when it reads as a name (a tool, a model, a specialist),
# never free text.
_KEPT_LABELS = frozenset({
    "tool", "kind", "via", "direction", "model", "refused", "held", "specialist", "department",
})
# The codes the other cleared rows keep too: where a message came from and what
# became of it, which step of what, how a check or a pass ended.
_KEPT_CODES = _KEPT_LABELS | {
    "channel", "source_channel", "provider", "outcome", "choice", "relation", "op", "phase", "new_status",
    "metric", "mode", "surface", "source", "collection", "skipped", "failure", "feedback", "run_id",
    "workflow", "step_id",
}
# A pass's own reason code ("done", "expired"); anywhere else a reason can be
# someone's one typed word.
_REASON_IS_A_CODE = frozenset({"attunement", "chat_review"})
# Numbers that say who or where outside this system (a Telegram chat is a
# person): never kept.
_OUTSIDE_IDS = frozenset({"chat_id", "user_id", "channel_id", "message_id", "thread_id"})
_LABEL_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,80}$")
_CHAT_LEADS = ("User (added while working)", "User", "Executive")
_TURN_EVENT_TYPES = ("chat_turn", "tool_invocation", "specialist_consult")
_CONSULTED_RE = re.compile(r"^Consulted [A-Za-z0-9_\-]{1,60}")


def cleared_summary(event_type: str, summary: str, details: dict[str, Any], why: str) -> str:
    """``summary`` with its words gone: only what says what kind of row it was
    (who spoke, the tool's name, which specialist), then ``why``. The tool's
    name stays first, so a search for it ("mcp:erpnext__") still finds it."""
    label = ""
    if event_type == "chat_turn":
        label = next((lead for lead in _CHAT_LEADS if summary.startswith(f"{lead}:")), "")
        if not label and summary.startswith("Stopped by user"):
            label = "Stopped by user"
        label = label or "Turn"
    elif event_type == "specialist_consult":
        match = _CONSULTED_RE.match(summary)
        label = match.group(0) if match else "Specialist consulted"
    elif event_type == "integration_inbound":
        # The channel and nothing else. Never "Inbound …": the brief reads
        # that as a message it can quote (briefing.live_signals).
        channel = details.get("channel")
        label = "Card answered" if details.get("choice") else "Message received"
        if isinstance(channel, str) and _LABEL_RE.match(channel):
            label = f"{label} ({channel})"
    elif event_type != "tool_invocation":
        label = event_type.replace("_", " ").capitalize()
    else:
        first = summary.split(None, 1)[0].rstrip(":") if summary.strip() else ""
        tool = details.get("tool")
        if _LABEL_RE.match(first):
            label = first
        elif isinstance(tool, str) and _LABEL_RE.match(tool):
            label = tool
        else:
            label = "Tool call"
    return f"{label} (text cleared{why})"


def cleared_details(event_type: str, details: dict[str, Any], reason: str) -> dict[str, Any]:
    """``details`` with every piece of text gone: numbers and flags stay,
    except an id outside this system, and the few labels and codes above when
    they read as a name."""
    labels: frozenset[str] = _KEPT_LABELS if event_type in _TURN_EVENT_TYPES else _KEPT_CODES
    if event_type in _REASON_IS_A_CODE:
        labels = labels | {"reason"}
    kept: dict[str, Any] = {}
    for key, value in details.items():
        if key in _OUTSIDE_IDS:
            continue
        if (
            value is None or isinstance(value, bool | int | float)
            or (isinstance(value, str) and key in labels and _LABEL_RE.match(value))
        ):
            kept[key] = value
    kept["text_cleared"] = reason
    return kept


def person_text_where(people: str) -> str:
    """The rows a person's own words are in, for ``redact_text_rows``: those
    private to them and those naming them as whose words they are. ``people``
    is SQL for the ids (a ``?`` or a select), used three times."""
    kinds = ",".join(f"'{t}'" for t in PERSON_TEXT_EVENT_TYPES)
    return (
        f"private_to_person IN ({people}) OR (event_type IN ({kinds}) AND "
        f"(CASE WHEN json_valid(details_json) THEN json_extract(details_json, '$.person_id') END IN ({people})"
        f" OR CASE WHEN json_valid(details_json) THEN json_extract(details_json, '$.sender_person_id') END"
        f" IN ({people})))"
    )


def redact_text_rows(conn: sqlite3.Connection, where: str, params: tuple[Any, ...], *, why: str, reason: str) -> int:
    """Clear the words of the rows ``where`` picks, on ``conn``, but those of
    ``kept_text.KEPT_EVENT_TYPES``: ``full_json`` emptied, ``summary`` cut to what kind of row it
    was (``cleared_summary``) and ``details`` to numbers, flags and names
    (``cleared_details``). The row, its time, session, turn, actor
    (``replace_addresses`` sees to an address there) and privacy stay. A row already cleared is left as it is. Returns how many
    changed; the caller commits. Raises on a database error."""
    from openexecutive.audit.kept_text import KEPT_EVENT_TYPES

    marks = ",".join("?" for _ in KEPT_EVENT_TYPES)
    rows = conn.execute(
        "SELECT id, event_type, summary, details_json FROM audit_log"
        f" WHERE event_type NOT IN ({marks}) AND ({where})"
        " AND (details_json IS NULL OR NOT json_valid(details_json)"
        "      OR json_extract(details_json, '$.text_cleared') IS NULL)",
        (*KEPT_EVENT_TYPES, *params),
    ).fetchall()
    return _clear_rows(conn, rows, why=why, reason=reason)


def redact_decision_rows(conn: sqlite3.Connection, before: str, *, why: str, reason: str) -> int:
    """Clear the words of the decision records (``kept_text.DECISION_RECORDS``)
    written before ``before`` (the log's own time format), as
    ``redact_text_rows`` clears the others: from
    ``audit.decision_retention`` alone. ``CODES_ONLY`` rows, sealed drafts
    among them, are never touched. Returns how many changed; the caller
    commits. Raises on a database error."""
    from openexecutive.audit.kept_text import DECISION_RECORDS

    marks = ",".join("?" for _ in DECISION_RECORDS)
    rows = conn.execute(
        "SELECT id, event_type, summary, details_json FROM audit_log"
        f" WHERE event_type IN ({marks}) AND ts < ?"
        " AND (details_json IS NULL OR NOT json_valid(details_json)"
        "      OR json_extract(details_json, '$.text_cleared') IS NULL)",
        (*DECISION_RECORDS, before),
    ).fetchall()
    return _clear_rows(conn, rows, why=why, reason=reason)


def _clear_rows(conn: sqlite3.Connection, rows: list[Any], *, why: str, reason: str) -> int:
    for row in rows:
        try:
            parsed = json.loads(row[3]) if row[3] else {}
        except (ValueError, TypeError):
            parsed = {}
        details = parsed if isinstance(parsed, dict) else {}
        conn.execute(
            "UPDATE audit_log SET full_json = NULL, summary = ?, details_json = ? WHERE id = ?",
            (
                cleared_summary(row[1], str(row[2] or ""), details, why),
                json.dumps(cleared_details(row[1], details, reason), default=str),
                row[0],
            ),
        )
    return len(rows)


# Who signed in is said by address, in the summary as well as the actor.
SIGN_IN_EVENT_TYPES = ("auth_login", "auth_logout")
_ADDRESS_RE = re.compile(r"[^\s()<>,;]+@[^\s()<>,;]+")


def _address_holders(conn: sqlite3.Connection) -> dict[str, list[int]]:
    """Every address on the People list, aliases and archived people's too,
    with the ids of everyone who has it. Empty on a file without people."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    held: dict[str, set[int]] = {}
    for table, query in (
        ("people", "SELECT id, email FROM people WHERE email IS NOT NULL"),
        ("person_emails", "SELECT person_id, email FROM person_emails"),
    ):
        if table in tables:
            for person_id, email in conn.execute(query):
                held.setdefault(str(email).strip().lower(), set()).add(int(person_id))
    return {address: sorted(ids) for address, ids in held.items()}


def replace_addresses(conn: sqlite3.Connection, older_than: str) -> int:
    """On every row written before ``older_than``, whatever its type, the
    address in ``actor`` (and in a sign-in row's ``summary``) replaced by whose
    it is: ``person:<id>``, every id when several people have had it (never a
    guess between them), ``unknown`` when nobody on the People list has. The
    rest of the row stays. Only the period does this, never a delete or an
    archive: a new sign-in row's address helps look into an attack. Returns
    how many changed; the caller commits. Raises on a database error."""
    marks = ",".join("?" for _ in SIGN_IN_EVENT_TYPES)
    rows = conn.execute(
        "SELECT id, event_type, actor, summary FROM audit_log WHERE ts < ?"
        f" AND (actor LIKE '%@%' OR (event_type IN ({marks}) AND summary LIKE '%@%'))",
        (older_than, *SIGN_IN_EVENT_TYPES),
    ).fetchall()
    if not rows:
        return 0
    held = _address_holders(conn)

    def who(address: str) -> str:
        ids = held.get(address.strip().lower(), [])
        return ", ".join(f"person:{i}" for i in ids) or "unknown"

    for row_id, event_type, actor, summary in rows:
        actor, summary = actor or "", summary or ""
        if event_type in SIGN_IN_EVENT_TYPES:
            if "@" in actor:
                summary = summary.replace(actor, who(actor))
            summary = _ADDRESS_RE.sub(lambda m: who(m.group(0)), summary)
            if "@" in summary:
                summary = event_type.replace("_", " ").capitalize()
        conn.execute(
            "UPDATE audit_log SET actor = ?, summary = ? WHERE id = ?",
            ((who(actor) if "@" in actor else actor) or None, summary, row_id),
        )
    return len(rows)


class AuditLogger:
    """Synchronous SQLite writer/reader for audit events.

    Safe to call from async code: SQLite writes here are sub-millisecond and
    don't justify the complexity of a thread/queue. If a write fails, we log
    and return — auditing never blocks or breaks the caller.
    """

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self._db_path = db_path
        self.initialize_db()

    def initialize_db(self) -> None:
        with _get_conn(self._db_path) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    session_id TEXT,
                    turn_id TEXT,
                    actor TEXT,
                    summary TEXT NOT NULL,
                    details_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts DESC);
                CREATE INDEX IF NOT EXISTS idx_audit_session ON audit_log(session_id);
                CREATE INDEX IF NOT EXISTS idx_audit_type ON audit_log(event_type);
            """)
            # Additive migrations. PRAGMA-guarded so a second boot is a no-op
            # (no migration tooling in this repo). Concurrent workers can race
            # the ALTER; SQLite raises OperationalError("duplicate column name")
            # on the loser — treat as success.
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(audit_log)")}
            for column, ddl in (
                ("full_json", "ALTER TABLE audit_log ADD COLUMN full_json TEXT"),
                # Department tag — added by the Departments feature (Phase 1).
                ("department", "ALTER TABLE audit_log ADD COLUMN department TEXT"),
                # 1 = readable by the principal alone (see the module docstring).
                (
                    "private_to_principal",
                    "ALTER TABLE audit_log ADD COLUMN private_to_principal "
                    "INTEGER NOT NULL DEFAULT 0",
                ),
                # The team member the row belongs to alone (see the module
                # docstring); NULL for every other row.
                (
                    "private_to_person",
                    "ALTER TABLE audit_log ADD COLUMN private_to_person INTEGER",
                ),
            ):
                if column in cols:
                    continue
                try:
                    conn.execute(ddl)
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise

    def log(
        self,
        event_type: str,
        summary: str,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
        actor: str | None = None,
        details: dict[str, Any] | None = None,
        full: dict[str, Any] | None = None,
        department: str | None = None,
        private: bool = False,
        private_to_person: int | None = None,
        principal_only: bool = False,
        principal_only_always: bool = False,
    ) -> int | None:
        """Insert one audit row. Returns row id, or None on failure.

        `full` is an un-truncated drill-down payload (entire user messages,
        full tool inputs/results, full specialist queries). It is never
        returned by the list/query path — only by `get(id)`.

        `department` tags the row with the owning department slug so
        per-department check-ins can filter audit history by `department=`.

        `private=True` marks the row the principal's alone. Without it the
        row is still private when the turn writing it is (see
        `_private_to_principal`) — a caller can add privacy, never remove it.

        `private_to_person` names the team member the row belongs to alone;
        without it the row is still theirs when it is written for their own
        mailbox (see `_row_owner`). It is ignored for the principal, whose
        private rows stay as above.
        """
        try:
            # A turn another AI app asked to act (``audit.context.via_app``):
            # every row says which app asked.
            from openexecutive.audit.context import rows_via

            via = rows_via()
            if via and not (details and "via" in details):
                details = {**(details or {}), "via": via}
            # ``principal_only``: the principal's alone, whoever's turn wrote
            # it, never a team member's own row (the answer check's record of
            # what it changed).
            # Never over someone's own mailbox work, which is theirs alone,
            # the principal included: the usual rule then (fails closed).
            # ``principal_only_always``: a row that carries no one's mail, only
            # ids and codes about colleagues (whom a draft's routing asked,
            # ERPNext's verdict on each): the principal's alone in any scope,
            # never the asker's, and without the mailbox check at all.
            if principal_only_always:
                principal_only = True
            elif principal_only and _mailbox_scope():
                principal_only = False
            owner = None if principal_only else _row_owner(private_to_person)
            is_private = principal_only or (
                bool(private) or owner is not None or _private_to_principal(summary, details, full)
            )
            safe_summary = _truncate(str(summary), _SUMMARY_MAX_LEN)
            details_json: str | None = None
            if details:
                try:
                    details_json = json.dumps(details, default=str)
                except (TypeError, ValueError):
                    details_json = json.dumps({"repr": repr(details)})
                if len(details_json) > _DETAILS_MAX_LEN:
                    details_json = json.dumps({
                        "truncated": True,
                        "preview": _truncate(details_json, _DETAILS_MAX_LEN),
                    })
            full_json: str | None = None
            if full:
                try:
                    full_json = json.dumps(full, default=str)
                except Exception:
                    # `full` is opaque structured data from tool results /
                    # MCP responses — it can be cyclic, contain objects whose
                    # repr() itself raises, or trigger RecursionError. None
                    # of those should ever break the calling chat turn.
                    try:
                        full_json = json.dumps({"repr": repr(full)})
                    except Exception:
                        full_json = json.dumps({"unserializable": True})
                if full_json is not None and len(full_json) > _FULL_MAX_LEN:
                    # Preserve a usable head + flag truncation so the UI can
                    # render the drawer without choking on a multi-MB blob.
                    full_json = json.dumps({
                        "truncated": True,
                        "original_size": len(full_json),
                        "preview": full_json[: _FULL_MAX_LEN - 200],
                    })
            ts_value = _now()
            with _get_conn(self._db_path) as conn:
                cur = conn.execute(
                    """
                    INSERT INTO audit_log
                        (ts, event_type, session_id, turn_id, actor, summary, details_json,
                         full_json, department, private_to_principal, private_to_person)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ts_value,
                        event_type,
                        session_id,
                        turn_id,
                        actor,
                        safe_summary,
                        details_json,
                        full_json,
                        department,
                        1 if is_private else 0,
                        owner,
                    ),
                )
                row_id = int(cur.lastrowid or 0)
            return row_id
        except Exception:
            logger.warning("audit.log_failed event_type=%s", event_type, exc_info=True)
            return None

    def withdraw(self, event_id: int, event_type: str) -> bool:
        """Delete the row ``event_id`` if it is of ``event_type``: a row its
        writer put down first, as a mark, for work that then didn't land
        (``briefing.meeting_press``). Only the types in ``WITHDRAWABLE`` can
        go; any other is refused, so no other row is ever removed this way.
        Whether a row went; never raises."""
        if event_type not in WITHDRAWABLE:
            logger.warning("audit.withdraw_refused event_type=%s", event_type)
            return False
        try:
            with _get_conn(self._db_path) as conn:
                cur = conn.execute(
                    "DELETE FROM audit_log WHERE id = ? AND event_type = ?", (event_id, event_type),
                )
                return bool(cur.rowcount)
        except Exception:
            logger.warning("audit.withdraw_failed event_type=%s", event_type, exc_info=True)
            return False

    def drop_full(self, event_type: str, older_than: datetime) -> int:
        """Clear the ``full`` payload of ``event_type`` rows written before
        ``older_than``: the row and its counts stay, its text goes (a row
        whose text is kept for a limited time). Returns how many changed;
        never raises."""
        try:
            with _get_conn(self._db_path) as conn:
                cur = conn.execute(
                    "UPDATE audit_log SET full_json = NULL"
                    " WHERE event_type = ? AND ts < ? AND full_json IS NOT NULL",
                    (event_type, older_than.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
                )
                return int(cur.rowcount or 0)
        except Exception:
            logger.warning("audit.drop_full_failed event_type=%s", event_type, exc_info=True)
            return 0

    def redact_text(self, older_than: datetime, *, days: int) -> int:
        """Clear the words of every row that carries people's words written
        before ``older_than`` (``redact_text_rows``): the period, from the
        daily hook in ``audit.text_retention`` alone. Returns how many
        changed; raises on a database error."""
        cutoff = older_than.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        return self._redact("ts < ?", (cutoff,), why=f" after {days} days", reason="period")

    def replace_old_addresses(self, older_than: datetime) -> int:
        """Put a person's number for the address on every row written before
        ``older_than`` (``replace_addresses``): from the daily hook in
        ``audit.text_retention`` alone. Returns how many changed; raises on a
        database error."""
        if not self._db_path.exists():
            return 0
        with _get_conn(self._db_path) as conn:
            conn.execute("PRAGMA secure_delete=ON")
            changed = replace_addresses(conn, older_than.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
            conn.commit()
            if changed:
                _checkpoint(conn)
        return changed

    def redact_session_text(self, session_id: str, *, since: datetime) -> int:
        """Clear the words of every row that carries them in the
        conversation ``session_id`` written from ``since``, every speaker's: from
        ``memory.session_store.delete_session`` alone, after the delete's own
        access check. Returns how many changed; raises on a database error."""
        if not session_id:
            return 0
        return self._redact(
            "session_id = ? AND ts >= ?",
            (session_id, since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
            why=": conversation deleted", reason="deleted",
        )

    def redact_person_text(self, person_id: int, session_ids: list[str]) -> int:
        """Clear the words of every row that is ``person_id``'s own
        (``person_text_where``), and of their conversations ``session_ids``: from
        ``people.store._after_archive`` alone. Returns how many changed;
        raises on a database error."""
        ids = [s for s in session_ids if s]
        changed = self._redact(
            person_text_where("?"), (int(person_id),) * 3, why=": person removed", reason="removed",
        )
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            changed += self._redact(
                f"session_id IN ({','.join('?' for _ in chunk)})", tuple(chunk),
                why=": person removed", reason="removed",
            )
        return changed

    def redact_archived_text(self, archived_where: Any) -> int:
        """Clear the words of archived people's rows and conversations that
        an archive didn't reach (one before this change, or one whose clear
        failed): ``archived_where(conn)`` gives the clause, or None when this
        file holds no people. From ``audit.text_retention.clear_old_text``
        alone. Returns how many changed; raises on a database error."""
        if not self._db_path.exists():
            return 0
        with _get_conn(self._db_path) as conn:
            where = archived_where(conn)
            if not where:
                return 0
            conn.execute("PRAGMA secure_delete=ON")
            changed = redact_text_rows(conn, where, (), why=": person removed", reason="removed")
            conn.commit()
            if changed:
                _checkpoint(conn)
        return changed

    def _redact(self, where: str, params: tuple[Any, ...], *, why: str, reason: str) -> int:
        if not self._db_path.exists():
            return 0
        with _get_conn(self._db_path) as conn:
            # Overwritten text is zeroed in the file, not left in free pages.
            conn.execute("PRAGMA secure_delete=ON")
            changed = redact_text_rows(conn, where, params, why=why, reason=reason)
            conn.commit()
            if changed:
                # And out of the write-ahead log, into the zeroed main file.
                _checkpoint(conn)
        return changed

    def checkpoint(self) -> bool:
        """Move the write-ahead log into the main file and empty it: the daily
        pass retries one a reader held off. Whether it completed."""
        if not self._db_path.exists():
            return True
        with _get_conn(self._db_path) as conn:
            return _checkpoint(conn)

    def has_detail(self, event_type: str, key: str) -> bool:
        """Whether any ``event_type`` row has a true ``details[key]``, in any
        number of rows. Raises on a database error."""
        if not self._db_path.exists():
            return False
        with _get_conn(self._db_path) as conn:
            return conn.execute(
                "SELECT 1 FROM audit_log WHERE event_type = ? AND json_valid(details_json)"
                " AND json_extract(details_json, '$.' || ?) = 1 LIMIT 1",
                (event_type, key),
            ).fetchone() is not None

    def vacuum(self) -> None:
        """Rewrite the file, so no free page keeps text cleared before
        ``secure_delete`` was on. Raises on a database error."""
        if not self._db_path.exists():
            return
        conn = sqlite3.connect(str(self._db_path), timeout=30.0)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("VACUUM")
            _checkpoint(conn)
        finally:
            conn.close()

    def get(self, event_id: int) -> AuditEvent | None:
        """Fetch a single row by id, including the un-truncated `full` payload."""
        if not self._db_path.exists():
            return None
        try:
            with _get_conn(self._db_path) as conn:
                row = conn.execute(
                    "SELECT id, ts, event_type, session_id, turn_id, actor, summary, "
                    "details_json, full_json, department, private_to_principal, "
                    "private_to_person FROM audit_log WHERE id = ?",
                    (event_id,),
                ).fetchone()
        except Exception:
            logger.warning("audit.get_failed id=%s", event_id, exc_info=True)
            return None
        if row is None:
            return None
        event = _row_to_event(row)
        raw_full = row["full_json"]
        if raw_full:
            try:
                parsed = json.loads(raw_full)
                event.full = parsed if isinstance(parsed, dict) else {"value": parsed}
            except (ValueError, TypeError):
                event.full = {"raw": raw_full}
        return event

    def query(
        self,
        *,
        event_type: str | None = None,
        session_id: str | None = None,
        actor: str | None = None,
        q: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
        offset: int = 0,
        department: str | None = None,
        include_private: bool = True,
        owned_by: int | None = None,
        only_owned: bool = False,
        all_owners: bool = False,
    ) -> list[AuditEvent]:
        """Rows matching every filter given, newest first. ``include_private``
        False leaves out the rows private to the principal — filtered in SQL,
        so a page is still full and ``count`` agrees with it. A team member's
        own rows are left out unless ``owned_by`` is them; ``only_owned``
        keeps ``owned_by``'s own rows alone (none with no ``owned_by``)."""
        limit = max(1, min(limit, 1000))
        offset = max(0, offset)

        clauses: list[str] = []
        params: list[Any] = []
        clauses.append(_owner_clause(owned_by, params, only_owned, all_owners))
        if not include_private:
            clauses.append("private_to_principal = 0")
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if actor:
            clauses.append("actor = ?")
            params.append(actor)
        if department:
            # Filtered in SQL, not over the newest page: department rows are a
            # sliver of the log, so a Python filter over `limit` rows misses
            # them on a busy day (the department check-in's skip rule).
            clauses.append("department = ?")
            params.append(department)
        if since:
            clauses.append("ts >= ?")
            params.append(since)
        if until:
            clauses.append("ts <= ?")
            params.append(until)
        if q:
            clauses.append(r"summary LIKE ? ESCAPE '\'")
            params.append(f"%{_escape_like(q)}%")

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            "SELECT id, ts, event_type, session_id, turn_id, actor, summary, details_json, "
            f"department, private_to_principal, private_to_person FROM audit_log {where} "
            "ORDER BY id DESC LIMIT ? OFFSET ?"
        )
        params.extend([limit, offset])

        if not self._db_path.exists():
            return []
        with _get_conn(self._db_path) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_event(r) for r in rows]

    def count(
        self,
        *,
        event_type: str | None = None,
        session_id: str | None = None,
        actor: str | None = None,
        q: str | None = None,
        since: str | None = None,
        until: str | None = None,
        include_private: bool = True,
        owned_by: int | None = None,
        only_owned: bool = False,
        all_owners: bool = False,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        clauses.append(_owner_clause(owned_by, params, only_owned, all_owners))
        if not include_private:
            clauses.append("private_to_principal = 0")
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if actor:
            clauses.append("actor = ?")
            params.append(actor)
        if since:
            clauses.append("ts >= ?")
            params.append(since)
        if until:
            clauses.append("ts <= ?")
            params.append(until)
        if q:
            clauses.append(r"summary LIKE ? ESCAPE '\'")
            params.append(f"%{_escape_like(q)}%")

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        if not self._db_path.exists():
            return 0
        with _get_conn(self._db_path) as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM audit_log {where}", params
            ).fetchone()
        return int(row["n"]) if row else 0

    def _script_summary(self, where: str, params: list[Any]) -> dict[str, int]:
        """Totals over the run_script rows (chat ``kind: script`` and workflow
        ``tool: run_script``) a window holds. ``turns_avoided`` is an upper
        bound: each call past a script's first would otherwise have needed a
        model turn, unless the model had batched it with others."""
        calls = "COALESCE(CAST(json_extract(details_json,'$.calls') AS INTEGER),0)"
        with _get_conn(self._db_path) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS scripts, "
                "SUM(CASE WHEN COALESCE(json_extract(details_json,'$.ok'),"
                " json_extract(details_json,'$.outcome') = 'ok') THEN 1 ELSE 0 END) AS ok, "
                f"COALESCE(SUM({calls}),0) AS calls, "
                f"COALESCE(SUM(MAX({calls} - 1, 0)),0) AS turns_avoided, "
                "COALESCE(SUM(CAST(json_extract(details_json,'$.duration_ms') AS INTEGER)),0)"
                " AS duration_ms, "
                "SUM(CASE WHEN event_type = 'workflow_tool_call' THEN 1 ELSE 0 END) AS in_workflows "
                f"FROM audit_log {where}",
                params,
            ).fetchone()
        return {k: int(row[k] or 0) for k in _zero_scripts()}

    def _capped_calls(self, where: str, params: list[Any]) -> list[dict[str, Any]]:
        """The calls a cost cap refused (``cost_cap_reached`` rows), counted
        by day (UTC, as ``by_day``) and scope."""
        with _get_conn(self._db_path) as conn:
            rows = conn.execute(
                "SELECT substr(ts,1,10) AS day, "
                "COALESCE(json_extract(details_json,'$.scope'),'unknown') AS scope, COUNT(*) AS calls "
                f"FROM audit_log {where} GROUP BY day, scope ORDER BY day ASC, scope ASC",
                params,
            ).fetchall()
        return [{"day": row["day"], "scope": str(row["scope"]), "calls": int(row["calls"])} for row in rows]

    def _python_job_summary(self, where: str, params: list[Any]) -> dict[str, float | int]:
        """Totals over the ``python_job`` rows a window holds, plus the model
        usage of the turns that ran one (the whole turn: writing the job's
        code, reading its result and anything else that turn did)."""

        def num(field: str) -> str:
            return f"COALESCE(CAST(json_extract(details_json,'$.{field}') AS INTEGER),0)"

        jobs_where = where.replace("event_type = 'cache_event'", "event_type = 'python_job'")
        with _get_conn(self._db_path) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS jobs, "
                "SUM(CASE WHEN json_extract(details_json,'$.ok') THEN 1 ELSE 0 END) AS ok, "
                "SUM(CASE WHEN json_extract(details_json,'$.saved_tool') IS NOT NULL"
                " THEN 1 ELSE 0 END) AS saved_runs, "
                f"SUM(CASE WHEN {num('attachments')} > 0 THEN 1 ELSE 0 END) AS attachments, "
                f"COALESCE(SUM({num('duration_ms')}),0) AS duration_ms, "
                f"COALESCE(SUM({num('cpu_ms')}),0) AS cpu_ms, "
                f"COALESCE(MAX({num('peak_mb')}),0) AS peak_mb_max, "
                f"COALESCE(SUM({num('bytes_in')}),0) AS bytes_in, "
                f"COALESCE(SUM({num('bytes_out')}),0) AS bytes_out "
                f"FROM audit_log {jobs_where}",
                params,
            ).fetchone()
            turns = conn.execute(
                f"SELECT COUNT(DISTINCT turn_id) AS turns, {_USAGE_SUM_COLS} FROM audit_log "
                f"{where} AND turn_id IN (SELECT turn_id FROM audit_log {jobs_where}"
                " AND turn_id IS NOT NULL)",
                params + params,
            ).fetchone()
        totals: dict[str, float | int] = {k: int(row[k] or 0) for k in _PYTHON_JOB_FIELDS[:9]}
        model = _row_to_usage(turns)
        totals["turns"] = int(turns["turns"] or 0)
        for k in ("input_tokens", "output_tokens", "cache_read_input_tokens"):
            totals[k] = int(model[k])
        totals["cost_usd"] = float(model["cost_usd"])
        return totals

    def usage_summary(
        self,
        *,
        since: str | None = None,
        until: str | None = None,
        include_private: bool = True,
    ) -> dict[str, Any]:
        """Aggregate token usage + cost from `cache_event` rows over an optional
        time window. Grouping is done in SQL (`json_extract`) so this scales past
        the 1000-row cap on `query()` — a busy DB can have far more cache_event
        rows than that. Returns totals plus by-day, by-model and by-source
        breakdowns (source = the row's `actor`: executive, specialist_research,
        research_synthesis, triage, …; rows without one group as `unknown`).

        Each `cache_event` row carries the per-call token breakdown and (for
        OpenRouter calls) the actual `cost_usd`, or for Anthropic calls their
        tokens at the dated model price file (`audit.pricing`); missing/garbled fields coalesce
        to 0, and rows that predate cost capture contribute 0 cost. `since`/
        `until` bound the ISO `ts` column with the same string comparison used by
        `query()`/`count()`, and ``include_private`` False leaves out the rows
        private to the principal, as there.
        """
        empty: dict[str, Any] = {
            "totals": _zero_usage(), "by_day": [], "by_model": [], "by_source": [], "capped_calls": [],
            "scripts": _zero_scripts(), "python_jobs": _zero_python_jobs(),
        }
        if not self._db_path.exists():
            return empty

        clauses = ["event_type = 'cache_event'"]
        params: list[Any] = []
        if not include_private:
            clauses.append("private_to_principal = 0")
        if since:
            clauses.append("ts >= ?")
            params.append(since)
        if until:
            clauses.append("ts <= ?")
            params.append(until)
        where = "WHERE " + " AND ".join(clauses)

        with _get_conn(self._db_path) as conn:
            totals_row = conn.execute(
                f"SELECT {_USAGE_SUM_COLS} FROM audit_log {where}", params
            ).fetchone()
            # substr(ts,1,10) = the YYYY-MM-DD (UTC) prefix of the ISO timestamp.
            by_day_rows = conn.execute(
                f"SELECT substr(ts,1,10) AS day, {_USAGE_SUM_COLS} "
                f"FROM audit_log {where} GROUP BY day ORDER BY day ASC",
                params,
            ).fetchall()
            by_model_rows = conn.execute(
                "SELECT COALESCE(json_extract(details_json,'$.model'),'unknown') AS model, "
                f"{_USAGE_SUM_COLS} FROM audit_log {where} "
                "GROUP BY model ORDER BY input_tokens DESC",
                params,
            ).fetchall()
            by_source_rows = conn.execute(
                f"SELECT COALESCE(actor,'unknown') AS source, {_USAGE_SUM_COLS} "
                f"FROM audit_log {where} GROUP BY source ORDER BY input_tokens DESC",
                params,
            ).fetchall()

        return {
            "capped_calls": self._capped_calls(where.replace(
                "event_type = 'cache_event'", "event_type = 'cost_cap_reached'"
            ), params),
            "scripts": self._script_summary(where.replace(
                "event_type = 'cache_event'", _SCRIPT_ROWS
            ), params),
            "python_jobs": self._python_job_summary(where, params),
            "totals": _row_to_usage(totals_row),
            "by_day": [{"day": r["day"], **_row_to_usage(r)} for r in by_day_rows],
            "by_model": [{"model": r["model"], **_row_to_usage(r)} for r in by_model_rows],
            "by_source": [
                {"source": r["source"], **_row_to_usage(r)} for r in by_source_rows
            ],
        }

    def erpnext_usage(
        self,
        *,
        since: str | None = None,
        until: str | None = None,
        include_private: bool = True,
    ) -> dict[str, Any]:
        """What ERPNext work cost, per unit of work, over an optional window.

        Each turn counts once, under the first of ``ERPNEXT_USAGE_KINDS`` it
        belongs to, with every model call it made (the Executive's
        iterations, the specialists it consulted, its post-turn passes).
        Per kind: how many, their total tokens and cost, and the median and
        90th percentile of one unit's tokens and cost. Figures only: no
        question, answer or ERPNext data. The window bounds the rows that
        mark a turn as ERPNext's; ``include_private`` False leaves out the
        model calls private to the principal, as ``usage_summary`` does.
        """
        from openexecutive.audit.pricing import MAX_TOKENS, price_table

        table = price_table()

        empty = {
            "prices_as_of": table.prices_as_of,
            "kinds": [_kind_summary(kind, []) for kind in ERPNEXT_USAGE_KINDS],
        }
        if not self._db_path.exists():
            return empty

        bounds = ""
        bound_params: list[Any] = []
        if since:
            bounds += " AND ts >= ?"
            bound_params.append(since)
        if until:
            bounds += " AND ts <= ?"
            bound_params.append(until)
        private = "" if include_private else " AND private_to_principal = 0"
        tagged = _ERPNEXT_TURNS.format(scope=bounds + private)
        tag_params = bound_params * _ERPNEXT_TURN_PARTS

        with _get_conn(self._db_path) as conn:
            tag_rows = conn.execute(tagged, tag_params).fetchall()
            call_rows = conn.execute(
                f"WITH tagged AS ({tagged}) "
                "SELECT turn_id, details_json FROM audit_log "
                "WHERE event_type = 'cache_event' "
                f"AND turn_id IN (SELECT turn_id FROM tagged){private}",
                tag_params,
            ).fetchall()

        kind_of: dict[str, int] = {}
        for row in tag_rows:
            tagged_turn, rank = str(row["turn_id"]), int(row["rank"])
            kind_of[tagged_turn] = min(rank, kind_of.get(tagged_turn, rank))

        turns: dict[str, dict[str, Any]] = {}
        for row in call_rows:
            turn_id = str(row["turn_id"])
            try:
                details = json.loads(row["details_json"] or "{}")
            except (TypeError, ValueError):
                details = {}
            if not isinstance(details, dict):
                details = {}
            turn = turns.setdefault(turn_id, {
                "calls": 0, **dict.fromkeys(_TOKEN_FIELDS, 0), "web_search_requests": 0,
                "tokens": 0, "cost_usd": 0.0, "estimated_calls": 0, "unpriced_calls": 0,
            })
            turn["calls"] += 1
            for key in (*_TOKEN_FIELDS, "web_search_requests"):
                try:
                    value = min(max(int(details.get(key) or 0), 0), MAX_TOKENS)
                except (TypeError, ValueError, OverflowError):
                    value = 0
                turn[key] += value
                if key in _TOKEN_FIELDS:
                    turn["tokens"] += value
            cost, estimated = _row_cost(details, table)
            if cost is None:
                turn["unpriced_calls"] += 1
            else:
                turn["cost_usd"] += cost
                turn["estimated_calls"] += int(estimated)

        by_kind: dict[str, list[dict[str, Any]]] = {kind: [] for kind in ERPNEXT_USAGE_KINDS}
        for turn_id, turn in turns.items():
            if turn_id in kind_of:
                by_kind[ERPNEXT_USAGE_KINDS[kind_of[turn_id]]].append(turn)
        for turn_id, rank in kind_of.items():
            if rank in (_WOKEN, _BRIEF) and turn_id not in turns:
                by_kind[ERPNEXT_USAGE_KINDS[rank]].append({
                    "calls": 0, **dict.fromkeys(_TOKEN_FIELDS, 0), "web_search_requests": 0,
                    "tokens": 0, "cost_usd": 0.0, "estimated_calls": 0, "unpriced_calls": 0,
                })
        return {
            "prices_as_of": table.prices_as_of,
            "kinds": [_kind_summary(kind, by_kind[kind]) for kind in ERPNEXT_USAGE_KINDS],
        }


# --------------------------------------------------------------------------- #
# Module-level singleton so non-FastAPI call sites (Executive, schedule tools,
# integration handlers) can log without threading an instance around.
# --------------------------------------------------------------------------- #

_default_logger: AuditLogger | None = None


def set_audit_logger(instance: AuditLogger | None) -> None:
    global _default_logger
    _default_logger = instance


def get_audit_logger() -> AuditLogger:
    global _default_logger
    if _default_logger is None:
        _default_logger = AuditLogger()
    return _default_logger


def log_event(
    event_type: str,
    summary: str,
    *,
    session_id: str | None = None,
    turn_id: str | None = None,
    actor: str | None = None,
    details: dict[str, Any] | None = None,
    full: dict[str, Any] | None = None,
    department: str | None = None,
    private: bool = False,
    private_to_person: int | None = None,
    principal_only: bool = False,
    principal_only_always: bool = False,
) -> None:
    """Fire-and-forget convenience wrapper around the default logger.

    When ``session_id`` / ``turn_id`` aren't passed explicitly, fall back to
    the active audit ContextVars (set via ``set_turn`` / ``bind_turn`` at
    the start of every chat turn). Without this fallback, ad-hoc emitters
    that don't thread the ids themselves — e.g. ``honcho_client``'s
    ``_emit_peer_memory`` — produce rows with ``session_id=NULL``, which
    are then invisible in the session-grouped audit view.
    """
    if session_id is None or turn_id is None:
        from openexecutive.audit.context import get_active_ids
        ctx_session, ctx_turn = get_active_ids()
        if session_id is None:
            session_id = ctx_session
        if turn_id is None:
            turn_id = ctx_turn
    try:
        get_audit_logger().log(
            event_type,
            summary,
            session_id=session_id,
            turn_id=turn_id,
            actor=actor,
            details=details,
            full=full,
            department=department,
            private=private,
            private_to_person=private_to_person,
            principal_only=principal_only,
            principal_only_always=principal_only_always,
        )
    except Exception:
        logger.warning("audit.log_event_failed event_type=%s", event_type, exc_info=True)
