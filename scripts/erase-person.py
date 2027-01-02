#!/usr/bin/env python3
"""Erase one demo person from OpenExecutive, for an erasure request.

A one-off for a request that arrives before the audit log clears people's
words on its own. It works on the code that is live then and on the code
after it. For one person on the directory's demo list (never the principal,
never anyone else), it:

1. Clears the words of their audit rows and of every row in their
   conversations, the same way ``audit.logger.redact_text_rows`` does, with the
   same ``text_cleared`` marker, so the daily clearing later sees them as done.
   Rows of the kinds ``audit.kept_text`` keeps are left as they are. Their
   address in ``actor`` (and in a sign-in's summary) becomes ``person:<id>``.
   The answer check's own record of changed sentences is not touched: it
   drops its text after 30 days by itself.
2. Deletes their conversations and their own rows, through the nightly demo
   reset's lists (``cli.demo_reset.PERSON_STATE`` / ``SESSION_STATE``) and
   ``THEIRS`` below, plus what hangs off those rows (``HANGING``), the open
   loops their conversations opened, their alerts and drafted documents (with
   any share link), their uploads (file, search chunks and row together, as
   ``DELETE /documents/{name}`` does), the files attached in their
   conversations, their kept ERP files, and what peer memory (Honcho) holds
   of them. On a row that is someone else's or the company's, only their
   number is emptied (``BLANKED``), or the row stays as it is and is counted
   for a person to decide (``KEPT``, each with its reason). An approval card
   they were the approver of goes unless it was decided: then its row stays
   as the record of who decided what, when and with what result, without its
   words (``CARD_WORDS``); an approval that stopped half way closes as failed.
   Rows that name
   only the conversation they came from are found by it (``HANGING``,
   ``_from_their_chats``): what they sent or asked for goes, and a card
   someone else decides is kept and counted. Every column that can hold a
   person's number or a conversation is in one of these lists: a test compares
   them with the schema, and the deletes and the read-back use the same ones.
3. Removes their entries from the search index: every ``recent_research``
   chunk with their person id, or of one of their documents.
4. Deletes the Act as me credential file of each of their addresses, before
   any row goes (someone archived earlier may still have one). The grant
   itself is revoked at Google or Microsoft (docs/deployment.md, Act as me).
   An address dropped before this run (an archive drops all but the first)
   can't be looked up, so files under no listed person's address are counted
   for a person to check, not deleted.
5. Archives them (``people.store.archive_person``), then blanks the People row: the name becomes "Deleted
   person <id>", and the email, chat handles and directory link are emptied.
   The id stays, so the rows that point at it still hold together.
6. Reads back, counts only: what is left of each, what was kept on purpose,
   and how many rows in the database and the search index still contain their
   address, name or chat handle. The saved copies of other clients' databases
   (``_client_slots``) are searched the same way, never changed.

It prints counts, table names and the numbers of decided cards
(``decided_cards``: a person looks at each before ``--apply`` takes its words),
never a name, address or text. With no ``--apply`` it changes nothing and
prints what it would do: it reads the database and the search index's own
SQLite file opened immutable, so no file beside them is made or touched, and
never opens the search index's client. A file with changes still waiting beside
it (a ``-wal`` or ``-journal`` that holds any), or an index with queued writes
its segment hasn't applied, both left by a process that didn't stop cleanly,
can't be read that way: the report refuses, and starting the API and stopping
it again writes them in.

**Before running it:** delete (or disable) their user in the identity
provider, or the directory sync brings them back. Stop the API, so nothing
writes while it runs and the index isn't open twice: both the report and
``--apply`` take the demo reset's lock exclusively for the whole run, which a
running API holds shared, so either refuses while the API is up. The lock's
file must already be in the company folder, as a running API leaves it, and
where there is no file lock (not Linux) the script refuses unless
``--no-lock`` is given. Then, in the API's image with the data volume
mounted::

    docker compose stop api
    docker compose run --rm --no-deps api python /data/erase-person.py --person-id N
    docker compose run --rm --no-deps api python /data/erase-person.py --person-id N \\
        --apply --identity-user-removed --backup-dir /data/erase-backup-N
    docker compose start api

``--backup-dir`` gets a copy of the database and the search index from just
before, readable by its owner only. It holds the person's data: delete it once
the run has been checked, and before the next backup of the data volume, which
would otherwise copy it. Both files are rewritten afterwards (VACUUM), so the
deleted text leaves their free pages too; ``--no-vacuum`` skips that.

A run that stops part-way says so; the same command with a new
``--backup-dir`` picks up what is left. Once the People row is blank, their
name, address and handles are gone from it, so a later run can't search for
them and says so: the output to keep is that of the run that blanked it. The
search index and files go before any row, because the rows are how they are
found.

An address someone else on the People list holds now (a re-registered
account) is replaced only on audit rows written before that person's row was
made; the rest are theirs, and the count is printed for a person to judge.
A credential file under such an address is kept and counted the same way.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import shutil
import sqlite3
import sys
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REASON = "removed"
WHY = ": person removed"
CHUNK = 500
# cli.demo_reset.LOCK_NAME, in the company folder (a test holds them equal).
LOCK_NAME = ".demo_reset.lock"

# --------------------------------------------------------------------------- #
# Clearing a row's words: the installed code's when it has it; else this
# copy of it, which tests/unit/test_erase_person.py holds equal to that code.
# --------------------------------------------------------------------------- #

KEPT_EVENT_TYPES: frozenset[str] = frozenset("""
    alert_ack alert_answered alert_approval_done alert_approval_failed alert_approved
    alert_dismissed alert_dismissed_own_copy alert_reopened alert_reopened_own_copy alert_review
    alert_review_changed alert_review_closed alert_review_drafted alert_review_escalated
    alert_review_merged alert_review_nudged alert_review_routed alert_review_suggested_workflow
    alert_snoozed alert_snoozed_own_copy alert_sweep alert_unsnoozed alert_unsnoozed_own_copy
    alerts_bulk_ack answer_check app_action_done app_action_proposed app_action_refused
    approvals_offer_allowed approvals_offer_kept artifact_archived artifact_deleted
    artifact_restored audit_text_cleared auth_login auth_logout cache_event cards_passed_to_principal
    chat_card_sent
    contact_change_accepted contact_change_dismissed contact_change_undone contact_note_edited
    contact_note_removed contacts_kept cost_cap_reached decision_class_mode_changed
    delegation_actions_allowed delegation_actions_approved delegation_actions_dismissed
    delegation_actions_handled delegation_actions_held delegation_actions_proposed
    delegation_calendar_changed delegation_chat_draft_deleted delegation_chat_draft_edited
    delegation_chat_draft_sent delegation_credential_deleted delegation_disclosure_changed
    delegation_draft_replaced delegation_drafted delegation_example_kept delegation_follow_up_drafted
    delegation_gmail_verified delegation_handle_it_changed delegation_handle_it_kept_on
    delegation_inbox_changed delegation_inbox_scanned delegation_invite_answered
    delegation_invite_carded delegation_invite_dismissed delegation_invite_handled
    delegation_learned_removed delegation_mail_watch_expired delegation_mail_watch_found
    delegation_mail_watch_set delegation_reminder_sent delegation_reminder_set
    delegation_reply_allowed delegation_reply_closed delegation_reply_dismissed
    delegation_reply_drafted delegation_reply_edited delegation_reply_handled
    delegation_reply_sent delegation_reply_work delegation_settings_changed
    delegation_sign_in_notice_sent delegation_training_changed delegation_voice_changed
    delegation_voice_described delegation_workflow_send_refused delegation_workflow_sent
    demo_admin_refused demo_person_archive_refused demo_person_archived demo_reset
    demo_reset_failed department_action_declined department_action_done department_action_failed
    department_action_held department_created department_deleted department_updated
    directory_admit directory_person_created directory_person_linked directory_person_restored
    directory_person_suspended directory_person_unlinked directory_person_updated directory_sync
    document_deleted document_replaced document_share_stopped document_shared dynamic_workflow erp_file_deleted erp_file_downloaded
    erp_file_made erp_file_refused erp_file_used erpnext_a2a_exchange erpnext_a2a_refused
    erpnext_alert_kept_up erpnext_authority_read erpnext_carried erpnext_credit_approver_checked
    erpnext_draft_already_open erpnext_draft_changed erpnext_draft_configurer_refused
    erpnext_draft_created erpnext_draft_dismissed erpnext_draft_failed erpnext_draft_kept_up
    erpnext_draft_proposed erpnext_draft_refused erpnext_draft_routed_check
    erpnext_draft_sod_refused erpnext_oversight_exported erpnext_rule_card_left
    erpnext_rule_check_refused erpnext_rule_checked erpnext_rule_closed erpnext_rule_dismissed
    erpnext_rule_failed erpnext_rule_proposed erpnext_rule_refused executive_paused
    executive_resumed external_monitor_poll external_signal_deferred external_signal_promoted
    external_signal_received external_signal_suppressed fact_approval_changed fact_confirmation
    fact_edited fact_retired fact_reviewed file_saved goal_created goal_deleted
    goal_status_review goal_updated held_messages_dropped held_messages_released
    history_conversation_forgotten history_note_changed history_note_forgotten
    history_notes_added history_reminder_sent history_settings_changed mcp_runtime_server_failed
    mcp_runtime_tools_approved mcp_url_tool_not_allowed meeting_brief_offered
    meeting_brief_prepared notification_settings_changed
    outside_content_mode_changed party_link_answered party_links_forgotten party_list_read
    person_data_erased person_data_erasure_started person_restored person_suspended principal_set promise_checked promise_closed
    promise_forgotten promise_proposed promise_recorded promise_refused promise_reopened
    pushback_model python_job record_documents_read record_tag_removed record_tag_set
    review_bulk_approve review_curate right_now_ping roster_ack_sent roster_ack_uncertain
    roster_ack_withheld roster_email_answer_refused roster_message_replayed
    roster_request_resolved saved_tool_changed session_rewound session_shared
    standing_rule_deleted standing_rule_replaced
    take_the_lead_changed task_assignment_notice value_summary_not_sent value_summary_sent
    watch_job_check watch_job_configured watch_job_run_notice watch_job_run_now watch_proposal
    watch_row_dismissed watch_row_reopened watch_run watchlist_auto_disabled
    watchlist_research_added watchlist_research_carried watchlist_research_periodic_failed
    watchlist_research_periodic_ran watchlist_research_periodic_skipped
    watchlist_research_rejected watchlist_research_suggested watchlist_suggestion_approved
    watchlist_suggestion_declined watchlist_suggestion_expired worked_out_added
    worked_out_edited worked_out_forgotten workflow_rerun workflow_resume workflow_resume_skipped
    workflow_run_deleted workflow_run_skipped workflow_run_stopped workflows_passed_to_principal
    workspace_settings_changed
