"""Whether a person may read the ERP record a document is tagged to, asked
of the ERP as them (``knowledge.record_docs``).

**No new ERP tool.** The check is ``list_records`` as the person, with
arguments built here in code: a DocType from ``record_docs.TAG_DOCTYPES``,
``name in`` up to ``CHECK_BATCH`` names, the name (and, for a DocType that
has one, the company) only, and every ``docstatus`` of a submittable DocType.
The ERP reads through its own list, so the person's read permission and user
permissions apply, and a record they can't read and one that doesn't exist
look the same: missing from the rows. The record search for the tag picker
is the same tool: up to ``SEARCH_LIMIT`` names of one DocType that start with
what they typed.

**Who it runs as:**

- in a person's own turn (``documents_about``, ``read_document``, a Python
  job), as the turn's own caller (``erpnext_caller.caller_for``), on a turn
  ``lookup_turn`` allows;
- on the Knowledge page (a request, no turn), as the person the request is
  verified as (``request_viewer``), inside the code marker
  ``erpnext_caller.record_check_as``, which the gateway lets through for that
  one call only.

**Cached** ``CACHE_SECONDS`` per person and record, and dropped for a record
whose document is untagged. Only the ERP's own answers are kept: a refused
or failed check is asked again next time. A refused check writes only the
gateway's ``integration_outbound_blocked`` row; nothing here writes one.

Everything here fails closed: a check that can't be made answers "can't
read", so the document stays hidden.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

from openexecutive.knowledge import record_docs

logger = logging.getLogger(__name__)

LIST_RECORDS = "erpnext__list_records"
CHECK_BATCH = 20
SEARCH_LIMIT = 10
SEARCH_TEXT_MAX = 60
CACHE_SECONDS = 600
CACHE_MAX = 5000
CALL_TIMEOUT_S = 20.0
_ALL_DOCSTATUS = [0, 1, 2]
# What a person may type into the record search: printable, without the
# ERP's wildcards, so "starts with" stays what it says.
_SEARCH_TEXT = re.compile(r"[^%_\\]{1,60}")


@dataclass(frozen=True)
class Viewer:
    """Who a check runs as. ``email`` is their ERP user's (lowercased) and
    keys the cache. On the Knowledge page ``person`` and ``caller`` (the
    request's ``api.caller.Caller``) are set and the check runs under
    ``record_check_as``; in a turn both are None and it runs as the turn's
    own caller."""

    email: str
    person: Any = None
    caller: Any = None
    principal: bool = False

    @property
    def person_id(self) -> int | None:
        pid = getattr(self.person, "id", None)
        return pid if isinstance(pid, int) and not isinstance(pid, bool) else None


# --------------------------------------------------------------------------- #
# The arguments, built in code
# --------------------------------------------------------------------------- #


def _status(doctype: str) -> dict[str, Any]:
    return {"docstatus": ["in", list(_ALL_DOCSTATUS)]} if doctype in record_docs.SUBMITTABLE_DOCTYPES else {}


def check_arguments(doctype: str, names: list[str]) -> dict[str, Any]:
    """``list_records``' arguments for whether ``names`` (1 to CHECK_BATCH,
    each a valid record name) of ``doctype`` are readable."""
    fields = ["name", "company"] if doctype in record_docs.COMPANY_DOCTYPES else ["name"]
    return {
        "doctype": doctype,
        "fields": fields,
        "filters": {"name": ["in", list(names)], **_status(doctype)},
        "limit": CHECK_BATCH,
    }


def search_arguments(doctype: str, text: str) -> dict[str, Any]:
    """``list_records``' arguments for the names of ``doctype`` that start
    with ``text``."""
    return {
        "doctype": doctype,
        "fields": ["name"],
        "filters": {"name": ["like", f"{text}%"], **_status(doctype)},
        "limit": SEARCH_LIMIT,
    }


def valid_search_text(text: object) -> bool:
    return (
        isinstance(text, str) and _SEARCH_TEXT.fullmatch(text) is not None
        and text == text.strip() and text.isprintable()
    )


def arguments_fit(arguments: Any) -> bool:
    """Whether ``arguments`` are exactly a check's or a search's as built
    here, and nothing else: the marker and the gateway let no other
    ``list_records`` through under ``record_check_as``."""
    if not isinstance(arguments, dict):
        return False
    doctype = arguments.get("doctype")
    filters = arguments.get("filters")
    if doctype not in record_docs.TAG_DOCTYPES or not isinstance(filters, dict):
        return False
    rule = filters.get("name")
    if not (isinstance(rule, list) and len(rule) == 2):
        return False
    op, value = rule
    if op == "in":
        if not (
            isinstance(value, list) and 0 < len(value) <= CHECK_BATCH
            and all(record_docs.valid_record_name(v) for v in value)
        ):
            return False
        return bool(arguments == check_arguments(str(doctype), value))
    if op == "like":
        if not (isinstance(value, str) and value.endswith("%") and valid_search_text(value[:-1])):
            return False
        return bool(arguments == search_arguments(str(doctype), value[:-1]))
    return False


# --------------------------------------------------------------------------- #
# The cache
# --------------------------------------------------------------------------- #

# (email, doctype, name) -> (expires at, readable, company)
_cache: dict[tuple[str, str, str], tuple[float, bool, str]] = {}
_cache_lock = threading.Lock()


def _cached(email: str, doctype: str, name: str) -> tuple[bool, str] | None:
    with _cache_lock:
        hit = _cache.get((email, doctype, name))
        if hit is None:
            return None
        if hit[0] <= time.monotonic():
            _cache.pop((email, doctype, name), None)
            return None
        return hit[1], hit[2]


def _keep(email: str, doctype: str, name: str, readable: bool, company: str) -> None:
    with _cache_lock:
        if len(_cache) >= CACHE_MAX:
            now = time.monotonic()
            for key in [k for k, v in _cache.items() if v[0] <= now] or list(_cache)[: CACHE_MAX // 10]:
                _cache.pop(key, None)
        _cache[(email, doctype, name)] = (time.monotonic() + CACHE_SECONDS, readable, company)


def forget_record(doctype: str, name: str) -> None:
    """Drop every person's cached answer for one record."""
    with _cache_lock:
        for key in [k for k in _cache if k[1] == doctype and k[2] == name]:
            _cache.pop(key, None)


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


