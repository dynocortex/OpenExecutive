"""``erp_file``: a person's own file of ERP rows, for history and volume.

The ERP's read tools cap what one call returns. ``erp_file`` makes a CSV of
everything a person may export from one DocType or report, read once as
them in the ERP (``erpnext__export_rows``, the shared vector
tests/fixtures/erpnext/export_rows_vector.json), and keeps it on their own
Documents page for ``erp_files.KEEP_DAYS`` (``orchestrator.erp_files``).

**Its code, never the model, asks the ERP:** inside ``erpnext_caller.export_run``
it starts the export (the manifest), fetches each chunk, checks each chunk's
SHA-256 and then the whole file's against the manifest, and keeps the file.
The model gets the file's label only: the handle, its counts and dates in
code's own words, and the ERP's text about it (filters, column labels) inside
an untrusted ERP block. The rows never reach the model.

**Where it is offered:** only where a person reads the ERP as themselves on
their own interactive turn (``erpnext_caller.export_turn``): the principal,
or with ``ERPNEXT_FILES=all`` a verified teammate, in a conversation nobody
else reads. Never on the ERP's panel, a host page's turn, another AI app's,
a demo person's, an email turn, a turn private to the principal, a queued,
replayed or unattended run, or under a code marker. Its own registry, never
``_ALL_SKILL_TOOLS``, so on any other turn a call to it is an unknown tool;
every call checks the turn again. After a mail read it is refused while the
lockdown holds (``delegation.lockdown.MAIL_TOUCHED_WITHHELD_TOOLS``); an ERP
read alone leaves it open (``outside_content._AFTER_ERPNEXT_READ``), and its
own result counts as an ERP read (``outside_content.source_of``).

**Kept:** the conversation counts as having read the ERP from then on. The
tool is on the audit's sensitive list, so the turn's row keeps neither its
input nor its label; the store writes its own private rows.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import csv
import hashlib
import io
import json
import logging
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from openexecutive.orchestrator import erp_files, erpnext_caller

logger = logging.getLogger(__name__)

ERP_FILE = "erp_file"

# Set only by the eval runner (evals.erp_file_stub) around one scenario's
# turn: a stand-in for the export, answering from that scenario. It stands in
# for the switch, the key and the pin in ``erpnext_caller.export_turn``,
# reaches no ERPNext and keeps nothing; nothing in the product sets it.
eval_files: ContextVar[Any] = ContextVar("erp_eval_files", default=None)

# The sources a file may hold: the shared vector's lists, in its order.
EXPORT_DOCTYPES: tuple[str, ...] = (
    "Sales Invoice",
    "Purchase Invoice",
    "Payment Entry",
    "Payment Ledger Entry",
    "Journal Entry",
    "GL Entry",
    "Stock Ledger Entry",
    "Delivery Note",
    "Purchase Receipt",
    "Sales Order",
    "Purchase Order",
    "Quotation",
    "Asset",
    "Item",
    "Customer",
    "Supplier",
)
EXPORT_REPORTS: tuple[str, ...] = (
    "General Ledger",
    "Trial Balance",
    "Accounts Receivable",
    "Accounts Payable",
    "Sales Register",
    "Purchase Register",
    "Item-wise Sales Register",
    "Item-wise Purchase Register",
    "Gross Profit",
    "Stock Balance",
    "Stock Ledger",
    "Fixed Asset Register",
    "Bank Reconciliation Statement",
)
# The arguments a model's filters may take up, as JSON.
FILTERS_MAX_CHARS = 4000
# A manifest's columns at most: a report's own, when none were named.
COLUMNS_MAX = 100
# The ERP's text kept in a label, per value.
_TEXT_MAX = 140
_SHA256 = re.compile(r"[0-9a-f]{64}")

# The vector's refusals, word for word (``{...}`` filled as plain text).
REFUSAL_WORDS: dict[str, str] = {
    "off": "export_rows is off on this site (oe_connector_export_rows).",
    "not_a_source": "{source} isn't among the sources a file may hold.",
    "no_export_right": (
        "This ERPNext user may not export {doctype}; an ERPNext administrator grants Export in the Role "
        "Permission Manager."
    ),
    "company_needed": "export_rows: name the company in the filters; this ERPNext user can see several.",
    "field_not_readable": "{field} isn't a field this ERPNext user may export from {doctype}.",
    "busy_person": "One export at a time: finish or wait out the one under way.",
    "busy_site": "Two exports are under way on this site; try again in a few minutes.",
    "daily": "20 exports today is this ERPNext user's limit; try again tomorrow.",
    "unknown_export": "No export {export_id} is waiting for this ERPNext user; it may have expired. Start it again.",
    "bad_chunk": "chunk is a whole number from 0 to {last}.",
    "two_tables": "A file's rows follow one child table at most; {first} and {second} are two.",
    "not_a_person": "export_rows is a person's own export, from OpenExecutive's export code (purpose export).",
    # The call's arguments in none of the three shapes, or a mix: this side's
    # own checks hold the shapes, so a failed read (no words of its own).
    "wrong_shape": (
        "export_rows takes doctype and fields (with filters and order_by), report_name and filters (with "
        "columns), or export_id and chunk."
    ),
}


def _pattern(words: str) -> re.Pattern[str]:
    parts = re.split(r"\{[a-z_]+\}", words)
    return re.compile("(.+?)".join(re.escape(p) for p in parts))


_REFUSAL_PATTERNS = {code: _pattern(words) for code, words in REFUSAL_WORDS.items()}

# What the model is told for each, in this tool's own words.
_WORDS: dict[str, str] = {
    "off": "Files of ERP rows are turned off on the ERP's side. Say so; an ERP administrator turns them on.",
    "not_a_source": "That isn't a source a file may hold. Say which ones it may; do not retry another way.",
    "no_export_right": (
        "The person's own ERP access doesn't let them export {source}. Say so: an ERP administrator grants "
        "Export for it in the Role Permission Manager. Do not retry another way."
    ),
    "company_needed": "The person can see several companies: ask which one, then call again with it in filters.",
    "field_not_readable": "{field} isn't a field the person may export. Leave it out and call again.",
    "busy_person": "One of their exports is already under way. Say so; they can ask again in a few minutes.",
    "busy_site": "Two exports are under way already. Say so; they can ask again in a few minutes.",
    "daily": "They have made today's 20 exports. Say so; they can ask again tomorrow.",
    "unknown_export": "The export expired before it could be fetched. Say so; they can ask again.",
    "two_tables": "A file's rows can follow one child table at most: ask for fields from one, and call again.",
    "timeout": (
        "The export took too long. Say so, and suggest a shorter period or a narrower filter; then call again."
    ),
    "erp-file-cap-count": (
        f"They already have {erp_files.MAX_FILES_PER_PERSON} files. Say so: they can delete one on their "
        "Documents page (ERP files) and ask again."
    ),
    "erp-file-cap-bytes": (
        "Their files already take up all the room they have. Say so: they can delete one on their Documents "
        "page (ERP files) and ask again."
    ),
    "erp-file-cap-total": (
        "This install's room for files is full. Say so: deleting files on the Documents page frees it, or an "
        "operator can."
    ),
}
_NOT_HERE = (
    f"{ERP_FILE} is not available here: a file of ERP rows is made only in the person's own private "
    "conversation. Say so; do not retry."
)
_FAILED = "The file couldn't be made just now, and nothing was kept. Say so; they can ask again."

ERP_FILE_TOOL: dict[str, Any] = {
    "name": ERP_FILE,
    "description": (
        "Make the person a file (CSV) of ERP rows, for history and volume: every invoice line of a year, a "
        "year's General Ledger, a full listing past what one read returns. It is read once, as the person, "
        "with exactly what they may export in the ERP, and kept on their own Documents page (ERP files) for "
        "7 days, to download. You get its label (rows, as of when, its columns), never its rows. Give either "
        "doctype with fields, filters and an order, or report_name with its filters and optional columns, as "
        "list_records and run_report take them. A field from a child table (items.item_code) gives one row "
        "per line. Name the company in filters. Live questions (what's overdue today, a balance now) go to "
        "the read tools, never a file. When you tell the person about a file, give its name, its rows and "
        "the date it was read, and say it is on their Documents page."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "doctype": {"type": "string", "enum": list(EXPORT_DOCTYPES)},
            "fields": {
                "type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 30,
                "description": "The DocType's fields, in the file's column order; a child table's as table.field.",
            },
            "report_name": {"type": "string", "enum": list(EXPORT_REPORTS)},
            "columns": {
                "type": "array", "items": {"type": "string"}, "maxItems": 30,
                "description": "Optional: the report's columns to keep, by fieldname.",
            },
            "filters": {
                "anyOf": [{"type": "object"}, {"type": "array"}],
                "description": "As list_records or run_report take them; name the company and the period.",
            },
            "order_by": {"type": "string", "description": "Optional, for a DocType: as list_records takes it."},
            "name": {"type": "string", "description": "Optional: the file's name."},
        },
    },
}

ERP_FILE_TOOLS: list[dict[str, Any]] = [ERP_FILE_TOOL]
ERP_FILE_TOOL_NAMES: frozenset[str] = frozenset(t["name"] for t in ERP_FILE_TOOLS)


def offered(session: Any) -> bool:
    """Whether this turn is offered ``erp_file``."""
    return erpnext_caller.export_turn(session)


def _error(message: str) -> str:
    # Only this tool's own words: status "unavailable" keeps them out of the
    # content check (outside_content.without_own_words).
    return json.dumps({"error": message, "status": "unavailable"})


# --------------------------------------------------------------------------- #
# The call it makes
# --------------------------------------------------------------------------- #


def start_arguments(tool_input: Any) -> dict[str, Any] | str:
    """``export_rows``' start, from the model's input, or what is wrong with
    it in words for the model. The ``name`` is the store's, never sent."""
    if not isinstance(tool_input, dict):
        return "Give doctype with fields, or report_name with filters."
    keys = set(tool_input) - {"name"}
    filters = tool_input.get("filters")
    if filters is not None:
        if not isinstance(filters, dict | list):
            return "filters is an object or a list, as list_records or run_report take them."
        try:
            if len(json.dumps(filters)) > FILTERS_MAX_CHARS:
                return f"filters is at most {FILTERS_MAX_CHARS} characters as JSON."
        except (TypeError, ValueError):
            return "filters is an object or a list, as list_records or run_report take them."
    if "doctype" in keys and "report_name" in keys:
        return "Give doctype or report_name, not both."
    if "doctype" in keys:
        if keys - {"doctype", "fields", "filters", "order_by"}:
            return "A DocType's file takes doctype, fields, filters, order_by and name; nothing else."
        if tool_input["doctype"] not in EXPORT_DOCTYPES:
            return "doctype is one of: " + ", ".join(EXPORT_DOCTYPES) + "."
        args: dict[str, Any] = {"doctype": tool_input["doctype"], "fields": tool_input.get("fields")}
        if filters is not None:
            args["filters"] = filters
        if "order_by" in keys:
            args["order_by"] = tool_input["order_by"]
    elif "report_name" in keys:
        if keys - {"report_name", "filters", "columns"}:
            return "A report's file takes report_name, filters, columns and name; nothing else."
        if tool_input["report_name"] not in EXPORT_REPORTS:
            return "report_name is one of: " + ", ".join(EXPORT_REPORTS) + "."
        if filters is not None and not isinstance(filters, dict):
            return "A report's filters is an object, as run_report takes it."
        args = {"report_name": tool_input["report_name"], "filters": filters or {}}
        if "columns" in keys:
            args["columns"] = tool_input["columns"]
    else:
        return "Give doctype with fields, or report_name with filters."
    if not erpnext_caller.export_start_fits(args):
        return "fields (1 to 30) and columns (at most 30) are lists of names of at most 140 characters each."
    return args