""".split())  # noqa: SIM905
PERSON_TEXT_EVENT_TYPES: tuple[str, ...] = ('attunement', 'chat_review', 'delegation_inbox_mail', 'human_resolution', 'integration_inbound', 'peer_memory')

_KEPT_LABELS = frozenset({
    "tool", "kind", "via", "direction", "model", "refused", "held", "specialist", "department",
})
_KEPT_CODES = _KEPT_LABELS | {
    "channel", "source_channel", "provider", "outcome", "choice", "relation", "op", "phase", "new_status",
    "metric", "mode", "surface", "source", "collection", "skipped", "failure", "feedback", "run_id",
    "workflow", "step_id",
}
_REASON_IS_A_CODE = frozenset({"attunement", "chat_review"})
_OUTSIDE_IDS = frozenset({"chat_id", "user_id", "channel_id", "message_id", "thread_id"})
_LABEL_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,80}$")
_CHAT_LEADS = ("User (added while working)", "User", "Executive")
_TURN_EVENT_TYPES = ("chat_turn", "tool_invocation", "specialist_consult")
_CONSULTED_RE = re.compile(r"^Consulted [A-Za-z0-9_\-]{1,60}")
SIGN_IN_EVENT_TYPES = ("auth_login", "auth_logout")


def cleared_summary(event_type: str, summary: str, details: dict[str, Any], why: str) -> str:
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
    kinds = ",".join(f"'{t}'" for t in PERSON_TEXT_EVENT_TYPES)
    return (
        f"private_to_person IN ({people}) OR (event_type IN ({kinds}) AND "
        f"(CASE WHEN json_valid(details_json) THEN json_extract(details_json, '$.person_id') END IN ({people})"
        f" OR CASE WHEN json_valid(details_json) THEN json_extract(details_json, '$.sender_person_id') END"
        f" IN ({people})))"
    )


def redact_text_rows(conn: sqlite3.Connection, where: str, params: tuple[Any, ...], *, why: str, reason: str) -> int:
    marks = ",".join("?" for _ in KEPT_EVENT_TYPES)
    rows = conn.execute(
        "SELECT id, event_type, summary, details_json FROM audit_log"  # noqa: S608
        f" WHERE event_type NOT IN ({marks}) AND ({where})"
        " AND (details_json IS NULL OR NOT json_valid(details_json)"
        "      OR json_extract(details_json, '$.text_cleared') IS NULL)",
        (*KEPT_EVENT_TYPES, *params),
    ).fetchall()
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


def clearing() -> tuple[Callable[..., int], Callable[[str], str], str]:
    """(redact_text_rows, person_text_where, whose): the installed code's
    when it clears words itself, else this file's copy."""
    try:
        from openexecutive.audit import logger as installed

        return installed.redact_text_rows, installed.person_text_where, "installed"
    except (ImportError, AttributeError):
        return redact_text_rows, person_text_where, "copy"


# --------------------------------------------------------------------------- #
# The person and where their data lives
# --------------------------------------------------------------------------- #


class Refused(Exception):
    """The run can't go ahead; nothing was changed."""


@contextmanager
def reset_lock(paths: Paths, *, no_lock: bool = False) -> Iterator[None]:
    """The demo reset's lock, taken exclusively for the whole run. A running
    API holds it shared from the first step of its start to the last of its
    stop, and a reset exclusively, so this refuses while either runs.

    Its file must be there already, as a running API leaves it: one missing
    means the API never ran with this folder, or the path is wrong, so the
    run refuses and makes nothing. Where there is no flock (not Linux) it
    refuses too, unless ``no_lock`` says the API is known to be stopped."""
    try:
        import fcntl
    except ImportError:
        if not no_lock:
            raise Refused(
                "there is no file lock here to keep the API out: stop the API and add --no-lock"
            ) from None
        yield
        return
    path = paths.company / LOCK_NAME
    if not path.is_file():
        raise Refused(
            f"{LOCK_NAME} isn't in the company folder: the API has never run with this data, or the path is wrong"
        )
    handle = path.open("rb")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("the API (or a demo reset) is running: stop it first") from None
        yield
    finally:
        handle.close()


def read_only(path: Path, *, at_rest: bool) -> sqlite3.Connection:
    """The SQLite file ``path``, opened for reading only. At rest (a report)
    it is opened immutable, so no lock, journal, ``-wal`` or ``-shm`` file is
    made or touched; immutable reads the file alone, so one with changes
    still waiting beside it is refused."""
    if at_rest:
        for suffix in ("-wal", "-journal"):
            side = path.with_name(path.name + suffix)
            if side.exists() and side.stat().st_size:
                raise Refused(
                    f"{path.name} has changes not yet written into it ({side.name}): start the API and stop "
                    "it again, which writes them in, then run this again"
                )
        return sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    return sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)


@dataclass
class Paths:
    db: Path
    company: Path
    chroma: Path

    @classmethod
    def from_settings(cls) -> Paths:
        from openexecutive.config import get_settings
        from openexecutive.memory import episodic

        settings = get_settings()
        return cls(
            db=Path(episodic.DB_PATH).resolve(),
            company=Path(settings.company_profile_path).parent.resolve(),
            chroma=Path(settings.vector_store_path).resolve(),
        )


@dataclass
class Person:
    id: int
    # Kept in memory for the read-back only; never printed.
    needles: list[str] = field(default_factory=list)
    emails: list[str] = field(default_factory=list)
    # Their chat handles, by channel.
    handles: dict[str, str] = field(default_factory=dict)
    # An address someone else on the People list holds now (a re-registered
    # account): replaced only on audit rows written before that person's row
    # was made, so their own sign-ins keep their address. By address, the
    # cut-off in the audit log's time format.
    shared_since: dict[str, str] = field(default_factory=dict)
    # Their People row is blank already, from an earlier run: what it said
    # is no longer there to search for.
    blanked: bool = False


def blank_name(person_id: int) -> str:
    """The name an erased person's People row has."""
    return f"Deleted person {person_id}"


def _tables(conn: sqlite3.Connection) -> dict[str, set[str]]:
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {n: {r[1] for r in conn.execute(f'PRAGMA table_info("{n}")')} for n in names}


def _chunks(values: list[Any]) -> Iterable[list[Any]]:
    for start in range(0, len(values), CHUNK):
        yield values[start:start + CHUNK]


def _select_in(conn: sqlite3.Connection, sql: str, values: list[Any]) -> list[Any]:
    out: list[Any] = []
    for chunk in _chunks(values):
        out += [r[0] for r in conn.execute(sql.format(marks=",".join("?" * len(chunk))), chunk)]
    return out


def _count_in(conn: sqlite3.Connection, tables: dict[str, set[str]], table: str, column: str, values: list[Any]) -> int:
    if not values or column not in tables.get(table, set()):
        return 0
    return sum(
        conn.execute(f'SELECT COUNT(*) FROM "{table}" WHERE "{column}" IN ({",".join("?" * len(c))})', c).fetchone()[0]  # noqa: S608
        for c in _chunks(values)
    )


def _delete_in(conn: sqlite3.Connection, tables: dict[str, set[str]], table: str, column: str, values: list[Any]) -> int:
    if not values or column not in tables.get(table, set()):
        return 0
    return sum(
        conn.execute(f'DELETE FROM "{table}" WHERE "{column}" IN ({",".join("?" * len(c))})', c).rowcount  # noqa: S608
        for c in _chunks(values)
    )


# --------------------------------------------------------------------------- #
# Where a person's number is kept
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Column:
    """A column that can hold a person: their number, or ``value`` with it
    filled in (a key such as ``person:7``; a ``*`` in it stands for any text).
    ``only`` narrows it to rows whose other column holds one of the values
    given."""

    table: str
    name: str
    value: str = ""
    only: tuple[str, tuple[str, ...]] | None = None

    def where(self, tables: dict[str, set[str]], person_id: int) -> tuple[str, list[Any]] | None:
        """The condition for this person's rows; None where the installed
        schema has no such table or column."""
        have = tables.get(self.table, set())
        if self.name not in have or (self.only is not None and self.only[0] not in have):
            return None
        test = "GLOB" if "*" in self.value else "="
        sql, params = f'"{self.name}" {test} ?', [self.value.format(id=person_id) if self.value else person_id]
        if self.only is not None:
            sql += f' AND "{self.only[0]}" IN ({",".join("?" * len(self.only[1]))})'
            params += self.only[1]
        return sql, params


