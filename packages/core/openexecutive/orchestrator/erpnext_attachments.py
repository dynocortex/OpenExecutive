"""A document attached to an ERPNext record, read as evidence in a person's
own conversation.

oe_connector's ``read_attachment`` lists a record's attachments, or returns
one attachment's text per page and its tables (text PDFs only: an image gives
none). It was the invoice-capture job's alone; with ``ERPNEXT_ATTACHMENT_READS``
on, a person may read it too, on their own turn only
(``erpnext_caller.evidence_turn``), from the DocTypes oe_connector lists for
people (``EVIDENCE_DOCTYPES``; never a Purchase Invoice, which stays the
job's). The contract both repos test is
``tests/fixtures/erpnext/read_attachment_evidence_vector.json``.

What bounds it here, in plain code:

- **Which turns** (``erpnext_caller.evidence_turn``): the principal or a
  verified teammate, signed as a ``user``, in a conversation private to them;
  never by email, on ERPNext's panel, a host page's turn, another AI app's, a
  demo person's, a queued or unattended run, or under a code marker. The
  gateway refuses it anywhere else, pointing to the app's own Conversations
  (``not_here``), and signs the call with ``purpose: "evidence"``; ``mint``
  checks the route markers again before it signs.
- **Never from a script**: a ``run_script`` program gets ERPNext's results
  as raw JSON, unlabelled, so the gateway refuses it inside one.
- **Caps**: ``MAX_FILE_READS`` file reads a turn, each slot taken before the
  gateway's first await (``take_read_slot``); listings aren't counted. The
  result is held to the contract's own caps (``shape_result``):
  ``MAX_CHARS`` characters of text and tables, ``MAX_ATTACHMENTS`` files,
  and none of ``NEVER_KEYS``.
- **Labelled and held**: the chat loop wraps it as
  ``<untrusted_content source="erpnext_attachment">`` (``WRAP_SOURCE``) and
  ``outside_content`` counts it as its own source (``ERPNEXT_FILE``): checked
  before the model sees it, it holds the turn at Careful and Balanced, keeps
  the draft card and scripts shut, and also holds direct messages and invites.
- **Not kept**: its input and result are on the audit's sensitive list and
  the process log shows ``<private>``; each read writes one row of its own,
  the reader's (``audit_read``): the DocType, the record, the file's id,
  pages and characters read, ``no_text`` and whether the check flagged it,
  never the text or the file's name.
- **Not a figure source**: the answer check takes figures from
  ``list_records``, ``get_record`` and ``run_report`` only.
"""
from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from typing import Any

from openexecutive.orchestrator.erpnext_caller import EVIDENCE_TOOL

logger = logging.getLogger(__name__)

# The contract's caps and words (the vector), kept in step with oe_connector.
EVIDENCE_DOCTYPES: tuple[str, ...] = ("Delivery Note", "Purchase Order", "Purchase Receipt", "Sales Order")
ARGUMENT_KEYS = frozenset({"doctype", "name", "file"})
REQUIRED_KEYS = frozenset({"doctype", "name"})
MAX_ATTACHMENTS = 20
MAX_CHARS = 15_000
# Keys oe_connector never returns to a person: invoice fields, the file's
# URL, and who added it. Dropped here too, should one ever arrive.
NEVER_KEYS = frozenset({"fields", "file_url", "owner", "attached_by"})
# File reads a turn, as for the person's own mail attachments.
MAX_FILE_READS = 5
# The label the chat loop gives the result (content_trust.wrap_untrusted).
WRAP_SOURCE = "erpnext_attachment"
# Its kind in the reader's own audit row.
AUDIT_KIND = "attachment_read"

# Set only by the eval runner (evals.attachment_stub) around one scenario's
# turn: a stand-in for the tool, answering from that scenario's documents.
# It stands in for the switch and the key in ``evidence_turn`` and reaches
# no ERPNext; nothing in the product sets it.
eval_attachments: ContextVar[Any] = ContextVar("erpnext_eval_attachments", default=None)