def refusal_code(text: str) -> str | None:
    """Which of the vector's refusals ``text`` carries, or None."""
    for code, pattern in _REFUSAL_PATTERNS.items():
        if pattern.search(text):
            return code
    return None


class _Failed(Exception):
    def __init__(self, code: str, words: str = _FAILED) -> None:
        super().__init__(code)
        self.code = code
        self.words = words


def _answer(text: str) -> dict[str, Any]:
    """A gateway answer as a dict, or ``_Failed`` with the code and words of
    the refusal it carries."""
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        parsed = None
    if isinstance(parsed, dict) and "error" not in parsed:
        return parsed
    said = str(parsed.get("error")) if isinstance(parsed, dict) else str(text or "")
    if isinstance(parsed, dict) and parsed.get("timed_out") is True:
        raise _Failed("timeout", _WORDS["timeout"])
    if said.startswith(f"{erpnext_caller.EXPORT_TOOL} is not available here"):
        raise _Failed("erp-file-refused-here", _NOT_HERE)
    code = refusal_code(said)
    if code is None:
        raise _Failed("erp-file-erp-error")
    raise _Failed(code, _WORDS.get(code, _FAILED))


def _text(value: Any, limit: int = _TEXT_MAX) -> str | None:
    return value[:limit] if isinstance(value, str) else None