# Rows that are theirs alone, deleted, besides demo_reset.PERSON_STATE's.
THEIRS: tuple[Column, ...] = (
    Column("alert_reader_state", "person_id"),
    Column("artifact_shares", "shared_by"),
    Column("chat_asks", "person_id"),
    Column("chat_card_pushes", "person_id"),
    Column("contact_changes", "person_id"),
    Column("contact_notes", "person_id"),
    Column("delegation_mail_watches", "person_id"),
    Column("erp_files", "owner_person_id"),
    Column("erpnext_card_submit_lines", "approver_id"),
    Column("erpnext_promise_attempts", "owner"),
    Column("erpnext_promise_proposals", "owner"),
    Column("erpnext_promises", "owner"),
    Column("knowledge_gap_asks", "person_id"),
    Column("knowledge_gaps", "person_id"),
    Column("meeting_brief_days", "person_id"),
    Column("meeting_briefs", "person_id"),
    Column("named_message_claims", "person_id"),
    Column("party_domain_lists", "person_id"),
    Column("party_links", "person_id"),
    Column("party_links", "key", "contact:{id}"),
    Column("party_list_reads", "person_id"),
    Column("person_authority_scope", "person_id"),
    Column("person_availability", "person_id"),
    Column("person_details", "person_id"),
    Column("person_insights", "person_id"),
    Column("person_profiles", "person_id"),
    Column("repeat_ask_offers", "person_id"),
    Column("repeat_asks", "person_id"),
    Column("reply_habit_kept", "person_id"),
    Column("roster_requests", "resolved_person_id"),
    # What they asked to have done later, and the loops and nudges that are
    # theirs. Any other row assigned to them is under KEPT.
    Column("scheduled_actions", "created_by_person_id"),
    Column("scheduled_actions", "assigned_to_person_id", only=("kind", ("open_loop", "proactive_nudge"))),
    Column("take_the_lead_dismissed", "person_id"),
    Column("take_the_lead_allowed", "key", "act_as_me|person:{id}|*"),
    Column("take_the_lead_dismissed", "key", "act_as_me|person:{id}|*"),
    Column("usage_counters", "key", "{id}", only=("scope", ("person",))),
    Column("watch_notice_runs", "person_id"),
    Column("watch_reader_pushes", "person_id"),
    Column("watch_row_dismissals", "person_id"),
    Column("worked_out", "person_id"),
    Column("worked_out_passes", "person_id"),
    *(
        Column(table, "scope", "person:{id}")
        for table in (
            "briefing_narrative", "briefing_point_dismissed", "briefing_point_seen", "briefing_point_source",
            "briefing_reader_seen",
        )
    ),
)

# Rows that are theirs and that others are found through, so ``holdings``
# reads them first. ``person_emails`` goes with the address on the People row.
HELD: tuple[Column, ...] = (
    Column("sessions", "caller_person_id"),
    Column("alerts", "owner_person_id"),
    Column("document_records", "uploaded_by"),
    Column("person_emails", "person_id"),
)

# Rows that hang off theirs: (table, its column, which of Holdings' ids).
HANGING: tuple[tuple[str, str, str], ...] = (
    ("alert_approvals", "alert_id", "alerts"),
    ("alert_held_actions", "alert_id", "alerts"),
    ("alert_reader_state", "alert_id", "alerts"),
    ("named_message_claims", "alert_id", "alerts"),
    ("artifact_shares", "artifact_id", "artifact_ids"),
    ("erp_file_artifacts", "artifact_id", "artifact_ids"),
    ("chat_card_pushes", "decision_id", "decisions"),
    ("delegation_card_files", "decision_id", "decisions"),
    ("erpnext_card_flags", "decision_id", "decisions"),
    ("erpnext_card_submit_lines", "decision_id", "decisions"),
    ("advice_given", "session_id", "sessions"),
    ("decisions", "session_id", "sessions"),
    ("delegation_drafts", "session_id", "sessions"),
    ("erp_file_job_conversations", "session_id", "sessions"),
    ("knowledge_gap_asks", "session_id", "sessions"),
    ("meeting_briefs", "session_id", "sessions"),
    # A message sent from their chat to someone else.
    ("outbound_context", "originating_session_id", "sessions"),
    ("repeat_ask_offers", "session_id", "sessions"),
    ("repeat_asks", "session_id", "sessions"),
    ("worked_out", "session_id", "sessions"),
    # Where their workflows may send without asking: can hold addresses.
    ("workflow_approved_targets", "workflow_name", "workflows"),
    ("roster_request_messages", "request_id", "roster_requests"),
)

# The People column with their handle, by the channel's name in other tables.
HANDLES: dict[str, str] = {
    "slack": "slack_user_id", "telegram": "telegram_chat_id", "discord": "discord_user_id",
}

# Someone else's or the company's rows: the row stays, their number is
# emptied, and so is the text in the columns named.
BLANKED: dict[Column, tuple[str, ...]] = {
    # The document's record tag stays: without it a document about one
    # record would be searched like any company document.
    Column("document_records", "tagged_by"): (),
    Column("department_notes", "person_id"): (),
    Column("roster_requests", "suggested_person_id"): (),
    Column("session_shares", "shared_by_person_id"): (),
    Column("take_the_lead_log", "to_person_id"): (
        "mail_to", "mail_subject", "summary", "why", "outcome", "prompted_by",
    ),
}

_MESSAGE_THEM = "take_the_lead|message|person:{id}"
_ASSIGN_THEM = "take_the_lead|assign|person:{id}"
_BOOK_THEM = "take_the_lead|book|people:{id}"
# Theirs first, last or between others in the list of who is met.
_BOOK_THEM_AND_OTHERS = (
    "take_the_lead|book|people:{id},*", "take_the_lead|book|people:*,{id}", "take_the_lead|book|people:*,{id},*",
)

# Rows that stay and whose text was written about them: what each text
# becomes. The account owner's Home notices from an archive name them; the
# workflows and cards they list are in the audit row written with each.
REWORDED: dict[Column, dict[str, str]] = {
    Column("alerts", "external_id", "person:{id}", only=("source", ("workflows_passed",))): {
        "headline": "Workflows of Deleted person {id} are now yours", "body": "",
    },
    Column("alerts", "external_id", "person:{id}", only=("source", ("cards_passed",))): {
        "headline": "Cards waiting on Deleted person {id} passed to you", "body": "",
    },
    Column("take_the_lead_allowed", "key", _MESSAGE_THEM): {"label": "Message Deleted person {id}", "example": ""},
    Column("take_the_lead_allowed", "key", _ASSIGN_THEM): {
        "label": "Assign things to Deleted person {id}", "example": "",
    },
    Column("take_the_lead_allowed", "key", _BOOK_THEM): {
        "label": "Book meetings with Deleted person {id}", "example": "",
    },
    **{
        Column("take_the_lead_allowed", "key", key): {
            "label": "Book meetings with Deleted person {id} and others", "example": "",
        }
        for key in _BOOK_THEM_AND_OTHERS
    },
}

# A card that was decided: approved or refused, whatever came of it. One with
# a resolver is decided too (a dismissal can be stored as "no answer"). The
# rest waited, lapsed or was closed from outside, and says nothing of anyone.
DECIDED_STATUSES: tuple[str, ...] = (
    "approved_unchanged", "approved_with_edit", "executed", "executing", "failed", "rejected", "reversed",
)
# What takes the place of a decided card's words. "private" keeps the bare row
# out of everyone's list but the account owner's. The conversation can be named
# by a chat handle and the key by an address or a domain, so both go too. The
# number of what it made (``external_event_id``) stays.
CARD_WORDS: dict[str, str | None] = {
    "proposed_payload_json": '{"private": true}', "final_payload_json": None, "reversal_reason": None,
    "idempotency_key": None, "originating_session_id": None,
}
CARDS = Column("decision_instances", "approver_person_id")

# Rows kept with their number, and why. Counted and printed, so a person can
# decide on each; the number leads to a People row that is blank by then.
KEPT: dict[Column, str] = {
    Column("audit_log", "private_to_person"): "emptied, others could read the row; its words are cleared",
    Column("alerts", "routed_to_person_id"): "someone else's alert; emptied, it would be shown to other people",
    Column("alert_approvals", "approved_by_person_id"): "who approved someone else's alert",
    Column("decision_instances", "resolver_person_id"): "who decided a card",
    CARDS: "the record of a decided card, without its words",
    Column("chat_messages", "sender_person_id"):
        "their message in someone else's chat; emptied, it would read as the chat owner's",
    Column("chat_messages", "feedback_by_person_id"): "their rating in someone else's chat",
    Column("erp_file_artifacts", "owner_person_id"): "the mark that stops a document made from ERP files being mailed",
    Column("departments", "head_person_id"): "the department needs another lead",
    Column("department_goals", "owner_person_id"): "the goal needs another owner",
    Column("people", "reports_to_person_id"): "someone else reports to them",
    Column("scheduled_actions", "assigned_to_person_id"): "a schedule someone else made that goes to them",
    Column("watchlist", "route_to_person_id"): "a watch item whose news goes to them",
    Column("watch_approved", "person_id"): "amounts they approved, which count toward the day's limit",
    Column("watch_jobs", "configured_by_person_id"): "who set the job up, which its reviewer may not be",
    Column("watch_jobs", "reviewer_person_id"): "the job needs another reviewer",
    Column("workflow_runs", "awaiting_person_id"): "someone else's run that waits for them",
    **{
        Column(table, "key", key): "the account owner's own permission about them"
        for table in ("take_the_lead_allowed", "take_the_lead_dismissed")
        for key in (_MESSAGE_THEM, _ASSIGN_THEM, _BOOK_THEM, *_BOOK_THEM_AND_OTHERS)
    },
    # On their own rows these go with the row; what is left is a setting of
    # the company's, or of someone else's.
    **{
        Column(table, "updated_by", "person:{id}"): "who last changed a setting that isn't theirs alone"
        for table in (
            "attunement_profile_history", "attunement_profiles", "delegation_calendar", "delegation_disclosure",
            "delegation_handle_it", "delegation_inbox_watch", "delegation_settings", "delegation_team",
            "delegation_training", "delegation_voice", "delegation_voice_history", "history_person_settings",
            "history_settings", "history_work_style_sharing", "outside_content_mode", "take_the_lead",
        )
    },
    **{
        Column(table, "created_by", "person:{id}"): "who allowed it or asked for it, for the whole company"
        for table in ("take_the_lead_allowed", "take_the_lead_jobs", "take_the_lead_rules")
    },
}


