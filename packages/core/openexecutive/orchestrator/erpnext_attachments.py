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
  result is rebuilt from the contract's own shapes and caps, failing closed
  (``shape_result``): the listing's or the read's keys only (never one of
  ``NEVER_KEYS``), ``MAX_CHARS`` characters of text and tables,
  ``MAX_ATTACHMENTS`` files, names on one line of ``MAX_LABEL_CHARS``,
  ``MAX_NOTES`` notes, or one of oe_connector's refusals; anything else
  reaches the model only as ``UNREADABLE_RESULT``.
- **Labelled and held**: the chat loop wraps it as
  ``<untrusted_content source="erpnext_attachment">`` (``WRAP_SOURCE``) and
  ``outside_content`` counts it as its own source (``ERPNEXT_FILE``): checked
  before the model sees it, it holds the turn at Careful and Balanced, keeps
  the draft card and scripts shut, and also holds direct messages and invites.
- **Not kept**: its input and result are on the audit's sensitive list and
  the process log shows ``<private>``; each read writes one row of its own,
  the reader's (``audit_read``): the DocType, the record and the file's id,
  each only in the contract's shape (never a sentence the model chose),
  pages and characters read, ``no_text`` and whether the check flagged it,
  never the text or the file's name.
- **Not a figure source**: the answer check takes figures from
  ``list_records``, ``get_record`` and ``run_report`` only.