# --------------------------------------------------------------------------- #
# Asking the ERP
# --------------------------------------------------------------------------- #


async def _ask(viewer: Viewer, arguments: dict[str, Any]) -> list[dict[str, Any]] | None:
    """One ``list_records`` call as ``viewer``: its rows, or None when it
    couldn't be asked, was refused or answered in a shape we don't know."""
    from openexecutive.orchestrator import erpnext_caller
    from openexecutive.orchestrator.mcp_gateway import gateway_server_names, get_active_gateway
    from openexecutive.prompts.connected_systems import ERPNEXT_SERVER

    gateway = get_active_gateway()
    if gateway is None or ERPNEXT_SERVER not in gateway_server_names(gateway):
        return None
    call = {"name": LIST_RECORDS, "arguments": arguments}
    try:
        if viewer.caller is not None:
            with erpnext_caller.record_check_as(arguments, viewer.person, caller=viewer.caller):
                raw = await asyncio.wait_for(gateway.call_tool(call), timeout=CALL_TIMEOUT_S)
        else:
            raw = await asyncio.wait_for(gateway.call_tool(call), timeout=CALL_TIMEOUT_S)
    except erpnext_caller.RecordCheckRefused as refused:
        logger.info("record_check: not marked (%s)", refused.reason)
        return None
    except Exception as exc:
        logger.warning("record_check: the ERP call failed (%s)", type(exc).__name__)
        return None
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else None
    except (TypeError, ValueError, RecursionError):
        parsed = None
    if not isinstance(parsed, dict) or "error" in parsed:
        return None
    rows = parsed.get("rows")
    if not isinstance(rows, list):
        return None
    return [r for r in rows if isinstance(r, dict)]


async def readable(viewer: Viewer, doctype: str, names: list[str]) -> dict[str, str]:
    """Which of ``names`` (records of ``doctype``) ``viewer`` may read, each
    with the company the ERP gave it ("" for none). A name they can't read,
    one that doesn't exist and one whose check couldn't be made are all
    simply missing."""
    return (await _checked(viewer, doctype, names))[0]