# Rows from their conversations that someone else decides or made: kept,
# counted and printed like KEPT's, under a name of their own.
KEPT_FROM_CHATS: dict[str, str] = {
    "decision_instances.originating_session_id":
        "a card asked for in their conversation that someone else decides, or no one: its words can be theirs",
    "scheduled_actions.originating_session_id": "something someone else asked for in their conversation",
    "alerts.topic_tags": "the alert of a card they decided, or of one asked for in their conversation",
}


def own_columns() -> list[Column]:
    """Every column whose rows are theirs alone: the installed demo reset's
    and THEIRS. The deletes and the read-back both go through this. Not the
    cards they approve, which the demo reset deletes: see ``_cards``."""
    from openexecutive.cli import demo_reset

    own = dict.fromkeys([*(Column(t, c) for t, c in demo_reset.PERSON_STATE), *THEIRS])
    own.pop(CARDS, None)
    return list(own)


def _cards(tables: dict[str, set[str]], person_id: int, *, decided: bool) -> tuple[str, list[Any]] | None:
    """The WHERE for the cards they are the approver of: decided, or not."""
    if not {CARDS.name, "status", "resolver_person_id"} <= tables.get(CARDS.table, set()):
        return None
    was = f"(status != 'proposed' AND (resolver_person_id IS NOT NULL OR status IN ({','.join('?' * len(DECIDED_STATUSES))})))"
    return f"{CARDS.name} = ? AND {'' if decided else 'NOT '}{was}", [person_id, *DECIDED_STATUSES]


def _count_cards(
    conn: sqlite3.Connection, tables: dict[str, set[str]], person_id: int, *, decided: bool, with_words: bool = False
) -> int:
    where = _cards(tables, person_id, decided=decided)
    if where is None:
        return 0
    sql, params = where
    if with_words:
        sql += f" AND ({' OR '.join(f'{c} IS NOT ?' for c in CARD_WORDS)})"
        params = [*params, *CARD_WORDS.values()]
    return int(conn.execute(f"SELECT COUNT(*) FROM {CARDS.table} WHERE {sql}", params).fetchone()[0])  # noqa: S608


def decided_cards(conn: sqlite3.Connection, person_id: int) -> list[dict[str, Any]]:
    """The cards whose row stays, by number, so each can be looked at before
    its words go. Nothing a person wrote is in this."""
    where = _cards(_tables(conn), person_id, decided=True)
    if where is None:
        return []
    rows = conn.execute(
        f"SELECT id, decision_class, status FROM {CARDS.table} WHERE {where[0]} ORDER BY id", where[1]  # noqa: S608
    )
    return [{"id": int(r[0]), "kind": r[1], "status": r[2]} for r in rows]


def _delete_undecided_cards(conn: sqlite3.Connection, tables: dict[str, set[str]], person_id: int) -> int:
    where = _cards(tables, person_id, decided=False)
    if where is None:
        return 0
    return conn.execute(f"DELETE FROM {CARDS.table} WHERE {where[0]}", where[1]).rowcount  # noqa: S608


def _clear_decided_cards(conn: sqlite3.Connection, tables: dict[str, set[str]], person_id: int) -> int:
    where = _cards(tables, person_id, decided=True)
    if where is None:
        return 0
    cleared = conn.execute(
        f"UPDATE {CARDS.table} SET {', '.join(f'{c} = ?' for c in CARD_WORDS)} WHERE {where[0]}",  # noqa: S608
        [*CARD_WORDS.values(), *where[1]],
    ).rowcount
    # An approval that stopped half way. The app reads from the words whether
    # it was tried, and without them would let the card wait again, so it
    # closes as the app closes a tried one.
    conn.execute(
        f"UPDATE {CARDS.table} SET status = 'failed', resolved_at = COALESCE(resolved_at, ?)"  # noqa: S608
        f" WHERE {CARDS.name} = ? AND status = 'executing'",
        (datetime.now(UTC).isoformat(), person_id),
    )
    return cleared


def _count_column(conn: sqlite3.Connection, tables: dict[str, set[str]], column: Column, person_id: int) -> int:
    where = column.where(tables, person_id)
    if where is None:
        return 0
    return int(conn.execute(f'SELECT COUNT(*) FROM "{column.table}" WHERE {where[0]}', where[1]).fetchone()[0])  # noqa: S608


def _delete_column(conn: sqlite3.Connection, tables: dict[str, set[str]], column: Column, person_id: int) -> int:
    where = column.where(tables, person_id)
    if where is None:
        return 0
    return conn.execute(f'DELETE FROM "{column.table}" WHERE {where[0]}', where[1]).rowcount  # noqa: S608


def _blank_column(
    conn: sqlite3.Connection, tables: dict[str, set[str]], column: Column, texts: tuple[str, ...], person_id: int
) -> int:
    where = column.where(tables, person_id)
    if where is None:
        return 0
    sets = ", ".join([f'"{column.name}" = NULL', *(f"\"{t}\" = ''" for t in texts if t in tables[column.table])])
    return conn.execute(f'UPDATE "{column.table}" SET {sets} WHERE {where[0]}', where[1]).rowcount  # noqa: S608


def _reword(conn: sqlite3.Connection, tables: dict[str, set[str]], person_id: int) -> int:
    """Take their name out of the texts in REWORDED; the rows changed."""
    total = 0
    for column, texts in REWORDED.items():
        where = column.where(tables, person_id)
        new = {t: v.format(id=person_id) for t, v in texts.items() if t in tables.get(column.table, set())}
        if where is not None and new:
            sets = ", ".join(f'"{t}" = ?' for t in new)
            total += conn.execute(
                f'UPDATE "{column.table}" SET {sets} WHERE {where[0]}', [*new.values(), *where[1]]  # noqa: S608
            ).rowcount
    return total


def kept_counts(conn: sqlite3.Connection, person: Person, held: Holdings) -> dict[str, int]:
    """Rows kept with their number or from their conversations, by
    ``table.column``. Those THEIRS deletes are gone by the read-back."""
    tables = _tables(conn)
    counts: dict[str, int] = {}
    for column in KEPT:
        name = f"{column.table}.{column.name}"
        counts[name] = counts.get(name, 0) + (
            _count_cards(conn, tables, person.id, decided=True) if column == CARDS
            else _count_column(conn, tables, column, person.id)
        )
    cards: set[int] = set()
    if {"originating_session_id", "approver_person_id"} <= tables.get("decision_instances", set()):
        cards = set(_select_in(
            conn, "SELECT id FROM decision_instances WHERE originating_session_id IN ({marks})"
            f" AND approver_person_id IS NOT {int(person.id)}", held.sessions,
        ))
    counts["decision_instances.originating_session_id"] = len(cards)
    counts["scheduled_actions.originating_session_id"] = _from_their_chats(
        conn, tables, person, held.sessions, others=True
    )
    counts["alerts.topic_tags"] = _card_alerts(conn, tables, cards | set(held.decisions))
    return {k: v for k, v in counts.items() if v}


def _card_alerts(conn: sqlite3.Connection, tables: dict[str, set[str]], cards: set[int]) -> int:
    """Alerts that show one of these cards, found by the card's tag."""
    if not cards or "topic_tags" not in tables.get("alerts", set()):
        return 0
    rows = conn.execute("SELECT topic_tags FROM alerts WHERE topic_tags LIKE '%decision_instance:%'")
    return sum(1 for (t,) in rows if cards & {int(n) for n in re.findall(r"decision_instance:([0-9]+)", str(t))})


_PERSON_KEY = re.compile(r"(^|_)person_ids?$")


def _json_names(text: Any, person_id: int) -> bool:
    """Whether a JSON text has their number under a person's key."""
    try:
        todo = [json.loads(text)]
    except (TypeError, ValueError, RecursionError):
        return False
    while todo:
        value = todo.pop()
        if isinstance(value, dict):
            for key, inner in value.items():
                if _PERSON_KEY.search(key):
                    for one in inner if isinstance(inner, list) else [inner]:
                        if not isinstance(one, bool) and str(one) == str(person_id):
                            return True
                todo.append(inner)
        elif isinstance(value, list):
            todo += value
    return False


def mention_counts(conn: sqlite3.Connection, person: Person) -> dict[str, int]:
    """Rows with ``person:<id>`` anywhere in their text, or their number under
    a person's key in a JSON text (``attendee_person_ids``), by
    ``table.column``, but for the columns in KEPT. What is left of these names
    who did something (the audit log's actor) or is another row that mentions
    them."""
    counted = {(c.table, c.name) for c in KEPT if c.value and c.name != "key"}
    conn.create_function("json_names", 2, _json_names, deterministic=True)
    counts: dict[str, int] = {}
    for table, cols in _tables(conn).items():
        for name in sorted(cols):
            if table.startswith("sqlite_") or (table, name) in counted:
                continue
            try:
                count = conn.execute(
                    f'SELECT COUNT(*) FROM "{table}" WHERE "{name}" GLOB ? OR "{name}" GLOB ?'  # noqa: S608
                    f' OR ("{name}" LIKE \'%person_id%\' AND json_names("{name}", ?))',
                    (f"*person:{person.id}", f"*person:{person.id}[^0-9]*", person.id),
                ).fetchone()[0]
            except sqlite3.Error:
                continue
            if count:
                counts[f"{table}.{name}"] = count
    return counts