"""
from __future__ import annotations

import json
import logging
import re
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


# What the model reads in place of anything that isn't the contract's
# listing, read or refusal: never the ERP's text raw.
UNREADABLE_RESULT = "The ERP's answer for this attachment couldn't be read."
# A file's name, a record's, a company's or a date: one line, at most this long.
MAX_LABEL_CHARS = 140
# The contract's notes: at most this many, each at most this long.
MAX_NOTES = 3
MAX_NOTE_CHARS = 300
# A refusal's words: at most this long, one line (the vector's refusals).
MAX_REFUSAL_CHARS = 600
# The keys the contract's results carry (the vector's listing and read), at
# each level; any other key is dropped.
LISTING_KEYS = frozenset({"doctype", "name", "company", "attachments", "notes"})
LISTED_FILE_KEYS = frozenset({"file", "file_name", "size", "private", "added_on"})
READ_KEYS = frozenset({"doctype", "name", "company", "file", "text", "tables", "no_text", "truncated", "notes"})
READ_FILE_KEYS = frozenset({"file", "file_name", "kind", "size", "pages", "added_on"})
KINDS = frozenset({"pdf", "png", "jpeg"})
# oe_connector's refusal words (the vector's ``refusals``), each ``{...}``
# filled as plain text on one line.
REFUSAL_WORDS: tuple[str, ...] = (
    "Reading attachments is turned off on this site; an ERPNext operator turns it on with "
    "oe_connector_read_attachment: 1.",
    "No one reads attachments in a conversation on this site; an ERPNext operator lists the "
    "DocTypes in oe_connector_evidence_doctypes.",
    "Attachments are read only from: {listed}.",
    "name is required, e.g. 'ACC-PINV-2026-00012'",
    "{doctype} '{name}' was not found, or this ERPNext user cannot read it",
    "No readable attachment '{file}' on {doctype} '{name}'. Call without `file` to list them.",
    "'{file_name}' is larger than the {mb} MB this tool reads.",
    "'{file_name}' isn't a PDF, PNG or JPEG file, so it isn't read.",
    "'{file_name}' has {pages} pages, more than this tool reads.",
    "'{file_name}' couldn't be read ({why}).",
    "read_attachment reads a document attached to an ERPNext record only in a person's own private "
    "conversation in OpenExecutive, never on the panel or in a shared one.",
    "read_attachment reads a document attached to an ERPNext record: it needs per-person access "
    "(oe_connector_caller_public_keys), in a person's own private conversation or the "
    "invoice-capture job's run.",
)
_REFUSALS = tuple(
    re.compile("".join(
        r"[^\r\n]{1,140}" if part.startswith("{") else re.escape(part)
        for part in re.split(r"(\{[a-z_]+\})", words) if part
    ))
    for words in REFUSAL_WORDS
)
# How an MCP server prefixes a tool's error text (mcp_gateway._ERROR_TEXT_PREFIXES).
_ERROR_PREFIX = re.compile(r"^(?:Error (?:executing|calling) tool [A-Za-z0-9_.-]{1,80}: ?|Error: ?|Tool error: ?)")
# The ERP's names for a record (a naming series such as MAT-DN-2026-00001,
# no spaces, so no sentence fits) and a file's id (e.g. abc123def4), as an
# audit row may keep them.
RECORD_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,139}")
FILE_ID = re.compile(r"[0-9a-fA-F]{6,40}")


class _Unshaped(ValueError):
    """A result that isn't the contract's."""


def _label(value: Any, *, empty: bool = False) -> str:
    """A one-line string of at most ``MAX_LABEL_CHARS``: whitespace runs and
    control characters become one space."""
    if not isinstance(value, str):
        raise _Unshaped("not a string")
    line = " ".join("".join(c if c.isprintable() else " " for c in value).split())[:MAX_LABEL_CHARS]
    if not line and not empty:
        raise _Unshaped("empty")
    return line


def _count(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise _Unshaped("not a count")
    return value


def _flag(value: Any) -> bool:
    if not isinstance(value, bool):
        raise _Unshaped("not a flag")
    return value


def _notes(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(n, str) for n in value):
        raise _Unshaped("notes")
    return [" ".join(n.split())[:MAX_NOTE_CHARS] for n in value[:MAX_NOTES]]


def _record_head(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "doctype": _label(body["doctype"]),
        "name": _label(body["name"]),
        **({"company": _label(body["company"], empty=True)} if "company" in body else {}),
    }


def _listed_file(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict) or not isinstance(item.get("file"), str):
        raise _Unshaped("attachment")
    shaped: dict[str, Any] = {"file": _label(item["file"])}
    if "file_name" in item:
        shaped["file_name"] = _label(item["file_name"])
    if "size" in item:
        shaped["size"] = _count(item["size"])
    if "private" in item:
        shaped["private"] = _flag(item["private"])
    if "added_on" in item:
        shaped["added_on"] = _label(item["added_on"])
    return shaped


def _shape_listing(body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body["attachments"], list):
        raise _Unshaped("attachments")
    shaped = _record_head(body)
    shaped["attachments"] = [_listed_file(a) for a in body["attachments"][:MAX_ATTACHMENTS]]
    if "notes" in body:
        shaped["notes"] = _notes(body["notes"])
    return shaped


def _read_file(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict) or not isinstance(item.get("file"), str):
        raise _Unshaped("file")
    shaped: dict[str, Any] = {"file": _label(item["file"])}
    if "file_name" in item:
        shaped["file_name"] = _label(item["file_name"])
    if "kind" in item:
        if item["kind"] not in KINDS:
            raise _Unshaped("kind")
        shaped["kind"] = item["kind"]
    for key in ("size", "pages"):
        if key in item:
            shaped[key] = _count(item[key])
    if "added_on" in item:
        shaped["added_on"] = _label(item["added_on"])
    return shaped


def _cell(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise _Unshaped("cell")


def _shape_read(body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body["text"], list) or not isinstance(body["tables"], list):
        raise _Unshaped("text or tables")
    shaped = _record_head(body)
    shaped["file"] = _read_file(body["file"])
    pages: list[dict[str, Any]] = []
    for page in body["text"]:
        if not isinstance(page, dict) or not isinstance(page.get("text"), str):
            raise _Unshaped("page")
        pages.append({"page": _count(page.get("page")), "text": page["text"]})
    tables: list[dict[str, Any]] = []
    for table in body["tables"]:
        if not isinstance(table, dict) or not isinstance(table.get("rows"), list):
            raise _Unshaped("table")
        rows = []
        for row in table["rows"]:
            if not isinstance(row, list):
                raise _Unshaped("row")
            rows.append([_cell(c) for c in row])
        tables.append({"page": _count(table.get("page")), "rows": rows})
    shaped["text"], shaped["tables"] = pages, tables
    for key in ("no_text", "truncated"):
        if key in body:
            shaped[key] = _flag(body[key])
    if "notes" in body:
        shaped["notes"] = _notes(body["notes"])
    return shaped


def _cap_text(body: dict[str, Any]) -> None:
    """Hold the read's text and tables to ``MAX_CHARS`` in all, in that
    order, marking ``truncated`` when anything was cut."""
    left = MAX_CHARS
    cut = False
    pages: list[Any] = []
    for page in body.get("text") or []:
        text = page["text"]
        if left <= 0:
            cut = True
            break
        if len(text) > left:
            text, cut = text[:left], True
        left -= len(text)
        pages.append({**page, "text": text})
    body["text"] = pages
    tables: list[Any] = []
    for table in body.get("tables") or []:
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
    body["tables"] = tables
    if cut:
        body["truncated"] = True


def _refusal_words(text: str, body: Any) -> str | None:
    """oe_connector's refusal, as one of the contract's words, or None."""
    if isinstance(body, dict) and set(body) == {"error"} and isinstance(body["error"], str):
        words = body["error"]
    elif body is None:
        words = text
    else:
        return None
    words = _ERROR_PREFIX.sub("", words.strip(), count=1).strip()
    if len(words) > MAX_REFUSAL_CHARS or not any(r.fullmatch(words) for r in _REFUSALS):
        return None
    return words


def shape_result(text: str) -> str:
    """A ``read_attachment`` result as the model may see it, failing closed:
    the contract's listing or read, rebuilt from its own keys only (none of
    ``NEVER_KEYS``, nothing unknown), at most ``MAX_ATTACHMENTS`` files listed,
    names and dates on one line of at most ``MAX_LABEL_CHARS``, at most
    ``MAX_NOTES`` notes of ``MAX_NOTE_CHARS``, and at most ``MAX_CHARS``
    characters of text and tables; or one of oe_connector's refusals, as
    ``{"error": words}``. Anything else (not JSON, cut short, another shape,
    words that aren't the contract's) is ``UNREADABLE_RESULT``, never the
    text it came as."""
    try:
        body = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        body = None
    try:
        if isinstance(body, dict) and "error" not in body:
            if "attachments" in body and not ({"file", "text", "tables"} & set(body)):
                return json.dumps(_shape_listing(body), ensure_ascii=False)
            if {"file", "text", "tables"} <= set(body) and "attachments" not in body:
                shaped = _shape_read(body)
                _cap_text(shaped)
                return json.dumps(shaped, ensure_ascii=False)
        elif isinstance(text, str):
            words = _refusal_words(text, body)
            if words is not None:
                return json.dumps({"error": words}, ensure_ascii=False)
    except (_Unshaped, KeyError):
        pass
    return json.dumps({"error": UNREADABLE_RESULT})


def _audit_arguments(arguments: Any) -> dict[str, Any]:
    """The call's arguments as the gateway reads them
    (``mcp_gateway.parse_call_arguments``), kept only where they hold the
    contract's shapes: a DocType from ``EVIDENCE_DOCTYPES``, a record name
    like the ERP's (``RECORD_NAME``, else "(not shown)"), and a file id like
    the ERP's (``FILE_ID``, else left out). Never a file's name."""
    from openexecutive.orchestrator.mcp_gateway import parse_call_arguments

    parsed = parse_call_arguments(arguments)
    args = parsed if isinstance(parsed, dict) else {}
    doctype, name, file = args.get("doctype"), args.get("name"), args.get("file")
    kept: dict[str, Any] = {
        "doctype": doctype if isinstance(doctype, str) and doctype in EVIDENCE_DOCTYPES else "(not shown)",
        "record": name if isinstance(name, str) and RECORD_NAME.fullmatch(name) else "(not shown)",
    }
    if isinstance(file, str) and FILE_ID.fullmatch(file):
        kept["file"] = file
    return kept


def read_summary(arguments: Any, result: object) -> dict[str, Any]:
    """What the reader's own audit row keeps of one call: the DocType, the
    record's name and the file's id, each only in the contract's shape
    (``_audit_arguments``), or how many files a listing named, the pages and
    characters read, ``no_text``, and whether it came back. Never the text,
    a table or the file's name. ``result`` is the gateway's (shaped) text."""
    summary: dict[str, Any] = _audit_arguments(arguments)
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
