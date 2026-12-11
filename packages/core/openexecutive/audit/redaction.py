"""Redaction helpers for audit-log entries that record tool inputs/outputs.

Tool inputs and outputs can contain secrets (OAuth tokens, auth codes,
session cookies) or PII (raw email bodies, calendar attendees, drive file
contents). Persisting them verbatim into the audit table would turn the
audit log itself into a leak vector. These helpers keep the audit trail
useful — "the Executive called gmail.send" — without copying payloads.
"""
from __future__ import annotations

import re
from typing import Any

_INPUT_LEN = 140
_RESULT_LEN = 300

# How much of an exception we keep when recording a failure in an audit
# `details.error`. Long enough to name the failure, short enough to keep an
# audit row scannable. Shared so the orchestrator, the chat tools and the
# inbound adapters cannot drift to three different lengths (they had).
# Note this is the AUDIT cap: what the model is handed for a crashed tool is
# the exception's type only, never its message — see
# `orchestrator.executive._tool_error_result`.
ERROR_DETAIL_LEN = 300

# Tool names whose input AND output are never logged verbatim. Their result
# preview is replaced with "<redacted>". Match is substring, case-insensitive,
# so both `authenticate` and `mcp_plugin_productivity_slack__authenticate`
# match the same rule.
_SENSITIVE_SUBSTRINGS = (
    "authenticate",
    "complete_authentication",
    "oauth",
    "credential",
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    # Email/chat content tools — bodies are too long and may contain PII.
    "get_gmail_message_content",
    # The rest of Gmail's readers: a thread, a batch, a search listing
    # (subjects and senders) and an attachment.
    "gmail_thread",
    "gmail_threads",
    "gmail_messages_content",
    "search_gmail_messages",
    "gmail_attachment",
    "read_file_content",
    "download_file_content",
    "get_thread",
    "search_threads",
    "get_event",
    # Microsoft 365 (ms-365-mcp-server) mail/calendar readers — hyphenated
    # names, so the underscore entries above do not match them. Graph list/get
    # responses carry full bodies, attendee lists and inline attachment bytes.
    # Substrings on purpose: "mail-message" covers get-/list-mail-messages/
    # update-/…, "folder-messages" the folder-scoped listing (its name has no
    # "mail-message" run), "calendar-event" the get/list/specific variants.
    "mail-message",
    "folder-messages",
    "mail-attachment",
    "download-bytes",
    "calendar-event",
    "calendar-view",
    "get-schedule",
    "find-meeting-times",
    # Roster tools: on the principal's turn they carry the principal's
    # contacts (names, kind, addresses), which are private to the principal,
    # and the audit log is readable by every signed-in user. Redacted for
    # every call, team or contact, so the redaction itself says nothing; the
    # tools write their own name-free rows (people_tools._audit).
    "list_people",
    "upsert_person",
    # Act as me: ghostwrite_email carries what someone asked to say in their
    # own name and returns their draft. The turn's rows are private anyway
    # (delegation.settings.turn_touched_delegate_mail); this keeps the text
    # out of them too — the tool writes its own metadata-only row.
    "ghostwrite",
    # Act as me: search_my_email, read_my_email, read_my_email_attachment and
    # my_email_awaiting_reply return the speaker's own mail; my_calendar
    # their own calendar.
    "my_email",
    "my_calendar",
    # my_dealings_with: their own mail and meetings with one customer or
    # supplier (orchestrator.party_story).
    "my_dealings",
    # Always in the loop: recall_history returns the speaker's own notes,
    # private to them.
    "recall_history",
    # search_past_chats returns the speaker's own earlier chats.
    "search_past_chats",
    # documents_about returns documents only people who may read their ERP
    # record see; it writes its own name-only row (record_doc_tools).
    "documents_about",
    # erp_file names the ERP data asked for, and its label the ERP's text
    # about the file; the store writes its own rows (orchestrator.erp_files).
    "erp_file",
    # A document attached to an ERPNext record (erpnext__read_attachment), an
    # outsider's text read in the reader's own conversation: none of it is
    # kept. The read writes its own row, without the text
    # (orchestrator.erpnext_attachments.audit_read).
    "read_attachment",
    # A customer's or supplier's story from the ERP (erpnext__party_activity,
    # orchestrator.party_story): its arguments name the party and its result
    # is one party's dealings, read in the asker's own conversation.
    "party_activity",
)

# Keys inside a tool_input dict whose values are stripped before being
# stringified. The key itself stays so the audit row shows that, e.g., a
# password was set, just not what it was.
_SENSITIVE_KEYS = re.compile(
    r"(token|secret|password|api[_-]?key|credential|authorization|cookie|access[_-]?token)",
    re.IGNORECASE,
)


def _is_sensitive_tool(name: str) -> bool:
    """Whether ``name`` is on the sensitive list, spelled as the gateway
    reads it (``mcp_gateway._normalize_tool_name``: lowercase, ``-`` as
    ``_``), the list's entries too, so ``erpnext__read-attachment`` is as
    sensitive as ``erpnext__read_attachment``. Done here, without importing
    the gateway, so an audit write never depends on it."""
    normalized = _normalized(str(name))
    return any(_normalized(s) in normalized for s in _SENSITIVE_SUBSTRINGS)


def _normalized(name: str) -> str:
    """The gateway's spelling of a tool name (``_normalize_tool_name``):
    trimmed, lowercase, ``-`` as ``_``."""
    return name.strip().lower().replace("-", "_")


def _scrub_input(value: Any) -> Any:
    """Walk a nested input value, replacing sensitive-keyed values with <redacted>."""
    if isinstance(value, dict):
        return {
            k: ("<redacted>" if _SENSITIVE_KEYS.search(k) else _scrub_input(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_input(v) for v in value]
    return value


def audit_tool_input(tool_name: str, tool_input: Any) -> str:
    """Render a tool input for an audit row's `summary` line."""
    if _is_sensitive_tool(tool_name):
        return "<redacted: sensitive tool>"
    scrubbed = _scrub_input(tool_input)
    s = str(scrubbed)
    return s[:_INPUT_LEN]


def audit_tool_result(tool_name: str, result: Any) -> str:
    """Render a tool result preview for an audit row's `details_json`."""
    if _is_sensitive_tool(tool_name):
        return "<redacted: sensitive tool>"
    s = str(result)
    return s[:_RESULT_LEN]


def audit_tool_input_full(tool_name: str, tool_input: Any) -> Any:
    """Un-truncated tool input for the drill-down `full_json` payload.

    Returns the scrubbed input value (keys like `password` still replaced
    with `<redacted>`) for non-sensitive tools, or the redaction marker
    string for tools whose payload is never safe to persist verbatim.
    """
    if _is_sensitive_tool(tool_name):
        return "<redacted: sensitive tool>"
    return _scrub_input(tool_input)


def audit_tool_result_full(tool_name: str, result: Any) -> Any:
    """Un-truncated tool result for the drill-down `full_json` payload.

    Scrubs sensitive keys even for non-sensitive tools: a tool not on the
    sensitive list can still echo back an `access_token`, `password`, or
    `api_key` in its response (auth flows, profile endpoints), and
    persisting that verbatim would turn the audit log into a credential
    dump on its own.
    """
    if _is_sensitive_tool(tool_name):
        return "<redacted: sensitive tool>"
    return _scrub_input(result)