def load_person(conn: sqlite3.Connection, person_id: int) -> Person:
    """The person, if they may be erased by this script: on the directory's
    demo list, not the principal. Raises Refused otherwise."""
    tables = _tables(conn)
    cols = tables.get("people", set())
    if "directory_demo" not in cols:
        raise Refused("this database has no directory demo list")
    row = conn.execute(
        "SELECT full_name, email, is_principal, directory_demo FROM people WHERE id = ?", (person_id,)
    ).fetchone()
    if row is None:
        raise Refused("no person with that id")
    if row[2]:
        raise Refused("that person is the principal")
    if not row[3]:
        raise Refused("that person is not on the directory's demo list")
    emails = [str(row[1]).strip().lower()] if row[1] else []
    if "person_emails" in tables:
        emails += [str(r[0]).strip().lower() for r in conn.execute(
            "SELECT email FROM person_emails WHERE person_id = ?", (person_id,)
        ) if r[0]]
    emails = sorted({e for e in emails if e})
    shared_since: dict[str, str] = {}
    for email in emails:
        made = [str(r[0]) for r in conn.execute(
            "SELECT created_at FROM people WHERE id != ? AND lower(trim(email)) = ?", (person_id, email)
        )]
        if "person_emails" in tables:
            made += [str(r[0]) for r in conn.execute(
                "SELECT p.created_at FROM person_emails e JOIN people p ON p.id = e.person_id"
                " WHERE e.person_id != ? AND lower(trim(e.email)) = ?", (person_id, email),
            )]
        if made:
            shared_since[email] = min(_audit_time(m) for m in made)
    name = str(row[0] or "").strip()
    # The name this script gave is not theirs, and is on the row that stays.
    blanked = name == blank_name(person_id)
    if blanked:
        name = ""
    # A shared address is someone else's too: never searched for.
    needles = sorted({e for e in emails if e not in shared_since} | ({name} if len(name) >= 5 else set()))
    handles: dict[str, str] = {}
    for channel, column in HANDLES.items():
        if column not in cols:
            continue
        handle = conn.execute(f"SELECT {column} FROM people WHERE id = ?", (person_id,)).fetchone()[0]  # noqa: S608
        handle = str(handle or "").strip()
        # One someone else has too is theirs as well: left alone.
        if handle and not conn.execute(
            f"SELECT 1 FROM people WHERE id != ? AND trim({column}) = ?", (person_id, handle)  # noqa: S608
        ).fetchone():
            handles[channel] = handle
    needles += sorted({h for h in handles.values() if len(h) >= 6} - set(needles))
    return Person(
        id=person_id, needles=needles, emails=emails, handles=handles, shared_since=shared_since, blanked=blanked,
    )


def _audit_time(stamp: str) -> str:
    """A People row's ``created_at`` in the audit log's time format, for a
    plain string comparison with ``audit_log.ts``. An unreadable one gives the
    earliest time, so nothing is replaced on its account."""
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _address_where(person: Person, email: str) -> tuple[str, tuple[Any, ...]]:
    """The audit rows that carry ``email`` as theirs: every one, or for a
    shared address only those written before its other holder's row."""
    where = "(lower(trim(actor)) = ? OR instr(lower(summary), ?) > 0)"
    if email in person.shared_since:
        return where + " AND ts < ?", (email, email, person.shared_since[email])
    return where, (email, email)


# --------------------------------------------------------------------------- #
# What they have
# --------------------------------------------------------------------------- #


@dataclass
class Holdings:
    sessions: list[str]
    alerts: list[int]
    runs: list[str]
    uploads: list[str]
    decisions: list[int] = field(default_factory=list)
    roster_requests: list[int] = field(default_factory=list)
    workflows: list[str] = field(default_factory=list)
    erp_files: list[str] = field(default_factory=list)

    @property
    def artifact_ids(self) -> list[str]:
        return [f"alert:{a}" for a in self.alerts] + [f"run:{r}" for r in self.runs]


def passed_workflows(conn: sqlite3.Connection, person: Person) -> dict[str, Any]:
    """The workflows an archive gave to the account owner, which are found by
    their number no longer, and other people's whose results went to them: how
    many, and the audit rows that name them. A workflow's name can hold
    someone's name, so none is printed."""
    found: dict[str, Any] = {"owned": 0, "recipient_only": 0, "audit_rows": []}
    if not {"id", "event_type", "details_json"} <= _tables(conn).get("audit_log", set()):
        return found
    for row_id, text in conn.execute(
        "SELECT id, details_json FROM audit_log WHERE event_type = 'workflows_passed_to_principal' ORDER BY id"
    ):
        try:
            details = json.loads(text)
        except (TypeError, ValueError):
            continue
        if isinstance(details, dict) and details.get("person_id") == person.id:
            for key in ("owned", "recipient_only"):
                names = details.get(key)
                found[key] += len(names) if isinstance(names, list) else 0
            found["audit_rows"].append(row_id)
    return found


def holdings(conn: sqlite3.Connection, person: Person) -> Holdings:
    tables = _tables(conn)
    pid = person.id

    def ids(table: str, column: str, select: str = "id") -> list[Any]:
        # Both columns checked: SQLite reads an unknown quoted name as a string.
        if not {column, select} <= tables.get(table, set()):
            return []
        return [r[0] for r in conn.execute(f'SELECT "{select}" FROM "{table}" WHERE "{column}" = ?', (pid,))]  # noqa: S608

    return Holdings(
        sessions=ids("sessions", "caller_person_id", "session_id"),
        alerts=ids("alerts", "owner_person_id"),
        runs=ids("workflow_runs", "owner_person_id", "run_id"),
        uploads=[Path(f).name for f in ids("document_records", "uploaded_by", "filename") if f],
        decisions=ids("decision_instances", "approver_person_id"),
        roster_requests=ids("roster_requests", "resolved_person_id"),
        workflows=ids("dynamic_workflows", "owner_person_id", "name"),
        erp_files=[str(i) for i in ids("erp_files", "owner_person_id")],
    )


def _audit_where(person_text: Callable[[str], str], sessions: list[str]) -> list[tuple[str, tuple[Any, ...]]]:
    return [(person_text("?"), ())] + [
        (f"session_id IN ({','.join('?' * len(c))})", tuple(c)) for c in _chunks(sessions)
    ]


def audit_counts(conn: sqlite3.Connection, person: Person, held: Holdings) -> dict[str, int]:
    tables = _tables(conn)
    if "audit_log" not in tables:
        return {}
    _, person_text, _ = clearing()
    marks = ",".join("?" for _ in KEPT_EVENT_TYPES)
    words = 0
    for where, params in _audit_where(person_text, held.sessions):
        full = params if params else (person.id,) * 3
        words += conn.execute(
            f"SELECT COUNT(*) FROM audit_log WHERE event_type NOT IN ({marks}) AND ({where})"  # noqa: S608
            " AND (details_json IS NULL OR NOT json_valid(details_json)"
            "      OR json_extract(details_json, '$.text_cleared') IS NULL)",
            (*KEPT_EVENT_TYPES, *full),
        ).fetchone()[0]
    actors = 0
    for email in person.emails:
        where, params = _address_where(person, email)
        actors += conn.execute(f"SELECT COUNT(*) FROM audit_log WHERE {where}", params).fetchone()[0]  # noqa: S608
    counts = {"audit_rows_with_words": words, "audit_rows_with_address": actors}
    if person.shared_since:
        # Rows with an address someone else holds now, written since: theirs, kept.
        counts["shared_address_rows_kept"] = sum(
            conn.execute(
                "SELECT COUNT(*) FROM audit_log WHERE (lower(trim(actor)) = ? OR instr(lower(summary), ?) > 0)"
                " AND ts >= ?", (email, email, since),
            ).fetchone()[0]
            for email, since in person.shared_since.items()
        )
    return counts


def table_counts(conn: sqlite3.Connection, person: Person, held: Holdings) -> dict[str, int]:
    """Their rows, by table, and by ``table.column`` where only their number
    goes. ``held`` names the rows others hang off; for the read-back it is
    what they had before, so a row left behind by one already gone counts."""
    from openexecutive.cli import demo_reset

    tables = _tables(conn)
    counts: dict[str, int] = {}

    def add(name: str, count: int) -> None:
        counts[name] = counts.get(name, 0) + count

    for table, column in demo_reset.SESSION_STATE:
        add(table, _count_in(conn, tables, table, column, held.sessions))
    for table, column, which in HANGING:
        add(table, _count_in(conn, tables, table, column, getattr(held, which)))
    for own in own_columns():
        add(own.table, _count_column(conn, tables, own, person.id))
    add(CARDS.table, _count_cards(conn, tables, person.id, decided=False))
    add(f"{CARDS.table}.words", _count_cards(conn, tables, person.id, decided=True, with_words=True))
    for blanked in BLANKED:
        add(f"{blanked.table}.{blanked.name}", _count_column(conn, tables, blanked, person.id))
    add("scheduled_actions", _from_their_chats(conn, tables, person, held.sessions))
    for name, count in _by_handle(conn, tables, person, delete=False).items():
        add(name, count)
    add("workflow_schedules", _workflow_schedules(conn, tables, held.workflows, delete=False))
    add("alerts", _count_column(conn, tables, Column("alerts", "owner_person_id"), person.id))
    add("document_records", _count_column(conn, tables, Column("document_records", "uploaded_by"), person.id))
    add("sessions", _count_column(conn, tables, Column("sessions", "caller_person_id"), person.id))
    add("person_emails", _count_column(conn, tables, Column("person_emails", "person_id"), person.id))
    return {k: v for k, v in counts.items() if v}