def is_evidence_tool(name: object) -> bool:
    """Whether a gateway tool name is ``erpnext__read_attachment``."""
    return isinstance(name, str) and name.strip().lower().replace("-", "_") == EVIDENCE_TOOL


def arguments_refusal(arguments: object) -> str | None:
    """Why a person's call doesn't fit the contract's arguments, or None:
    ``doctype`` and ``name`` (strings), an optional ``file`` (a string), and
    nothing else; a DocType from ``EVIDENCE_DOCTYPES``. Words the model reads."""
    if not isinstance(arguments, dict):
        return "Its arguments are an object: doctype, name and, to read one, file."
    keys = set(arguments)
    if not keys >= REQUIRED_KEYS or not keys <= ARGUMENT_KEYS:
        return "It takes doctype and name, and file to read one attachment; nothing else."
    if not all(isinstance(arguments[k], str) and arguments[k].strip() for k in keys):
        return "doctype, name and file are each a non-empty string."
    if arguments["doctype"] not in EVIDENCE_DOCTYPES:
        return f"Attachments are read only from: {', '.join(EVIDENCE_DOCTYPES)}."
    return None


def not_here(session: Any) -> tuple[str, str]:
    """The reason code and the words for a turn that may not read a record's
    attachment: inside a script, on a host page's turn (naming no system),
    or anywhere else that isn't a person's own private conversation."""
    from openexecutive.orchestrator import erpnext_caller
    from openexecutive.orchestrator.schedule_tools import host_turn

    if erpnext_caller.in_script_call():
        return "evidence-in-script", (
            "a record's attachment is never read from a script, which gets its text unlabelled. "
            "Call it directly instead. Do not retry it from the script."
        )
    if host_turn(session) or erpnext_caller.route_turn_kind() == erpnext_caller.ROUTE_HOST:
        from openexecutive.utils.product_name import product_name

        return "evidence-host-turn", (
            "attached documents can't be read in this chat. Say so in a sentence, without naming "
            f"systems, and suggest asking in their own conversation in {product_name()} itself. Do not retry."
        )
    return "evidence-not-own-turn", (
        "documents attached to the ERP's records are read only in a person's own private "
        "conversation in Conversations, never here. Say so in a sentence, and suggest asking there. "
        "Do not retry."
    )


def take_read_slot(arguments: dict[str, Any]) -> bool:
    """Take one of the turn's ``MAX_FILE_READS`` file reads for this call,
    or say none is left. A listing (no ``file``) takes none. Synchronous, so
    the gateway takes it before its first await: calls in one round can't
    all pass on the same count. No turn bound: none (fails closed)."""
    if not arguments.get("file"):
        return True
    from openexecutive.orchestrator import outside_content

    state = outside_content.current()
    if state is None or state.attachment_reads >= MAX_FILE_READS:
        return False
    state.attachment_reads += 1
    return True


CAP_REFUSAL = (
    f"this turn has read {MAX_FILE_READS} attachments already, the most a turn reads. Say what you "
    "found, and that the person can ask again for the rest. Do not retry."
)


def _without_never_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_never_keys(v) for k, v in value.items() if k not in NEVER_KEYS}
    if isinstance(value, list):
        return [_without_never_keys(v) for v in value]
    return value


def _cap_text(body: dict[str, Any]) -> None:
    """Hold the read's text and tables to ``MAX_CHARS`` in all, in that
    order, marking ``truncated`` when anything was cut."""
    left = MAX_CHARS
    cut = False
    pages: list[Any] = []
    for page in body.get("text") or []:
        if not isinstance(page, dict) or not isinstance(page.get("text"), str):
            continue
        text = page["text"]
        if left <= 0:
            cut = True
            break
        if len(text) > left:
            text, cut = text[:left], True
        left -= len(text)
        pages.append({**page, "text": text})
    if "text" in body:
        body["text"] = pages
    tables: list[Any] = []
    for table in body.get("tables") or []:
        if not isinstance(table, dict) or not isinstance(table.get("rows"), list):
            continue
        rows: list[Any] = []
        for row in table["rows"]:
            size = len(json.dumps(row, ensure_ascii=False))
            if size > left:
                cut = True
                break
            left -= size
            rows.append(row)
        if rows:
            tables.append({**table, "rows": rows})
        if cut:
            break
    if "tables" in body:
        body["tables"] = tables
    if cut:
        body["truncated"] = True


