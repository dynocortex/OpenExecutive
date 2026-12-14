"""``documents_about``: the company documents tagged to one ERP record, read
through that record (``knowledge.record_docs``).

A tagged document is never in the general search, so this is how a turn
finds it: the support documents behind a journal, an asset or an invoice at
year end, or a contract uploaded here and tagged to its customer or
supplier. Its code checks the asker as the turn's own ERP caller
(``knowledge.record_check``: ``list_records`` as them, so the ERP's own read
permission and user permissions decide), then returns up to
``RESULT_CHARS`` characters from at most ``MAX_DOCUMENTS`` documents tagged
to that record, each labelled with its file's name and the day it was
tagged. A record they can't read answers as a record with no documents.

**Where it is offered:** only on a person's own turn
(``record_check.lookup_turn``): signed as a ``user``, the principal or a
verified teammate, in a conversation private to them, with
``ERPNEXT_RECORD_TAGS`` on. Never on ERPNext's panel, a host page's turn,
another AI app's, a demo person's, an email turn, a queued or unattended run,
or under a code marker. Its own registry, never ``_ALL_SKILL_TOOLS``, so on
any other turn a call to it is an unknown tool; every call checks the turn
again.

**What it returns:** the record's name inside an untrusted ERP block (it is
the ERP's text), and the passages under the heading the general search gives
company documents. A passage of a document tagged to a Customer, Supplier or
Contract is an outsider's words (a contract the other party drafted), so the
turn counts it as outside content, held as a document read is
(``outside_content.source_of``).

**Kept:** the conversation counts as having read ERPNext from then on
(``audit.erpnext_reads.mark_carried``). The tool is on the audit's sensitive
list, so neither its input nor its result is stored with the turn's row; it
writes one row of its own, the asker's (``private_to_person``): the DocType,
a count and the file names, which the principal reads of a teammate as the
action only. The schema is static.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from openexecutive.knowledge import record_docs

logger = logging.getLogger(__name__)

DOCUMENTS_ABOUT = "documents_about"
RESULT_CHARS = 6000
MAX_DOCUMENTS = 5
_MAX_QUERY_CHARS = 300
# Passages read from the records' collection before they are grouped.
_PASSAGES = 20
# DocTypes whose tagged documents are an outsider's words.
OUTSIDE_DOCTYPES = frozenset({"Customer", "Supplier", "Contract"})

DOCUMENTS_ABOUT_TOOL: dict[str, Any] = {
    "name": DOCUMENTS_ABOUT,
    "description": (
        "Read the company documents tagged to one ERP record: a customer, supplier, sales or "
        "purchase order, delivery note, purchase receipt, invoice, journal entry, asset, project or contract. "
        "Tagged documents are never in the general knowledge search, so use this for, say, "
        "the support documents behind a journal, an asset or an invoice at year end, or a "
        "contract tagged to its customer or supplier. Pass the record's DocType and its exact "
        "name in the ERP, and optionally a few words to rank the passages by. It answers only "
        "with what the person may read in the ERP: a record they can't read has no documents "
        "here. Today's figures come from the ERP's records, never from a document's table. "
        "What a contract says is shown as written: a lawyer decides what a term means or "
        "whether it holds."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "doctype": {"type": "string", "enum": list(record_docs.TAG_DOCTYPES)},
            "name": {"type": "string", "description": "The record's exact name in the ERP."},
            "query": {"type": "string", "description": "Optional: a few words to rank the passages by."},
        },
        "required": ["doctype", "name"],
    },
}

RECORD_DOC_TOOLS: list[dict[str, Any]] = [DOCUMENTS_ABOUT_TOOL]
RECORD_DOC_TOOL_NAMES: frozenset[str] = frozenset(t["name"] for t in RECORD_DOC_TOOLS)


def _error(message: str) -> str:
    # Only this tool's own words: status "unavailable" keeps them out of the
    # content check (outside_content.without_own_words).
    return json.dumps({"error": message, "status": "unavailable"})


def offered(session: Any) -> bool:
    """Whether this turn is offered ``documents_about``."""
    from openexecutive.knowledge.record_check import lookup_turn

    return lookup_turn(session)


def _audit(viewer_email: str, doctype: str, files: list[str]) -> None:
    from openexecutive.audit import log_event
    from openexecutive.people.store import find_person_by_email

    try:
        person = find_person_by_email(viewer_email)
    except Exception:
        person = None
    owner = getattr(person, "id", None)
    # The row names tagged files, so it is the reader's own; if they can't be
    # found it is still kept private, never left readable by everyone.
    log_event(
        "record_documents_read",
        "Read the documents tagged to an ERP record",
        actor="executive",
        details={"tool": DOCUMENTS_ABOUT, "doctype": doctype, "count": len(files), "files": files},
        private=owner is None,
        private_to_person=owner,
    )


def _store() -> Any:
    from openexecutive.config import get_settings
    from openexecutive.knowledge.store import ChromaDBStore

    return ChromaDBStore(persist_directory=get_settings().vector_store_path)


def _passages(doctype: str, name: str, tags: list[record_docs.RecordTag], query: str) -> dict[str, list[str]]:
    """The tagged documents' passages nearest ``query``, by filename, in
    rank order. Only chunks whose tag and filename both agree with the
    table's."""
    names = [t.filename for t in tags]
    where = {
        "$and": [
            {"erp_doctype": doctype},
            {"erp_name": name},
            {"filename": {"$in": names}} if len(names) > 1 else {"filename": names[0]},
        ]
    }
    rows = _store().query(
        query_text=query or name, collection=record_docs.RECORD_COLLECTION, n_results=_PASSAGES, where=where,
    )
    out: dict[str, list[str]] = {}
    for row in rows:
        md = row.get("metadata") or {}
        filename = md.get("filename")
        if isinstance(filename, str) and filename in names:
            out.setdefault(filename, []).append(str(row.get("text") or ""))
    return out