async def _checked(viewer: Viewer, doctype: str, names: list[str]) -> tuple[dict[str, str], set[str]]:
    """``readable``'s answer, and the names the ERP (or the cache) actually
    answered for: a name whose check couldn't be made is in neither."""
    if doctype not in record_docs.TAG_DOCTYPES or not viewer.email:
        return {}, set()
    wanted = sorted({n for n in names if record_docs.valid_record_name(n)})
    out: dict[str, str] = {}
    answered: set[str] = set()
    ask: list[str] = []
    for name in wanted:
        hit = _cached(viewer.email, doctype, name)
        if hit is None:
            ask.append(name)
        else:
            answered.add(name)
            if hit[0]:
                out[name] = hit[1]
    for start in range(0, len(ask), CHECK_BATCH):
        batch = ask[start : start + CHECK_BATCH]
        rows = await _ask(viewer, check_arguments(doctype, batch))
        if rows is None:
            continue
        answered.update(batch)
        found: dict[str, str] = {}
        for row in rows:
            got, company = row.get("name"), row.get("company")
            if isinstance(got, str) and got in batch:
                found[got] = company if isinstance(company, str) and record_docs.valid_record_name(company) else ""
        for name in batch:
            _keep(viewer.email, doctype, name, name in found, found.get(name, ""))
        out.update(found)
    return out, answered


async def may_read(viewer: Viewer, doctype: str, name: str) -> bool:
    return name in await readable(viewer, doctype, [name])


async def visible_tags(viewer: Viewer | None, tagged: dict[str, record_docs.RecordTag]) -> set[str]:
    """The tagged documents (filenames) ``viewer`` may see: those whose
    record they may read. None (no verified viewer, or the switch off):
    none."""
    if viewer is None or not tagged or not record_docs.switch_on():
        return set()
    by_doctype: dict[str, set[str]] = {}
    for tag in tagged.values():
        by_doctype.setdefault(tag.doctype, set()).add(tag.name)
    ok: dict[str, dict[str, str]] = {}
    for doctype, names in by_doctype.items():
        ok[doctype] = await readable(viewer, doctype, sorted(names))
    return {f for f, tag in tagged.items() if tag.name in ok.get(tag.doctype, {})}


async def surely_unreadable(viewer: Viewer, tagged: dict[str, record_docs.RecordTag]) -> set[str]:
    """The tagged documents (filenames) whose record the ERP answered
    ``viewer`` may not read (or doesn't exist): never one whose check
    couldn't be made. For the principal's release of tags, which must not
    open documents because the ERP was unreachable."""
    by_doctype: dict[str, set[str]] = {}
    for tag in tagged.values():
        by_doctype.setdefault(tag.doctype, set()).add(tag.name)
    no: dict[str, set[str]] = {}
    for doctype, names in by_doctype.items():
        ok, answered = await _checked(viewer, doctype, sorted(names))
        no[doctype] = answered - set(ok)
    return {f for f, tag in tagged.items() if tag.name in no.get(tag.doctype, set())}


async def search(viewer: Viewer, doctype: str, text: str) -> list[str] | None:
    """Up to SEARCH_LIMIT names of ``doctype`` that start with ``text``, as
    ``viewer`` may read them; None when the search couldn't be made."""
    if doctype not in record_docs.TAG_DOCTYPES or not valid_search_text(text):
        return []
    rows = await _ask(viewer, search_arguments(doctype, text))
    if rows is None:
        return None
    names = [r.get("name") for r in rows]
    return [n for n in names if isinstance(n, str) and record_docs.valid_record_name(n)][:SEARCH_LIMIT]


# --------------------------------------------------------------------------- #
# Who is asking
# --------------------------------------------------------------------------- #


def _person_ok(person: Any) -> bool:
    """An active team member with an email, never a demo person."""
    from openexecutive.people.demo import is_demo_person

    pid = getattr(person, "id", None)
    return (
        person is not None and isinstance(pid, int) and not isinstance(pid, bool)
        and getattr(person, "active", False) is True and getattr(person, "kind", "") == "team"
        and bool((getattr(person, "email", "") or "").strip())
        and not getattr(person, "demo", False) and not is_demo_person(pid)
    )