def _from_their_chats(
    conn: sqlite3.Connection, tables: dict[str, set[str]], person: Person, sessions: list[str],
    *, delete: bool = False, others: bool = False,
) -> int:
    """What was scheduled or sent from their conversations: every open loop,
    and every other row that doesn't say someone else asked for it. With
    ``others``, the rows left out: counted, never deleted."""
    have = tables.get("scheduled_actions", set())
    if not {"originating_session_id", "kind"} <= have:
        return 0
    theirs = "kind = 'open_loop'"
    if "created_by_person_id" in have:
        theirs += f" OR created_by_person_id IS NULL OR created_by_person_id = {int(person.id)}"
    else:
        theirs += " OR 1"
    verb = "DELETE" if delete and not others else "SELECT COUNT(*)"
    total = 0
    for chunk in _chunks(sessions):
        cur = conn.execute(
            f"{verb} FROM scheduled_actions WHERE {'NOT' if others else ''} ({theirs})"  # noqa: S608
            f" AND originating_session_id IN ({','.join('?' * len(chunk))})",
            chunk,
        )
        total += cur.rowcount if verb == "DELETE" else cur.fetchone()[0]
    return total


def _by_handle(conn: sqlite3.Connection, tables: dict[str, set[str]], person: Person, *, delete: bool) -> dict[str, int]:
    """Rows that hold only their chat handle: the bot's list of Telegram
    chats, and the log of who was told to wait for an answer."""
    verb = "DELETE" if delete else "SELECT COUNT(*)"
    counts: dict[str, int] = {}

    def run(table: str, where: str, params: tuple[str, ...]) -> None:
        cur = conn.execute(f"{verb} FROM {table} WHERE {where}", params)  # noqa: S608
        counts[table] = counts.get(table, 0) + (cur.rowcount if delete else cur.fetchone()[0])

    if "telegram" in person.handles and "chat_id" in tables.get("telegram_chats", set()):
        run("telegram_chats", "chat_id = ?", (person.handles["telegram"],))
    if {"channel", "channel_ref"} <= tables.get("roster_ack_log", set()):
        for channel, handle in person.handles.items():
            run("roster_ack_log", "channel = ? AND channel_ref = ?", (channel, handle))
    return counts


def _workflow_schedules(conn: sqlite3.Connection, tables: dict[str, set[str]], names: list[str], *, delete: bool) -> int:
    """The scheduled runs of the workflows they made, which go too."""
    if not {"kind", "channel_ref"} <= tables.get("scheduled_actions", set()):
        return 0
    verb = "DELETE" if delete else "SELECT COUNT(*)"
    total = 0
    for chunk in _chunks(names):
        cur = conn.execute(
            f"{verb} FROM scheduled_actions WHERE kind = 'dynamic_workflow' AND channel_ref IN"  # noqa: S608
            f" ({','.join('?' * len(chunk))})",
            chunk,
        )
        total += cur.rowcount if delete else cur.fetchone()[0]
    return total


def _erp_file_folders(paths: Paths, file_ids: list[str]) -> list[Path]:
    """The folders of the ERP files kept for them. A store that is a link is
    refused, as the API refuses it: what it leads to isn't ours to delete."""
    root = paths.company / "erp_files"
    found = [root / i for i in file_ids if re.fullmatch(r"[0-9a-f]{32}", i)]
    found = [p for p in found if p.is_symlink() or p.exists()]
    if found and root.is_symlink():
        raise Refused("the ERP files folder is a link: it must be a real folder")
    return found


def _conversation_folders(paths: Paths, sessions: list[str]) -> list[Path]:
    root = paths.company / "conversation_files"
    return [
        root / hashlib.sha256(s.encode()).hexdigest()[:32]
        for s in sessions
        if (root / hashlib.sha256(s.encode()).hexdigest()[:32]).is_dir()
    ]


def _store(paths: Paths) -> Any:
    from openexecutive.knowledge.store import ChromaDBStore

    return ChromaDBStore(persist_directory=paths.chroma)


# An entry's id in a collection whose metadata has ``key`` equal to a value:
# read from the index's own SQLite file (its metadata segment, which a write
# updates before it returns), so no index client is opened.
_INDEX_IDS_SQL = (
    "SELECT DISTINCT e.embedding_id FROM embeddings e"
    " JOIN segments s ON s.id = e.segment_id AND s.scope = 'METADATA'"
    " JOIN collections c ON c.id = s.collection"
    " JOIN embedding_metadata m ON m.id = e.id"
    " WHERE c.name = ? AND m.key = ? AND {match}"
)


def _index_waiting(conn: sqlite3.Connection, tables: dict[str, set[str]], names: Iterable[str]) -> bool:
    """Whether the index's queue holds a write to one of these collections
    that its metadata segment hasn't applied yet. The index queues each write
    before it updates the segment, so a process stopped between the two
    leaves one, which a read of the segment alone would miss. Its client
    applies it on open; a report doesn't open the client."""
    if "embeddings_queue" not in tables:
        return False
    for name in names:
        row = conn.execute("SELECT id FROM collections WHERE name = ?", (name,)).fetchone()
        if row is None:
            continue
        done = conn.execute(
            "SELECT m.seq_id FROM max_seq_id m JOIN segments s ON s.id = m.segment_id"
            " WHERE s.collection = ? AND s.scope = 'METADATA'", (row[0],),
        ).fetchone() if "max_seq_id" in tables else None
        applied = done[0] if done is not None else 0
        if not isinstance(applied, int):
            return True  # a form this script can't read: treat as waiting
        waiting = conn.execute(
            "SELECT COUNT(*) FROM embeddings_queue WHERE topic LIKE ? AND seq_id > ?",
            (f"%/{row[0]}", applied),
        ).fetchone()[0]
        if waiting:
            return True
    return False


def _index_ids(paths: Paths, person: Person, held: Holdings, *, at_rest: bool) -> dict[str, list[str]]:
    """The search-index entries to remove, by collection: theirs by person id
    or document, and their uploads' chunks."""
    from openexecutive.knowledge.store import ChromaDBStore

    path = paths.chroma / "chroma.sqlite3"
    if not path.exists():
        return {}
    found: dict[str, set[str]] = {}
    conn = read_only(path, at_rest=at_rest)
    try:
        tables = _tables(conn)
        if not {"embeddings", "segments", "collections", "embedding_metadata"} <= set(tables):
            return {}
        if at_rest and _index_waiting(conn, tables, (
            ChromaDBStore.RESEARCH_COLLECTION, ChromaDBStore.COMPANY_COLLECTION, ChromaDBStore.RECORD_COLLECTION,
        )):
            raise Refused(
                "the search index has writes not yet applied (its queue): start the API and stop it again, "
                "which applies them, then run this again"
            )

        def add(collection: str, key: str, value: int | str) -> None:
            # As the index's own where: a whole number matches int_value, text string_value.
            match = "m.int_value = ?" if isinstance(value, int) else "m.string_value = ?"
            rows = conn.execute(_INDEX_IDS_SQL.format(match=match), (collection, key, value))
            found.setdefault(collection, set()).update(str(r[0]) for r in rows)

        add(ChromaDBStore.RESEARCH_COLLECTION, "owner_person_id", person.id)
        for artifact in held.artifact_ids:
            add(ChromaDBStore.RESEARCH_COLLECTION, "artifact_id", artifact)
        for name in held.uploads:
            add(ChromaDBStore.COMPANY_COLLECTION, "filename", name)
            add(ChromaDBStore.RECORD_COLLECTION, "filename", name)
    finally:
        conn.close()
    return {k: sorted(v) for k, v in found.items() if v}


def text_hits(path: Path, needles: list[str], *, at_rest: bool = False) -> dict[str, int]:
    """Rows, per table, of the SQLite file ``path`` whose text holds any of
    ``needles`` (case ignored). Counts only."""
    if not path.exists() or not needles:
        return {}
    conn = read_only(path, at_rest=at_rest)
    hits: dict[str, int] = {}
    try:
        for table, cols in _tables(conn).items():
            if table.startswith("sqlite_") or not cols:
                continue
            checks = " OR ".join(
                f'instr(lower(CAST("{c}" AS TEXT)), ?) > 0' for c in sorted(cols) for _ in needles
            )
            params = [n.lower() for _ in sorted(cols) for n in needles]
            try:
                count = conn.execute(f'SELECT COUNT(*) FROM "{table}" WHERE {checks}', params).fetchone()[0]  # noqa: S608
            except sqlite3.Error:
                continue
            if count:
                hits[table] = count
    finally:
        conn.close()
    return hits


def saved_copies(paths: Paths, needles: list[str]) -> dict[str, int]:
    """The saved copies of whole databases (``_client_slots/*/state.db``),
    which this script never changes: how many there are, how many have their
    address, name or handle, and how many couldn't be read. With no
    ``needles`` they are opened all the same, so one that can't be read still
    counts, but nothing is searched for (the run says so)."""
    counts = {"copies": 0, "with_their_text": 0, "unread": 0}
    for path in sorted((paths.company / "_client_slots").glob("*/state.db")):
        counts["copies"] += 1
        try:
            if needles:
                counts["with_their_text"] += bool(text_hits(path, needles, at_rest=True))
            else:
                conn = read_only(path, at_rest=True)
                try:
                    _tables(conn)
                finally:
                    conn.close()
        except (sqlite3.Error, Refused):
            counts["unread"] += 1
    return counts


def unlinked_sends(conn: sqlite3.Connection) -> int:
    """Messages sent to someone that don't say from which conversation, so
    nothing tells whose they were."""
    if "originating_session_id" not in _tables(conn).get("outbound_context", set()):
        return 0
    return int(conn.execute("SELECT COUNT(*) FROM outbound_context WHERE originating_session_id IS NULL").fetchone()[0])