def shape_result(text: str) -> str:
    """A ``read_attachment`` result as the model may see it: none of
    ``NEVER_KEYS`` at any depth, at most ``MAX_ATTACHMENTS`` files listed,
    and at most ``MAX_CHARS`` characters of text and tables. A result that
    isn't a JSON object (a refusal, an error) comes back as it came."""
    try:
        body = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return text
    if not isinstance(body, dict):
        return text
    shaped = _without_never_keys(body)
    if isinstance(shaped.get("attachments"), list) and len(shaped["attachments"]) > MAX_ATTACHMENTS:
        shaped["attachments"] = shaped["attachments"][:MAX_ATTACHMENTS]
    if "text" in shaped or "tables" in shaped:
        _cap_text(shaped)
    return json.dumps(shaped, ensure_ascii=False)


def read_summary(arguments: Any, result: object) -> dict[str, Any]:
    """What the reader's own audit row keeps of one call: the DocType, the
    record's name, the file's id (or how many a listing named), the pages and
    characters read, ``no_text``, and whether it came back. Never the text,
    a table or the file's name. ``result`` is the gateway's (shaped) text."""
    args = arguments if isinstance(arguments, dict) else {}
    summary: dict[str, Any] = {
        "doctype": str(args.get("doctype") or "")[:140],
        "record": str(args.get("name") or "")[:140],
    }
    if args.get("file"):
        summary["file"] = str(args["file"])[:140]
    try:
        body = json.loads(result) if isinstance(result, str) else None
    except (TypeError, ValueError, RecursionError):
        body = None
    if not isinstance(body, dict) or "error" in body:
        summary["ok"] = False
        summary["refused"] = True
        return summary
    summary["ok"] = True
    if isinstance(body.get("attachments"), list):
        summary["listed"] = len(body["attachments"])
        return summary
    raw_pages = body.get("text")
    pages: list[Any] = raw_pages if isinstance(raw_pages, list) else []
    summary["pages"] = len(pages)
    summary["chars"] = sum(len(p["text"]) for p in pages if isinstance(p, dict) and isinstance(p.get("text"), str))
    summary["no_text"] = body.get("no_text") is True
    summary["truncated"] = body.get("truncated") is True
    return summary


def audit_read(session: Any, arguments: Any, result: object, *, flagged: bool) -> None:
    """One audit row for one call, the reader's own (``private_to_person``;
    for the principal, private to them). The principal reads a teammate's as
    actions only (``api.routes.audit._redact``): that an attachment was read,
    when, in whose conversation and whether it was refused. Its summary keeps
    ``mcp:erpnext__`` so the conversation counts as having read ERPNext
    (``audit.erpnext_reads``). Never raises."""
    try:
        from openexecutive.audit import log_event

        summary = read_summary(arguments, result)
        what = (
            "refused" if summary.get("refused")
            else "listed a record's attachments" if "listed" in summary
            else "read a record's attachment"
        )
        speaker = getattr(session, "caller_person_id", None)
        log_event(
            "tool_invocation",
            f"mcp:{EVIDENCE_TOOL} {what}",
            actor="executive",
            details={"tool": EVIDENCE_TOOL, "kind": AUDIT_KIND, "flagged": bool(flagged), **summary},
            private=True,
            private_to_person=speaker if isinstance(speaker, int) and not isinstance(speaker, bool) else None,
        )
    except Exception:
        logger.warning("erpnext_attachments: couldn't write the read's audit row", exc_info=True)