def render(doctype: str, name: str, tags: list[record_docs.RecordTag], passages: dict[str, list[str]]) -> str:
    """The answer: the record in an untrusted ERP block, then each
    document's label and passages, within RESULT_CHARS."""
    from openexecutive.orchestrator.content_trust import wrap_untrusted
    from openexecutive.utils.prompt_blocks import no_tags

    record = wrap_untrusted(f"{doctype} {name}", source="erpnext")
    if not tags:
        return f"{record}\nNo company documents are tagged to this record."
    parts = [record, "### From your company documents tagged to this record:"]
    used = sum(len(p) for p in parts)
    for tag in tags:
        label = f"[{no_tags(tag.filename)}, tagged {tag.tagged_at[:10] or 'earlier'}]"
        texts = passages.get(tag.filename) or []
        body = "\n".join(no_tags(t) for t in texts) if texts else "(no readable text)"
        room = RESULT_CHARS - used - len(label) - 2
        if room <= 0:
            break
        piece = f"{label}\n{body[:room]}"
        parts.append(piece)
        used += len(piece) + 1
    return "\n".join(parts)


async def handle_documents_about(tool_input: dict[str, Any]) -> str:
    from openexecutive.audit.erpnext_reads import mark_carried
    from openexecutive.knowledge import record_check
    from openexecutive.orchestrator.schedule_tools import current_session

    session = current_session.get()
    viewer = record_check.turn_viewer(session)
    if viewer is None:
        return _error(
            f"{DOCUMENTS_ABOUT} is not available here: documents tagged to an ERP record are read "
            "only in the person's own private conversation. Say so; do not retry."
        )
    doctype = str((tool_input or {}).get("doctype") or "").strip()
    name = str((tool_input or {}).get("name") or "").strip()
    query = " ".join(str((tool_input or {}).get("query") or "").split())[:_MAX_QUERY_CHARS]
    if doctype not in record_docs.TAG_DOCTYPES or not record_docs.valid_record_name(name):
        return _error(
            "Pass doctype (one of " + ", ".join(record_docs.TAG_DOCTYPES) + ") and the record's exact name."
        )
    # Its answer stands on the asker's own ERP view: the conversation counts
    # as having read ERPNext from now on, so nothing it says reaches memory
    # other people's turns read.
    if not mark_carried(getattr(session, "session_id", None), set()):
        return _error("This conversation couldn't be kept private just now, so nothing was read. Try again.")
    from openexecutive.audit.erpnext_reads import note_outside_read

    if not note_outside_read(session):
        return _error("This conversation couldn't be kept private just now, so nothing was read. Try again.")
    try:
        session.read_erpnext = True
    except Exception:
        logger.debug("record_doc_tools: couldn't mark the session")
    tags: list[record_docs.RecordTag] = []
    if await record_check.may_read(viewer, doctype, name):
        try:
            tags = record_docs.documents_tagged_to(doctype, name)[:MAX_DOCUMENTS]
        except Exception:
            logger.warning("record_doc_tools: the tags couldn't be read", exc_info=True)
            return _error("The documents couldn't be read just now. Try again in a moment.")
    passages: dict[str, list[str]] = {}
    if tags:
        try:
            passages = _passages(doctype, name, tags, query)
        except Exception:
            logger.warning("record_doc_tools: the documents couldn't be searched", exc_info=True)
            return _error("The documents couldn't be read just now. Try again in a moment.")
    files = [t.filename for t in tags]
    _audit(viewer.email, doctype, files)
    return render(doctype, name, tags, passages)


RECORD_DOC_TOOL_HANDLERS: dict[str, Any] = {DOCUMENTS_ABOUT: handle_documents_about}