# --------------------------------------------------------------------------- #
# The run
# --------------------------------------------------------------------------- #


def credential_files(person: Person, *, shared: bool = False) -> list[Path]:
    """The Act as me credential files under their addresses; with ``shared``,
    those under an address someone else holds now instead."""
    try:
        from openexecutive.delegation.gmail import credential_path
    except ImportError:  # An image from before Act as me has none.
        return []
    paths = {credential_path(e) for e in person.emails if (e in person.shared_since) == shared}
    return sorted(p for p in paths if p.is_file())


def unmatched_credential_files(conn: sqlite3.Connection) -> int:
    """How many Act as me credential files are under no address on the People
    list: one may be under an address this person's row no longer has."""
    try:
        from openexecutive.delegation.gmail import credential_path, credentials_dir
    except ImportError:
        return 0
    known = {credential_path(str(r[0])).name for r in conn.execute("SELECT email FROM people WHERE email IS NOT NULL")}
    if "person_emails" in _tables(conn):
        known |= {credential_path(str(r[0])).name for r in conn.execute("SELECT email FROM person_emails")}
    return sum(1 for p in credentials_dir().glob("*.json") if p.is_file() and p.name not in known)


def survey(paths: Paths, person_id: int, *, at_rest: bool) -> tuple[Person, Holdings, dict[str, Any]]:
    """What they have: counts, and the numbers of their decided cards.
    ``at_rest`` (a report): every file read as ``read_only`` opens it at
    rest, so none is touched."""
    if not paths.db.exists():
        raise Refused("there is no database there")
    conn = read_only(paths.db, at_rest=at_rest)
    try:
        person = load_person(conn, person_id)
        held = holdings(conn, person)
        report: dict[str, Any] = {
            "tables": table_counts(conn, person, held),
            "kept": kept_counts(conn, person, held),
            "decided_cards": decided_cards(conn, person.id),
            "mentions": mention_counts(conn, person),
            "unlinked_sends": unlinked_sends(conn),
            "passed_workflows": passed_workflows(conn, person),
            "audit": audit_counts(conn, person, held),
            "unmatched_credential_files": unmatched_credential_files(conn),
        }
    finally:
        conn.close()
    report["index"] = {k: len(v) for k, v in _index_ids(paths, person, held, at_rest=at_rest).items()}
    report["upload_files"] = sum(1 for n in held.uploads if (paths.company / "docs" / n).is_file())
    report["credential_files"] = len(credential_files(person))
    report["shared_address_credential_files"] = len(credential_files(person, shared=True))
    report["conversation_folders"] = len(_conversation_folders(paths, held.sessions))
    report["erp_file_folders"] = len(_erp_file_folders(paths, held.erp_files))
    report["saved_copies"] = saved_copies(paths, person.needles)
    report["text_hits_db"] = text_hits(paths.db, person.needles, at_rest=at_rest)
    report["text_hits_index"] = text_hits(paths.chroma / "chroma.sqlite3", person.needles, at_rest=at_rest)
    return person, held, report


def backup(paths: Paths, target: Path) -> None:
    # Only its owner may read it: it holds the person's data.
    target.mkdir(mode=0o700, parents=True, exist_ok=False)
    target.chmod(0o700)
    src = sqlite3.connect(str(paths.db))
    dst = sqlite3.connect(str(target / paths.db.name))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    if paths.chroma.is_dir():
        shutil.copytree(paths.chroma, target / paths.chroma.name)


def forget_peer_memory(paths: Paths, person: Person) -> dict[str, Any]:
    """What peer memory (Honcho) holds of them, found through their sessions."""
    from openexecutive.cli import demo_reset

    sessions = demo_reset.honcho_sessions([person.id], paths.db)
    try:
        from openexecutive.memory import honcho_client

        result = asyncio.run(honcho_client.forget_people([person.id], sessions))
        return {k: v for k, v in result.items() if isinstance(v, int | str) and k != "error"}
    except Exception as exc:  # noqa: BLE001 — reported, the rest goes on
        return {"status": type(exc).__name__}


def remove_index_and_files(paths: Paths, person: Person, held: Holdings) -> dict[str, Any]:
    """Their search-index entries, uploaded files, chats' attached files and
    kept ERP files.
    Done before any row goes, because the rows are how these are found: a
    run stopped here finds them all again (the index and files it already
    removed are simply not there)."""
    done: dict[str, Any] = {}
    store = _store(paths)
    removed: dict[str, int] = {}
    for collection, ids in _index_ids(paths, person, held, at_rest=False).items():
        col = store._client.get_collection(collection)
        for chunk in _chunks(ids):
            col.delete(ids=chunk)
        removed[collection] = len(ids)
    done["index_removed"] = removed
    files = 0
    for name in held.uploads:
        path = paths.company / "docs" / name
        if path.is_file():
            path.unlink()
            files += 1
    done["upload_files_deleted"] = files
    folders = _conversation_folders(paths, held.sessions)
    for folder in folders:
        shutil.rmtree(folder)
    done["conversation_folders_deleted"] = len(folders)
    kept_files = _erp_file_folders(paths, held.erp_files)
    for folder in kept_files:
        if folder.is_dir() and not folder.is_symlink():
            shutil.rmtree(folder)
        else:  # A link or a file in its place: removed, never followed.
            folder.unlink()
    done["erp_file_folders_deleted"] = len(kept_files)
    return done


def clear_and_delete_rows(paths: Paths, person: Person, held: Holdings) -> dict[str, Any]:
    """Their audit words and address, then their rows, in one transaction:
    a run stopped here leaves the database as it was."""
    from openexecutive.cli import demo_reset

    done: dict[str, Any] = {}
    redact, person_text, whose = clearing()
    done["clearing"] = whose
    conn = sqlite3.connect(str(paths.db), timeout=30.0)
    try:
        conn.execute("PRAGMA secure_delete=ON")
        tables = _tables(conn)
        if "audit_log" in tables:
            cleared = 0
            for where, params in _audit_where(person_text, held.sessions):
                cleared += redact(conn, where, params or (person.id,) * 3, why=WHY, reason=REASON)
            addressed = 0
            for email in person.emails:
                where, params = _address_where(person, email)
                rows = conn.execute(f"SELECT id, actor, summary FROM audit_log WHERE {where}", params).fetchall()  # noqa: S608
                for row_id, actor, summary in rows:
                    new_actor = f"person:{person.id}" if (actor or "").strip().lower() == email else actor
                    new_summary = re.sub(re.escape(email), f"person:{person.id}", summary or "", flags=re.IGNORECASE)
                    conn.execute(
                        "UPDATE audit_log SET actor = ?, summary = ? WHERE id = ?", (new_actor, new_summary, row_id)
                    )
                addressed += len(rows)
            done["audit_rows_cleared"] = cleared
            done["audit_rows_address_replaced"] = addressed
        deleted: dict[str, int] = {}
        if "turn_row_id" in tables.get("chat_review_replays", set()) and "chat_review_turns" in tables:
            turns = sorted({
                *_select_in(conn, "SELECT id FROM chat_review_turns WHERE person_id IN ({marks})", [person.id]),
                *_select_in(conn, "SELECT id FROM chat_review_turns WHERE session_id IN ({marks})", held.sessions),
            })
            deleted["chat_review_replays"] = _delete_in(conn, tables, "chat_review_replays", "turn_row_id", turns)

        def add(name: str, count: int) -> None:
            deleted[name] = deleted.get(name, 0) + count

        for table, column in demo_reset.SESSION_STATE:
            add(table, _delete_in(conn, tables, table, column, held.sessions))
        add("scheduled_actions", _from_their_chats(conn, tables, person, held.sessions, delete=True))
        for name, count in _by_handle(conn, tables, person, delete=True).items():
            add(name, count)
        add("workflow_schedules", _workflow_schedules(conn, tables, held.workflows, delete=True))
        for table, column, which in HANGING:
            add(table, _delete_in(conn, tables, table, column, getattr(held, which)))
        for own in own_columns():
            add(own.table, _delete_column(conn, tables, own, person.id))
        add(CARDS.table, _delete_undecided_cards(conn, tables, person.id))
        done["cards_cleared"] = _clear_decided_cards(conn, tables, person.id)
        add("alerts", _delete_in(conn, tables, "alerts", "id", held.alerts))
        add("document_records", _delete_column(conn, tables, Column("document_records", "uploaded_by"), person.id))
        add("sessions", _delete_in(conn, tables, "sessions", "session_id", held.sessions))
        emptied = {
            f"{c.table}.{c.name}": _blank_column(conn, tables, c, texts, person.id) for c, texts in BLANKED.items()
        }
        reworded = _reword(conn, tables, person.id)
        conn.commit()
        done["reworded"] = reworded
        done["deleted"] = {k: v for k, v in deleted.items() if v}
        done["emptied"] = {k: v for k, v in emptied.items() if v}
    finally:
        conn.close()
    return done