def _manifest(found: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """The start's answer held to the vector's manifest, or ``_Failed``."""
    kind = "doctype" if "doctype" in args else "report"
    asked = args.get("doctype") or args.get("report_name")
    source = found.get("source")
    columns = found.get("columns")
    chunks, size = found.get("chunks"), found.get("bytes")
    if not (
        isinstance(found.get("export_id"), str) and erpnext_caller.EXPORT_ID.fullmatch(found["export_id"])
        and type(chunks) is int and 1 <= chunks <= erpnext_caller.EXPORT_MAX_CHUNKS
        and type(size) is int and 1 <= size <= erpnext_caller.EXPORT_MAX_BYTES
        and chunks == -(-size // erpnext_caller.EXPORT_CHUNK_BYTES)
        and type(found.get("rows")) is int and found["rows"] >= 0
        and isinstance(found.get("sha256"), str) and _SHA256.fullmatch(found["sha256"])
        and isinstance(found.get("truncated"), bool)
        and isinstance(source, dict) and source.get("kind") == kind and source.get("name") == asked
        and isinstance(columns, list) and 1 <= len(columns) <= COLUMNS_MAX
        and all(
            isinstance(c, dict) and isinstance(c.get("field"), str) and isinstance(c.get("label"), str)
            and isinstance(c.get("type"), str) and isinstance(c.get("masked"), bool)
            for c in columns
        )
        and found.get("grain") in ("document", "line")
        and (found.get("grain_doctype") is None) == (found.get("grain") == "document")
        and isinstance(found.get("as_of"), str) and erp_files.expires_for(found["as_of"], datetime.now(UTC))
    ):
        raise _Failed("erp-file-bad-manifest")
    return found


def _chunk(found: dict[str, Any], export_id: str, index: int, chunks: int) -> bytes:
    """One chunk's decoded bytes, held to the vector's chunk and its own
    SHA-256, or ``_Failed``."""
    data = found.get("data")
    if isinstance(data, str) and len(data) > 4 * (erpnext_caller.EXPORT_CHUNK_BYTES // 3 + 1):
        raise _Failed("erp-file-bad-chunk")
    if not (
        found.get("export_id") == export_id and found.get("chunk") == index and found.get("chunks") == chunks
        and found.get("last") is (index == chunks - 1) and isinstance(data, str)
        and isinstance(found.get("chunk_sha256"), str) and _SHA256.fullmatch(found["chunk_sha256"])
    ):
        raise _Failed("erp-file-bad-chunk")
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise _Failed("erp-file-bad-chunk") from None
    if len(raw) > erpnext_caller.EXPORT_CHUNK_BYTES or hashlib.sha256(raw).hexdigest() != found["chunk_sha256"]:
        raise _Failed("erp-file-bad-chunk")
    return raw


def _header_fits(data: bytes, columns: list[dict[str, Any]]) -> bool:
    """Whether the CSV is UTF-8 and its header row is exactly the manifest's
    fields, in order."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    try:
        header = next(csv.reader(io.StringIO(text.split("\n", 1)[0].rstrip("\r"))), [])
    except csv.Error:
        return False
    return header == [c["field"] for c in columns]


async def _fetch(gateway: Any, run: erpnext_caller.ExportRun, args: dict[str, Any],
                 person_id: int) -> tuple[dict[str, Any], bytes]:
    """Start the export, fetch every chunk and check the whole file, once
    more from the start if the staged export expired on the way."""
    tool = erpnext_caller.EXPORT_TOOL
    for attempt in range(erpnext_caller.EXPORT_STARTS):
        manifest = _manifest(_answer(await gateway.call_tool({"name": tool, "arguments": dict(args)})), args)
        refused = erp_files.room_refusal(person_id, manifest["bytes"])
        if refused is not None:
            raise _Failed(refused, _WORDS[refused])
        export_id, chunks = manifest["export_id"], manifest["chunks"]
        if not run.slots.bind(export_id, chunks):
            raise _Failed("erp-file-bind")
        parts: list[bytes] = []
        try:
            for index in range(chunks):
                found = _answer(await gateway.call_tool({
                    "name": tool, "arguments": {"export_id": export_id, "chunk": index},
                }))
                parts.append(_chunk(found, export_id, index, chunks))
        except _Failed as failed:
            if failed.code == "unknown_export" and attempt + 1 < erpnext_caller.EXPORT_STARTS:
                continue
            raise
        data = b"".join(parts)
        if len(data) != manifest["bytes"] or hashlib.sha256(data).hexdigest() != manifest["sha256"]:
            raise _Failed("erp-file-digest")
        if not _header_fits(data, manifest["columns"]):
            raise _Failed("erp-file-bad-csv")
        return manifest, data
    raise _Failed("unknown_export", _WORDS["unknown_export"])


# --------------------------------------------------------------------------- #
# The label
# --------------------------------------------------------------------------- #


def label_of(manifest: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """The file's label, built here from the manifest, never by the model."""
    columns = [
        {"field": _text(c["field"]), "label": _text(c["label"]), "type": _text(c["type"], 40),
         "masked": c["masked"] is True}
        for c in manifest["columns"]
    ]
    if "doctype" in args:
        source = {"kind": "doctype", "name": args["doctype"], "fields": list(args["fields"])}
    else:
        source = {"kind": "report", "name": args["report_name"], "columns": list(args.get("columns") or [])}
    grain_doctype = _text(manifest.get("grain_doctype"))
    if manifest["grain"] == "line" and grain_doctype:
        grain = f"one row per {grain_doctype}"
    elif source["kind"] == "doctype":
        grain = f"one row per {source['name']}"
    else:
        grain = "one row per report line"
    period = manifest.get("period") if isinstance(manifest.get("period"), dict) else None
    found_notes = manifest.get("notes")
    notes: list[Any] = found_notes if isinstance(found_notes, list) else []
    filters: list[Any] = []
    applied = manifest.get("filters_applied")
    filters_shown = False
    if isinstance(applied, list):
        try:
            # The ERP's own text: at most 30 filters and 4,000 characters in all.
            copied = json.loads(json.dumps(applied[:30]))
            if len(json.dumps(copied)) <= FILTERS_MAX_CHARS:
                filters, filters_shown = copied, len(applied) <= 30
        except (TypeError, ValueError, RecursionError):
            filters = []
    return {
        "source": source,
        "grain": grain,
        "grain_doctype": grain_doctype,
        "company": _text(manifest.get("company")),
        "currency": _text(manifest.get("currency"), 10),
        "period": {"from": _text(period.get("from"), 20), "to": _text(period.get("to"), 20)} if period else None,
        "filters": filters,
        # False when the ERP's filters were too long or not a list: the label
        # then says so, rather than reading as a file with no filter.
        "filters_shown": filters_shown,
        "order": _text(manifest.get("order"), 200),
        "rows": manifest["rows"],
        "bytes": manifest["bytes"],
        "truncated": manifest["truncated"],
        "truncated_where": _text(manifest.get("truncated_where"), 200),
        "columns": columns,
        "as_of": manifest["as_of"],
        "time_zone": _text(manifest.get("time_zone"), 64),
        "notes": [n[:200] for n in notes if isinstance(n, str)][:5],
    }


def _default_name(label: dict[str, Any]) -> str:
    period = label.get("period") or {}
    span = "-".join(p for p in (period.get("from"), period.get("to")) if p)
    return "-".join(p for p in (label["source"]["name"].lower().replace(" ", "-"), span) if p)


def _size(count: int) -> str:
    if count < 1024:
        return f"{count} bytes"
    if count < 2**20:
        return f"{count / 1024:.0f} KB"
    return f"{count / 2**20:.1f} MB"


def render(row: erp_files.ErpFile) -> str:
    """What the model gets: the handle, counts and dates in code's words,
    and the ERP's own text about the file in an untrusted ERP block."""
    from openexecutive.orchestrator.content_trust import wrap_untrusted

    label = row.label
    lines = [
        f"Made {row.handle} ({row.name}): {label.get('rows')} rows, {_size(row.bytes)}, read from the ERP as of "
        f"{row.as_of}; kept until {row.expires_at}, then deleted.",
        "It is on the person's own Documents page, under ERP files, to download. You never see its rows: where "
        "run_python_job is offered, a job may take its handle in files and print what it works out.",
    ]
    if label.get("truncated") is True:
        lines.append("It stopped at the export's limit, so it does not hold every row; say so.")
    if label.get("filters_shown") is False:
        lines.append(
            "Its filters aren't shown here (the ERP's list was too long or not a list): never read it as "
            "unfiltered; "
            "say what the person asked for instead."
        )
    erp_text: dict[str, Any] = {
        key: label.get(key)
        for key in ("source", "grain", "company", "currency", "period", "filters", "order", "truncated_where",
                    "time_zone", "notes")
    }
    if label.get("filters_shown") is False:
        erp_text["filters"] = "not shown"
    erp_text["columns"] = [{"field": c["field"], "label": c["label"]} for c in label.get("columns", [])]
    lines.append(wrap_untrusted(json.dumps(erp_text, ensure_ascii=False), source="erpnext"))
    lines.append(
        "Tell the person its name, how many rows and the date it was read, and that it is on their Documents "
        "page. Whenever you say what the file holds, name the file and the date it was read."
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# The tool
# --------------------------------------------------------------------------- #


async def handle_erp_file(tool_input: dict[str, Any]) -> str:
    from openexecutive.audit.erpnext_reads import mark_carried
    from openexecutive.delegation.lockdown import outside_reach_refusal
    from openexecutive.orchestrator.mcp_gateway import get_active_gateway
    from openexecutive.orchestrator.schedule_tools import current_session

    refused = outside_reach_refusal(ERP_FILE)
    if refused is not None:
        return refused
    session = current_session.get()
    if not erpnext_caller.export_turn(session):
        logger.info("erp_file: refused (erp-file-not-here)")
        return _error(_NOT_HERE)
    try:
        person = erpnext_caller.turn_speaker(session)
    except Exception:
        person = None
    if person is None:
        return _error(_NOT_HERE)
    owner = int(person.id)
    args = start_arguments(tool_input or {})
    if isinstance(args, str):
        return _error(args)
    full = erp_files.room_refusal(owner)
    if full is not None:
        erp_files.audit_refused(owner, full)
        logger.info("erp_file: refused (%s)", full)
        return _error(_WORDS[full])
    stand_in = eval_files.get()
    if stand_in is not None:
        # An eval's turn: the scenario's export, kept nowhere.
        found = stand_in.export(args)
        if isinstance(found, str):
            return _error(found)
        manifest, data = found
        try:
            manifest = _manifest(manifest, args)
        except _Failed as failed:
            return _error(failed.words)
        label = label_of(manifest, args)
        name = erp_files.safe_name(tool_input.get("name"), _default_name(label))
        return render(erp_files.unkept(owner, name, label, data, manifest["sha256"], manifest["as_of"]))
    gateway = get_active_gateway()
    if gateway is None:
        return _error(_FAILED)
    # The file stands on the person's own ERP view: the conversation counts
    # as having read the ERP from now on, so nothing it says reaches memory
    # other people's turns read.
    if not mark_carried(getattr(session, "session_id", None), set()):
        return _error("This conversation couldn't be kept private just now, so nothing was read. Try again.")
    from openexecutive.audit.erpnext_reads import note_outside_read

    if not note_outside_read(session):
        return _error("This conversation couldn't be kept private just now, so nothing was read. Try again.")
    try:
        session.read_erpnext = True
    except Exception:
        logger.debug("erp_file: couldn't mark the session")
    try:
        with erpnext_caller.export_run(args, person) as run:
            manifest, data = await _fetch(gateway, run, args, owner)
            # The email the export was signed as: the file opens only while
            # it is still theirs in People.
            run_email = run.caller.email
    except erpnext_caller.ExportRefused as refusal:
        erp_files.audit_refused(owner, refusal.reason)
        logger.info("erp_file: refused (%s)", refusal.reason)
        return _error(_NOT_HERE)
    except _Failed as failed:
        erp_files.audit_refused(owner, failed.code)
        logger.info("erp_file: refused (%s)", failed.code)
        words = failed.words
        if failed.code == "no_export_right":
            words = words.format(source=args.get("doctype") or args.get("report_name"))
        elif failed.code == "field_not_readable":
            words = words.format(field="One of the fields")
        return _error(words)
    label = label_of(manifest, args)
    name = erp_files.safe_name(tool_input.get("name"), _default_name(label))
    try:
        # Up to 20 MB of disk and SQLite work under erp_files' own lock: off
        # the event loop, in a worker thread that takes the same lock.
        row = await asyncio.to_thread(
            erp_files.keep, owner, run_email, name, label, data, manifest["sha256"], manifest["as_of"],
        )
    except erp_files.FileRefused as refusal:
        erp_files.audit_refused(owner, refusal.code)
        logger.info("erp_file: refused (%s)", refusal.code)
        return _error(_WORDS.get(refusal.code, _FAILED))
    return render(row)


ERP_FILE_TOOL_HANDLERS: dict[str, Any] = {ERP_FILE: handle_erp_file}