def request_viewer(request: Any) -> Viewer | None:
    """Who a Knowledge page request may check records as, or None: the
    person the request resolves to, an active, non-demo team member with an
    email, verified as themselves (``erpnext_caller.verified_as``): the
    principal as Home's reads are, a teammate only by their own signed
    sign-in, never the operator acting for a teammate or local login's open
    mode. Never for a host origin's request. Never raises."""
    try:
        from openexecutive.api import caller as api_caller
        from openexecutive.orchestrator.erpnext_caller import verified_as
        from openexecutive.people.store import get_person

        if api_caller.from_host(request):
            return None
        who = api_caller.caller(request)
        pid = api_caller.person_id_for(who)
        person = get_person(pid) if pid is not None else None
        if not _person_ok(person):
            return None
        email = str(getattr(person, "email", "") or "").strip().lower()
        if not verified_as(person, email, who):
            return None
        return Viewer(email, person=person, caller=who, principal=getattr(person, "is_principal", False) is True)
    except Exception:
        logger.warning("record_check: who is asking couldn't be checked", exc_info=True)
        return None


def lookup_turn(session: Any) -> bool:
    """Whether ``session``'s turn is a person's own, on which tagged
    documents are read through their record (``documents_about``) and a
    tagged document may be read by name. Plain code, true only when all of
    these hold:

    - ``ERPNEXT_RECORD_TAGS`` is on, and per-person access is
      (``ERPNEXT_CALLER_PRIVATE_KEY``);
    - no code marker and no route turn is bound
      (``erpnext_caller.any_marker_bound``, ``route_turn``);
    - the session is attended, and is none of: ERPNext's panel, a host
      origin's page, another AI app's turn, a run a teammate queued, a demo
      person's turn, an email turn or a replay;
    - the conversation is private to the speaker, the principal's included;
    - ``caller_for`` signs the turn as a ``user``.

    Never raises; fails closed."""
    try:
        from openexecutive.orchestrator import erpnext_caller

        if session is None or not record_docs.switch_on() or not erpnext_caller.signing_setting():
            return False
        if erpnext_caller.any_marker_bound() or erpnext_caller.route_turn_kind():
            return False
        if getattr(session, "unattended", False) is not False:
            return False
        if any(
            getattr(session, flag, False) is not False
            for flag in ("from_host", "from_mcp_client", "demo_caller", "replay", "sender_off_team",
                         "private_to_principal")
        ):
            return False
        if getattr(session, "erpnext_panel_email", "") or getattr(session, "email_from", ""):
            return False
        if str(getattr(session, "origin_channel", "") or "").strip().lower() in ("email", "erpnext"):
            return False
        if getattr(session, "run_for_person_id", None) is not None:
            return False
        from openexecutive.memory.history_chat import private_chat

        if not private_chat(session):
            return False
        return erpnext_caller.caller_for(session).kind == "user"
    except Exception:
        return False


def turn_viewer(session: Any) -> Viewer | None:
    """Who a turn's checks run as (the turn's own caller), when
    ``lookup_turn`` allows it; else None."""
    if not lookup_turn(session):
        return None
    try:
        from openexecutive.orchestrator import erpnext_caller

        caller = erpnext_caller.caller_for(session)
    except Exception:
        return None
    return Viewer(caller.email) if caller.kind == "user" and caller.email else None


async def turn_may_read_document(filename: str) -> bool:
    """Whether the turn in progress may read company document ``filename``
    by name (``read_document``, a Python job): yes for an untagged one; a
    tagged one only on a ``lookup_turn`` whose caller may read its record.
    Fails closed: tags that can't be read answer no."""
    try:
        row = record_docs.get_row(filename)
    except Exception:
        logger.warning("record_check: the tags couldn't be read; refusing %r", filename, exc_info=True)
        return False
    if row is None or row.tag is None:
        return True
    from openexecutive.orchestrator.schedule_tools import current_session

    viewer = turn_viewer(current_session.get())
    if viewer is None:
        return False
    return await may_read(viewer, row.tag.doctype, row.tag.name)