def archive_and_blank(paths: Paths, person: Person, cleared: int) -> dict[str, Any]:
    """Archive them (everything an archive does), then blank the People row,
    keeping its id. Safe to run again."""
    from openexecutive.people import store as people_store

    done: dict[str, Any] = {"archived": bool(people_store.archive_person(person.id, db_path=paths.db))}
    conn = sqlite3.connect(str(paths.db), timeout=30.0)
    try:
        conn.execute("PRAGMA secure_delete=ON")
        tables = _tables(conn)
        cols = tables.get("people", set())
        blank = [c for c in (
            "email", "slack_user_id", "telegram_chat_id", "discord_user_id", "directory_subject",
            "suspended_by", "last_channel", "on_leave_until",
        ) if c in cols]
        sets = ", ".join(["full_name = ?", "role = ''", *(f'"{c}" = NULL' for c in blank)])
        conn.execute(f"UPDATE people SET {sets} WHERE id = ?", (blank_name(person.id), person.id))  # noqa: S608
        if "person_emails" in tables:
            conn.execute("DELETE FROM person_emails WHERE person_id = ?", (person.id,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    try:
        from openexecutive.audit import log_event

        log_event(
            "audit_text_cleared",
            f"Cleared the words of {cleared} audit row(s) (person_removed)",
            actor="system",
            details={"reason": "person_removed", "count": cleared, "erasure": True},
            private=True,
        )
    except Exception as exc:  # noqa: BLE001 — the erasure stands; say so
        done["marker_row"] = type(exc).__name__
    return done


def remove_credential_files(person: Person) -> dict[str, Any]:
    """Delete their Act as me credential files. Here and not left to the
    archive, which does nothing for someone archived already, and leaves the
    credential folder alone when it is given a database. Raises when a file
    can't be deleted, so the run stops with their addresses still there."""
    files = credential_files(person)
    for path in files:
        path.unlink(missing_ok=True)
    return {"credential_files_deleted": len(files)}


def erase(paths: Paths, person: Person, held: Holdings) -> dict[str, Any]:
    """Every step, in an order a re-run can pick up from wherever one stopped:
    nothing that finds the rest is deleted before the rest is gone."""
    done: dict[str, Any] = remove_credential_files(person)
    done["peer_memory"] = forget_peer_memory(paths, person)
    done.update(remove_index_and_files(paths, person, held))
    done.update(clear_and_delete_rows(paths, person, held))
    done.update(archive_and_blank(paths, person, int(done.get("audit_rows_cleared", 0))))
    return done


def vacuum(paths: Paths) -> None:
    for path in (paths.db, paths.chroma / "chroma.sqlite3"):
        if path.exists():
            conn = sqlite3.connect(str(path), timeout=30.0)
            try:
                conn.execute("VACUUM")
            finally:
                conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--person-id", type=int, required=True)
    parser.add_argument("--apply", action="store_true", help="Erase. Without it, report only.")
    parser.add_argument(
        "--identity-user-removed", action="store_true",
        help="Their identity-provider user is deleted or disabled (required with --apply).",
    )
    parser.add_argument("--backup-dir", type=Path, help="A new folder for a copy from just before (required with --apply).")
    parser.add_argument(
        "--no-vacuum", action="store_true",
        help="Skip rewriting both files afterwards (done by default with --apply; the search index's "
        "deletes leave text in free pages until then).",
    )
    parser.add_argument(
        "--no-lock", action="store_true",
        help="Only where there is no file lock (not Linux): run without one. Stop the API first. On Linux the "
        "lock is always taken.",
    )
    args = parser.parse_args(argv)

    paths = Paths.from_settings()
    try:
        with reset_lock(paths, no_lock=args.no_lock):
            return run(args, paths)
    except Refused as exc:
        print(f"Refused: {exc}. Nothing was changed.")
        return 2


def run(args: argparse.Namespace, paths: Paths) -> int:
    """The run, under the reset lock. Refused before any change."""
    person, held, before = survey(paths, args.person_id, at_rest=not args.apply)
    # "already_blank" is for a program that reads this: after such a run,
    # exit 0 doesn't say that their name or address is gone.
    print(json.dumps(
        {"person_id": person.id, "already_blank": person.blanked, "before": before}, indent=2, sort_keys=True,
    ))
    passed = before["passed_workflows"]
    if passed["audit_rows"]:
        print(f"{passed['owned']} workflow(s) of theirs went to the account owner when they were archived, and stay, "
              f"as do {passed['recipient_only']} of other people's that sent them results. Audit row(s) "
              f"{', '.join(map(str, passed['audit_rows']))} name them: look at each workflow by hand, since its text "
              "can still name this person.")
    else:
        print("No audit row says that workflows of theirs went to the account owner. One can be missing, so this "
              "doesn't prove that none did.")
    half_way = [str(c["id"]) for c in before["decided_cards"] if c["status"] == "executing"]
    if half_way:
        print(f"Approval(s) stopped half way, by card number: {', '.join(half_way)}. --apply closes each as failed, and "
              "the oversight export then says it was not made. It may have been made all the same: look by hand, in "
              "the ERP, the sent mail or the calendar, while the card still has its words (before --apply), and write "
              "down what was found.")
    if person.blanked:
        print("Their People row was blank already, so their old name, address and handles can't be searched for: "
              "an empty text_hits proves nothing. Keep the output of the run that blanked it. If that run stopped "
              "part-way, search by hand for what it couldn't check.")
    if not args.apply:
        print("Report only: nothing was changed. Add --apply to erase.")
        return 0
    if not args.identity_user_removed or args.backup_dir is None:
        print("Refused: --apply needs --identity-user-removed and --backup-dir. Nothing was changed.")
        return 2
    if args.backup_dir.exists():
        print("Refused: --backup-dir must be a new folder. Nothing was changed.")
        return 2
    backup(paths, args.backup_dir)
    try:
        done = erase(paths, person, held)
        if not args.no_vacuum:
            vacuum(paths)
            done["vacuumed"] = True
    except Exception as exc:  # noqa: BLE001 — named by type only: no text of theirs
        print(f"Stopped part-way ({type(exc).__name__}). Run the same command again with a new --backup-dir: "
              "it picks up what is left.")
        return 3
    conn = sqlite3.connect(str(paths.db))
    try:
        after_tables = table_counts(conn, person, held)
        kept = kept_counts(conn, person, held)
        mentions = mention_counts(conn, person)
        unlinked = unlinked_sends(conn)
        after_audit = audit_counts(conn, person, held)
        unmatched = unmatched_credential_files(conn)
    finally:
        conn.close()
    kept_shared = after_audit.pop("shared_address_rows_kept", 0)
    copies = saved_copies(paths, person.needles)
    after = {
        "tables": after_tables,
        "saved_copies": {k: v for k, v in copies.items() if v and k != "copies"},
        "audit": {k: v for k, v in after_audit.items() if v},
        "index": {k: len(v) for k, v in _index_ids(paths, person, held, at_rest=False).items()},
        "conversation_folders": len(_conversation_folders(paths, held.sessions)),
        "erp_file_folders": len(_erp_file_folders(paths, held.erp_files)),
        "upload_files": sum(1 for n in held.uploads if (paths.company / "docs" / n).is_file()),
        "credential_files": len(credential_files(person)),
        "text_hits_db": text_hits(paths.db, person.needles),
        "text_hits_index": text_hits(paths.chroma / "chroma.sqlite3", person.needles),
    }
    print(json.dumps(
        {
            "done": done, "after": after, "kept": kept, "mentions": mentions, "saved_copies": copies["copies"],
            "unlinked_sends": unlinked, "shared_address_rows_kept": kept_shared,
        },
        indent=2, sort_keys=True,
    ))
    reasons: dict[str, Column] = {f"{c.table}.{c.name}": c for c in KEPT}
    for name, column in reasons.items():
        count, why = kept.get(name), KEPT[column]
        if count:
            print(f"Kept: {count} row(s) with their number in {column.table}.{column.name} ({why}).")
    for name, why in KEPT_FROM_CHATS.items():
        if kept.get(name):
            print(f"Kept: {kept[name]} row(s) by {name} ({why}).")
    if kept:
        print("Look at each kept column by hand, and write down what was decided.")
    if mentions:
        print("'mentions' counts the rows that still say person:<id>, or have their number in a stored list, "
              "which leads to the blank People row. "
              "In the audit log that is who did it, and stays. Look at any other by hand.")
    if unlinked:
        print(f"{unlinked} message(s) sent to someone don't say from which conversation: nothing tells whether "
              "any was this person's. Look at outbound_context by hand.")
    if copies["copies"]:
        print(f"{copies['copies']} saved client database(s) are in _client_slots, and were not changed. " + (
            "They were NOT searched: there is no address, name or handle to search for. Check them by hand, with "
            "the counts of the run that blanked the People row if there was one. One counted in 'after' couldn't "
            "be read."
            if not person.needles
            else "They were searched only for the address or handle the People row has now, not the old ones: one "
            "that is counted in 'after' has it, or couldn't be read. Check the others by hand."
            if person.blanked
            else "They were searched for the address, name and handles: one that is counted in 'after' has them, or "
            "couldn't be read."
        ))
    if kept_shared:
        print(f"{kept_shared} audit row(s) carry an address someone else on the People list holds now, written "
              "since their row was made: theirs, so kept as they are. Decide by hand if any is this person's.")
    kept_files = len(credential_files(person, shared=True))
    if kept_files:
        print(f"{kept_files} Act as me credential file(s) are under an address someone else on the People list holds "
              "now, so kept. Decide by hand whose mailbox sign-in each is.")
    if unmatched:
        print(f"{unmatched} Act as me credential file(s) are under no address on the People list. Check by hand "
              "whether one is under another address of this person's.")
    print("Delete the backup folder once this run is checked, and before the next backup of the data volume.")
    left = any(after[k] for k in after)
    stay = [
        *(["the workflows counted above that went to the account owner or sent them results"]
          if passed["owned"] or passed["recipient_only"] else []),
        *(["the rows listed as kept"] if kept else []),
    ]
    but = f", except {' and '.join(stay)}" if stay else ""
    print(
        "Something is left: see 'after'. A text hit can be someone else's row that mentions them "
        "(a chat, a document): look at those tables by hand."
        if left
        else f"Nothing found by their number is left{but}. Their old name, address and handles were not searched for."
        if person.blanked
        else f"Nothing of theirs is left in the database or the index{but}."
    )
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main())
