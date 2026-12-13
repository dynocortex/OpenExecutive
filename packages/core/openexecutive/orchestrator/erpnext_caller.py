"""Who is asking ERPNext: the signed caller on every ``erpnext__*`` call.

ERPNext phase 2 (design: oe_connector's ``docs/erpnext-integration.md``,
"Identity and permissions"). The gateway reaches oe_connector as one service
user, so on its own every call would see what that user sees. With
``ERPNEXT_CALLER_PRIVATE_KEY`` set, the gateway adds a signed assertion of
who is asking to each call's arguments, after every gate has passed and long
after the model built the call; oe_connector checks it and runs the call as
that person's ERPNext user, with their roles and user permissions.

**Who is asking** (``caller_for``), from the turn's session only, never from
anything the model or the message says:

- the principal speaking on a surface that proved it
  (``content_trust.principal_speaking``), named by their People email, as
  in phase 1: what they see is theirs to share;
- a rostered teammate on a surface that verified them
  (``people_tools.teammate_on_verified_surface``), only in a conversation
  nobody else reads (``memory.history_chat.private_chat``: the web chat, a
  Slack or Discord DM, a Telegram chat), so their ERPNext view never lands
  in a shared thread; in the web chat only under signed callers
  (``api.caller.signing_on``), since without them the signed-in email is
  whatever the holder of the shared secret sends;
- on a turn a host origin's page sent (``Session.from_host``, the desk's
  own Chats), the person signed in to this app, under signed callers only,
  in a conversation nobody else reads: from the session's signed caller,
  never from anything the page or the model says (``_host_caller``; the
  by design). Only ERPNext's reads reach this
  (``schedule_tools.host_allows_erpnext_read``);
- the person in ERPNext's own "Ask the Dynocortex" panel
  (``Session.erpnext_panel_email``, set only by integrations/erpnext_panel.py
  from an assertion oe_connector signed): asked as that same ERPNext user,
  whose word ERPNext already is;
- the morning brief's own ERP NUMBERS runs (``brief_run``, set only by
  ``briefing.erp_numbers`` around the gateway calls it makes itself, never
  by the model): ``service``, which oe_connector holds to the reports its
  operator lists. Their audience is fixed, the principal;
- a supplier's own agent over A2A (``supplier_run``, set only by
  integrations/erpnext_a2a.py around its narrow agent, for the supplier whose
  registered key signed the request): ``supplier``, ``sub`` the Supplier's
  name in ERPNext, never anything the model or the message says. oe_connector
  holds it to that supplier's own documents (its mcp/suppliers.py);
- anyone else is refused here, before ERPNext is asked. That includes every
  other run nobody is watching (``Session.unattended``): a scheduled
  follow-up's text and recipient come from whoever scheduled it, so signing
  it as the service user would hand them the service user's view.

**The assertion** is ``v1.<payload>.<signature>``, the format of
``api.caller_signing``: base64url JSON claims ``{args, aud, exp, iat, jti,
kid, kind, sub, tool}`` signed with Ed25519 over ``v1.<payload>``. It is good
for one call: that tool, those exact arguments (``args`` is the SHA-256 of
their canonical JSON), ``LIFETIME_S`` seconds, and its ``jti`` once. It rides
in the arguments as ``ASSERTION_ARG``, since extensible-mcp sends a URL
server one fixed Bearer token and no per-call header; oe_connector removes it
before anything else reads the arguments. The model never sees it: it is
added to the copy sent downstream, and any value the model wrote there is
replaced.

**Drafts** (phase 4, ``integrations.erpnext_drafts``). oe_connector's
``draft_*`` tools (``draft_check`` and the ones that insert a draft) need a
``user`` assertion that also carries ``purpose: "draft"``. The gateway signs
one only inside a marker set by code, never by the model, bound to one tool
and the digest of its exact arguments:

- ``draft_check_run``: the proposal path validating a draft for its card,
  asked as the turn's own caller (``caller_for``), ``draft_check`` only;
- ``draft_check_as``: a person's own verified tap preparing the card an
  ERPNext alert suggests, or the follow-up ToDo of their own missed promise
  (``integrations.erpnext_promise_cards.follow_up``), ``draft_check`` only,
  asked as that person (an API request, with no session);
- ``draft_recheck_as``: the card list reading a waiting credit-raise card
  again for its approver (``integrations.erpnext_credit.recheck``), or a
  flagged Dunning card on its approver's own POST
  (``integrations.erpnext_card_keep_up.recheck``), each after
  ``verified.caller_refusal`` proved the viewer is that approver,
  ``draft_check`` only, asked as them (an API request, with no session);
- ``draft_executor_run``: the card executor carrying out an approved card,
  asked as the approver it names (an API request, with no session);
- ``draft_check_for_job``: a watch job's runner checking one of its draft
  cards before leaving it, ``draft_check`` only, asked as the job's reviewer
  with nobody watching (``DraftCall.unattended``). Its arguments must be
  exactly what the job's ``check_fields`` builds; it is refused under a
  session or any other marker (a watch read's too), without the caller key,
  and past the day's cap (two runs' worth of the job's ``card_cap_day``
  plus 2 retries, counted in ``watch_days`` so a restart never resets it); the
  gateway re-reads the reviewer from People when it signs, and refuses the
  call under a session or a watch read, or for any tool but ``draft_check``.

Any other ``erpnext__draft*`` call is refused in the gateway
(``mcp_gateway._check_erpnext_draft``).

**Watch jobs** (phase 0's S5, ``openexecutive.watch``). A job's runner sets
``watch_run(job, tool, arguments)`` around each of its reads: bound to a job
that is registered and on, to one of the tools it lists, and to the digest of
that call's exact arguments, which must fit the read's listed shape. It is
refused while a turn's session is bound or any other marker is set, and
without ``ERPNEXT_CALLER_PRIVATE_KEY`` (``watch-needs-keys``): a job never
takes the brief's unsigned service path. Inside it ``caller_for`` answers
``watch`` with ``sub`` the job's id before any session logic; oe_connector
holds the call to the job's listed reads. A draft tool is never signed as
``watch`` (``mint``).

**Home's reads as a person.** ``proposed_rules_as`` marks Home's one read
of what waits for the principal. ``party_brief_as`` marks a person's own
read for a meeting's one-pager (``party_brief``) or their search for its
party (``find_parties``), from their own request on the meeting's page:
one call, those exact arguments, as their own ``user``, with no turn and no
other marker, for an active, non-demo team member the request is verified
as (``verified.caller_refusal``; a teammate by their own signed sign-in).
The gateway reads them again from People when it signs, and signs one call
under it.

**Promise checks** (``integrations.erpnext_promises``). Recording a promise
a customer or supplier made, and checking it later, reads its one ERPNext
document as the person who recorded it, in their own verified request with
no turn. ``promise_check_as`` covers exactly one ``erpnext__get_record`` or
``erpnext__list_records`` call with exactly those arguments, once, as that
person's own ``user`` caller, on a Sales Invoice, Purchase Order or Purchase
Receipt only. It is refused under a turn or beside any other marker, for a
demo person and anyone not an active team member with an email, without
``ERPNEXT_CALLER_PRIVATE_KEY``, while ``ERPNEXT_PROMISES`` doesn't cover the
person, unless the request's API caller is verified as that person
(``delegation.verified.caller_refusal``), and for a teammate unless signed
sign-ins are on and that caller is their own ``user``. The gateway lets only
those two reads on those DocTypes through under it, and checks the person
and the caller again when it signs.

**Record checks** (``knowledge.record_check``). A company document tagged
to an ERPNext record is listed, opened, deleted or uploaded over on the
Knowledge page only for someone who may read that record, asked as them.
``record_check_as`` covers exactly one ``erpnext__list_records`` call with
exactly those arguments (a check of up to 20 names of a tag DocType, or the
tag picker's search, as ``record_check.arguments_fit`` builds them), once,
as that person's own ``user`` caller, with no turn and no other marker. It
is refused while ``ERPNEXT_RECORD_TAGS`` is off, for a demo person and
anyone not an active team member with an email, without
``ERPNEXT_CALLER_PRIVATE_KEY``, on a host origin's request, and unless the
request's API caller is verified as that person (``verified_as``: a
teammate only by their own signed sign-in). Every other marker refuses
beside it, and it beside them. The gateway lets only that one read through
under it, and checks the person, the caller and the switch again when it
signs. In a person's own turn the same read runs as the turn's own caller,
with no marker (``record_check.lookup_turn``).

**Attachments read as evidence** (``orchestrator.erpnext_attachments``). A
person reads a document attached to an ERPNext record
(``erpnext__read_attachment``) only on their own turn (``evidence_turn``):
signed as a ``user``, the principal or a verified teammate, in a
conversation private to them, never by email, on ERPNext's panel, a host
page's turn, another AI app's, a demo person's, a queued or unattended run,
inside a script, or under any code marker, and only with
``ERPNEXT_ATTACHMENT_READS`` on. The gateway signs that call with ``purpose:
"evidence"``, and ``mint`` signs that purpose only for a ``user`` and that one
tool, once it has asserted again, from the markers the panel, host and AI-app
routes bind at their entry (``route_turn``), that none of those turns is in
progress, and read from the stores themselves that a turn is bound, the
person is on the roster and no demo person, and the conversation is shared
with nobody and no host page wrote in it. The invoice-capture job's own read of the same tool keeps its
``watch`` path, with no purpose.

**A customer's or supplier's story** (``orchestrator.party_story``). A
person reads what is going on with one party (``erpnext__party_activity``,
``STORY_TOOL``) only on their own private turn in this app's own web
Conversations (``story_turn``), with ``ERPNEXT_PARTY_STORY`` on: never on
ERPNext's panel, a host page's turn (the desk's own Conversations screen is
one), a chat app (Slack, Discord, Telegram, Google Chat), by email, in a
conversation others read (the principal's included), on a demo person's
turn, another AI app's, a queued or unattended run, inside a script, or
under any code marker. The gateway signs that call with ``purpose:
"story"``, and ``mint`` signs that purpose only for a ``user`` and that one
tool, after the same independent checks as the evidence purpose: the route
marks (``route_turn``), the switch, and its own reads of the stores.

**A person's own file of ERP rows** (``orchestrator.erp_files``).
oe_connector's ``export_rows`` (``EXPORT_TOOL``) needs a ``user`` assertion
with ``purpose: "export"``, and the gateway signs one only inside
``export_run``, a marker the ``erp_file`` tool's code sets on the person's
own turn (``export_turn``: the principal, or under ``ERPNEXT_FILES=all`` a
verified teammate, in a conversation private to them; never the panel, a
host page, another AI app, an email, a demo person, a queued or unattended
run, a script, a workflow or beside another marker). It covers the start
with exactly its marked arguments (once more if the staged export expired)
and then one call per chunk of the export its code bound. ``mint`` signs the
export purpose only for those calls, under its own checks: the marker for
exactly that call and caller, the person read again from People, the
switch, the pin, the route marks, and the turn and the stores read again;
and it refuses ``export_rows`` under any other purpose. Nothing of it
reaches the ERP before the pin pair lands (``export_awaiting_pin``).

**Approval limits** (``integrations.erpnext_rules``). A person asks for an
approval limit in plain words; it becomes one ERP Authorization Rule,
proposed for another System Manager to turn on. oe_connector's
``rule_check`` (``RULE_CHECK_TOOL``) and ``propose_approval_rule``
(``APPROVAL_RULE_TOOL``) need a ``user`` assertion with ``purpose:
"rule"``, and the gateway signs one only inside a marker code sets, never
the model, bound to one tool and the digest of its exact arguments:

- ``rule_check_run``: the tool's own check, on the person's own turn, as the
  turn's own caller, ``rule_check`` only;
- ``rule_card_run``: the card's executor, on the person's own verified tap in
  this app (never a host origin's page), with no turn,
  ``propose_approval_rule`` only.

Both are refused beside any other marker, inside a route turn, a script or a
workflow, with ``ERPNEXT_APPROVAL_RULES`` off, without per-person access, and
while either tool is unpinned (``rule_cards_awaiting_pin``). Each is good
for one call. ``mint`` signs the rule purpose only for those two calls, under
its own checks: the marker for exactly that call and caller, the person read
again from People, the switch, the route marks, and on the turn the turn's
own caller in a conversation private to them, read from the stores.
``propose_rule`` (a Bank Transaction Rule) stays the bank-rules job's alone
(``proposal_for_job``).
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from openexecutive.api.caller_signing import load_private_key

logger = logging.getLogger(__name__)

# Kept in step with oe_connector/caller.py (its tests use the same vectors).
VERSION = "v1"
AUDIENCE = "oe_connector"
LIFETIME_S = 60
ASSERTION_ARG = "_oe_caller"
# The claim oe_connector requires on every draft tool (its caller.py).
PURPOSE_DRAFT = "draft"
# The claim oe_connector requires on a person's read of a record's attachment
# (its caller.py); signed only for EVIDENCE_TOOL (``mint``).
PURPOSE_EVIDENCE = "evidence"
EVIDENCE_TOOL = "erpnext__read_attachment"
# The claim oe_connector requires on a person's read of one customer's or
# supplier's story (its caller.py); signed only for STORY_TOOL (``mint``).
PURPOSE_STORY = "story"
STORY_TOOL = "erpnext__party_activity"
# The claim oe_connector requires on a person's own export of ERP rows into a
# file (its caller.py; the shared vector,
# tests/fixtures/erpnext/export_rows_vector.json). Signed only inside
# ``export_run``, for the calls its marker names (``mint``).
PURPOSE_EXPORT = "export"
EXPORT_TOOL = "erpnext__export_rows"
# The vector's bounds on export_rows' arguments.
EXPORT_TEXT_MAX = 140
EXPORT_FIELDS_MAX = 30
EXPORT_ID = re.compile(r"[A-Za-z0-9_-]{22,64}")
_EXPORT_DOCTYPE_KEYS = frozenset({"doctype", "fields", "filters", "order_by"})
_EXPORT_REPORT_KEYS = frozenset({"report_name", "filters", "columns"})
_EXPORT_CHUNK_KEYS = frozenset({"export_id", "chunk"})
# One export's starts under one marker: the first, and once more when the
# staged export expired before every chunk was fetched.
EXPORT_STARTS = 2
# Every oe_connector draft tool starts with this (normalized gateway names).
# Matched as a prefix, so a draft tool oe_connector adds later is gated here
# with no list to keep in step. Whether a tool writes is ``is_erpnext_write``.
DRAFT_TOOL_PREFIX = "erpnext__draft"
DRAFT_CHECK_TOOL = "erpnext__draft_check"
# oe_connector's writes whose names aren't a draft's: inert proposed rules
# for a System Manager to turn on. propose_rule, a Bank Transaction Rule, is
# the bank-rules job's (watch.jobs.bank_rules), only under its own marker
# (``proposal_for_job``); propose_approval_rule, an Authorization Rule, an
# approval-limit card's, only under ``rule_card_run``. Never a turn's.
PROPOSE_RULE_TOOL = "erpnext__propose_rule"
APPROVAL_RULE_TOOL = "erpnext__propose_approval_rule"
ERPNEXT_PROPOSAL_TOOLS = frozenset({PROPOSE_RULE_TOOL, APPROVAL_RULE_TOOL})
# A person's approval limit (integrations.erpnext_rules): oe_connector's
# rule_check and propose_approval_rule need this claim (its caller.py; the shared vector,
# tests/fixtures/erpnext/rule_check_vector.json). Signed only inside
# rule_check_run or rule_card_run, for exactly their call (``mint``).
PURPOSE_RULE = "rule"
RULE_CHECK_TOOL = "erpnext__rule_check"
RULE_TOOLS = frozenset({RULE_CHECK_TOOL, APPROVAL_RULE_TOOL})
# The vector's transactions: the seven DocTypes an Authorization Rule covers.
RULE_TRANSACTIONS = (
    "Sales Order",
    "Purchase Order",
    "Quotation",
    "Delivery Note",
    "Sales Invoice",
    "Purchase Invoice",
    "Purchase Receipt",
)
RULE_TEXT_MAX = 140
RULE_AMOUNT_MAX = 1_000_000_000
_RULE_CHECK_KEYS = frozenset({"company", "transaction", "at_or_above", "currency", "approving_role"})
_RULE_CHECK_REQUIRED = frozenset({"company", "transaction", "at_or_above", "approving_role"})
_RULE_PROPOSE_KEYS = frozenset({"company", "transaction", "at_or_above", "approving_role", "expected_fingerprint"})
_RULE_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_RULE_CURRENCY = re.compile(r"[A-Z]{3}")


# oe_connector's refusal of a record, a DocType or a report the caller can't
# see, as its tools write it: "Permission denied: this ERPNext user cannot
# read Project 'PROJ-0217'" (records, attachments, common), "… (this ERPNext
# user cannot read it)" (history, answer_check), "… this ERPNext user can't
# read." (customer_record), "This ERPNext user can't read payments, …"
# (bank_changes), "… cannot run 'Stock Ledger'" (reports). Any case.
_THIS_USER_CANNOT = re.compile(r"\b(this) ERPNext user (?:cannot|can't) (read|run)\b", re.IGNORECASE)


def in_askers_words(text: str, caller: ErpnextCaller | None) -> str:
    """An ERPNext result's refusals in words about the person asking, when
    the call ran as them (a ``user`` caller): "this ERPNext user cannot read
    Project 'X'" becomes "the asker's own access doesn't include Project
    'X'". The model repeated oe_connector's words to the person ("this
    ERPNext user has no permission", where-is-my-order step 4, Nov 17,
    2026): they name the system, which a branded desk never does, and the
    user is the person themselves. Any other caller (the service user, a
    watch job, a supplier) keeps the text as it is: there the refused user
    is the install's, not theirs."""
    if caller is None or caller.kind != "user" or "erpnext user" not in text.lower():
        return text

    def words(m: re.Match[str]) -> str:
        said = "the asker's own access " + (
            "doesn't include" if m.group(2).lower() == "read" else "doesn't let them run"
        )
        # "This ERPNext user can't read payments" opens a sentence.
        return said[0].upper() + said[1:] if m.group(1)[0].isupper() else said

    return _THIS_USER_CANNOT.sub(words, text)


def is_erpnext_write(normalized: str) -> bool:
    """Whether a normalized gateway name is one of oe_connector's writes:
    every ``erpnext__draft*`` tool (by prefix, so one added later is a write
    too) and the proposal tools. Every place that tells a read from a write
    asks this, never the prefix alone."""
    return normalized.startswith(DRAFT_TOOL_PREFIX) or normalized in ERPNEXT_PROPOSAL_TOOLS


def erpnext_write_tools() -> frozenset[str]:
    """``ERPNEXT_WRITE_TOOLS``: the pinned tools that write, as gateway names
    (every pinned ``draft*`` tool, and the proposal tools)."""
    from openexecutive.orchestrator.erpnext_tool_pin import TOOL_DIGESTS

    return frozenset(name for name in (f"erpnext__{bare}" for bare in TOOL_DIGESTS) if is_erpnext_write(name))

ErpnextCallerKind = Literal["user", "service", "supplier", "watch"]
# oe_connector's watch.JOB_ID (watch.registry.JOB_ID is the same pattern).
WATCH_JOB_ID = re.compile(r"[a-z0-9-]{1,40}")

# Set only by briefing.erp_numbers, around the report runs it makes itself.
_brief_run: ContextVar[bool] = ContextVar("erpnext_brief_run", default=False)


@contextmanager
def brief_run() -> Iterator[None]:
    """Mark the ERPNext calls made inside as the principal's morning brief's
    own fixed report runs (``service``). Code only: no tool sets it."""
    token = _brief_run.set(True)
    try:
        yield
    finally:
        _brief_run.reset(token)


def in_brief_run() -> bool:
    return _brief_run.get()


# Set only by integrations.erpnext_oversight, around its own audit call.
_oversight_run: ContextVar[bool] = ContextVar("erpnext_oversight_run", default=False)


@contextmanager
def oversight_run() -> Iterator[None]:
    """Mark the ERPNext call made inside as the principal's oversight export
    asking what became of its drafts (``service``; the gateway lets only
    ``erpnext__audit_drafts`` through then). Code only: no tool sets it."""
    token = _oversight_run.set(True)
    try:
        yield
    finally:
        _oversight_run.reset(token)


def in_oversight_run() -> bool:
    return _oversight_run.get()


# Set only by orchestrator.answer_check, around its own context call.
_answer_check_run: ContextVar[bool] = ContextVar("erpnext_answer_check_run", default=False)


@contextmanager
def answer_check_run() -> Iterator[None]:
    """Mark the ERPNext call made inside as the answer check's own read of
    the site's formats and field types (oe_connector's
    ``answer_check_context``; the gateway lets only that tool through then,
    and refuses it anywhere else). It keeps the turn's own caller: a person,
    or the morning brief's ``service``. Code only: no tool sets it."""
    token = _answer_check_run.set(True)
    try:
        yield
    finally:
        _answer_check_run.reset(token)


def in_answer_check_run() -> bool:
    return _answer_check_run.get()


# Set only by integrations.erpnext_authority, around its one may_decide call:
# the digest of that call's exact arguments.
_authority_call: ContextVar[str | None] = ContextVar("erpnext_authority_call", default=None)
AUTHORITY_TOOL = "erpnext__may_decide"


@contextmanager
def authority_run(arguments: dict[str, Any]) -> Iterator[None]:
    """Mark the one ``erpnext__may_decide`` call with exactly ``arguments``
    that OpenExecutive's own lookup makes (``service``: the caller names no
    one; the person asked is an argument, from a People row in code). The
    gateway lets that tool through only inside it, and nothing else inside
    it. Never inside a watch read or another marker. Code only: no tool sets
    it."""
    if _watch_call.get() is not None or other_marker_bound():
        raise ValueError("a who-decides read runs on its own, inside no other run")
    if not signing_setting():
        # Always a signed `service` call: never the principal's unsigned path.
        raise ValueError("a who-decides read needs the caller key")
    token = _authority_call.set(arguments_digest(arguments))
    try:
        yield
    finally:
        _authority_call.reset(token)


def authority_call_for(tool: str, arguments: dict[str, Any]) -> bool:
    """Whether the lookup's marker covers exactly this call (normalized
    ``tool``, the arguments without any assertion)."""
    digest = _authority_call.get()
    return digest is not None and tool == AUTHORITY_TOOL and digest == arguments_digest(arguments)


def in_authority_run() -> bool:
    return _authority_call.get() is not None


# Set only by integrations.erpnext_a2a, around its narrow agent's turn: the
# Supplier whose registered key signed the request.
_supplier_run: ContextVar[str] = ContextVar("erpnext_supplier_run", default="")
# oe_connector's own bound on a supplier caller's `sub` (its caller.py).
MAX_SUPPLIER_LEN = 140


def valid_supplier(name: object) -> bool:
    """Whether ``name`` is a Supplier name oe_connector takes as ``sub``."""
    return (
        isinstance(name, str)
        and 0 < len(name) <= MAX_SUPPLIER_LEN
        and name == name.strip()
        and name.isprintable()
    )


@contextmanager
def supplier_run(supplier: str) -> Iterator[None]:
    """Mark the ERPNext calls made inside as answering ``supplier``'s own
    agent over A2A (``supplier``; the gateway lets only the supplier tools
    through then, and nothing else). Code only: no tool sets it."""
    if not valid_supplier(supplier):
        raise ValueError("a supplier caller is named by its Supplier in ERPNext")
    token = _supplier_run.set(supplier)
    try:
        yield
    finally:
        _supplier_run.reset(token)


def in_supplier_run() -> str:
    """The Supplier this A2A turn answers, or "" outside one."""
    return _supplier_run.get()


# Which kind of turn a route is answering, bound by the route itself at its
# entry, never by a session flag or a tool: ERPNext's panel
# (integrations.erpnext_panel), a host origin's page (the web chat route, for
# a request that itself came from a host origin, api.caller.from_host, or a
# conversation the store says a host page wrote in; never from
# Session.from_host) or another AI app (mcp_server). ``mint`` reads it to
# refuse the evidence purpose on such a turn, whatever ``evidence_turn``
# said, so one faulty check can't sign it there.
ROUTE_PANEL = "panel"
ROUTE_HOST = "host"
ROUTE_AI_APP = "ai_app"
_ROUTE_KINDS = frozenset({ROUTE_PANEL, ROUTE_HOST, ROUTE_AI_APP})
_route_turn: ContextVar[str] = ContextVar("erpnext_route_turn", default="")


@contextmanager
def route_turn(kind: str) -> Iterator[None]:
    """Mark the turn a route answers inside as ``kind`` (``ROUTE_PANEL``,
    ``ROUTE_HOST`` or ``ROUTE_AI_APP``). Saved and put back rather than reset
    by token, as ``schedule_tools.set_session`` is, so it holds across the web
    chat stream's task hops. Code only: no tool sets it."""
    if kind not in _ROUTE_KINDS:
        raise ValueError("a route turn is the panel's, a host page's or an AI app's")
    previous = _route_turn.get()
    _route_turn.set(kind)
    try:
        yield
    finally:
        _route_turn.set(previous)


def route_turn_kind() -> str:
    """The route turn in progress (``route_turn``), or "" for none."""
    return _route_turn.get()


# Set by the chat loop around each call a run_script program makes: a
# script gets ERPNext's results as raw JSON, unlabelled, so a record's
# attachment is never read from one (``evidence_turn``).
_script_call: ContextVar[bool] = ContextVar("erpnext_script_call", default=False)


@contextmanager
def script_calls() -> Iterator[None]:
    """Mark the gateway calls made inside as a script's. Code only."""
    token = _script_call.set(True)
    try:
        yield
    finally:
        _script_call.reset(token)


def in_script_call() -> bool:
    return _script_call.get()


# Set by a workflow step around each gateway call it makes (its own, or its
# script's: workflows.action_step._dispatch), and by the reflection pass
# around its own (workflows.executive_reflection._with_lead_tools). A step's
# result goes into the run's later steps and its report, and the pass acts
# on what it reads unattended, so a person's own-turn reads (a record's
# attachment, a party's story) are never made from either.
_workflow_call: ContextVar[bool] = ContextVar("erpnext_workflow_call", default=False)


@contextmanager
def workflow_calls() -> Iterator[None]:
    """Mark the gateway calls made inside as a workflow step's. Code only."""
    token = _workflow_call.set(True)
    try:
        yield
    finally:
        _workflow_call.reset(token)


def in_workflow_call() -> bool:
    return _workflow_call.get()


@dataclass(frozen=True)
class ErpnextCaller:
    kind: ErpnextCallerKind
    # The asker's email, lowercased; "" for ``service`` and ``supplier``.
    email: str = ""
    # The Supplier's name in ERPNext, for ``supplier`` only.
    supplier: str = ""
    # The job's id, for ``watch`` only.
    job: str = ""


@dataclass(frozen=True)
class DraftCall:
    """One draft call code is about to make: the gateway tool, the digest of
    its exact arguments, and who it runs as (None: the turn's own caller).
    ``unattended``: a watch job's check (``draft_check_for_job``), for
    ``job``, as its reviewer ``person_id``, with nobody watching."""

    tool: str
    digest: str
    caller: ErpnextCaller | None = None
    unattended: bool = False
    job: str = ""
    person_id: int | None = None


_draft_call: ContextVar[DraftCall | None] = ContextVar("erpnext_draft_call", default=None)


@contextmanager
def _marked(call: DraftCall) -> Iterator[None]:
    held = _draft_call.get()
    if held is not None and held.unattended:
        # A job's check never has another draft marker set inside it.
        raise ValueError("no draft marker inside a watch job's check")
    if _record_check.get() is not None:
        # A record check makes its one read and nothing else.
        raise ValueError("no draft marker inside a record check")
    token = _draft_call.set(call)
    try:
        yield
    finally:
        _draft_call.reset(token)


def draft_check_run(arguments: dict[str, Any]) -> Any:
    """Mark the one ``erpnext__draft_check`` call with exactly ``arguments``
    that the proposal path makes to fill in its card. Code only."""
    return _marked(DraftCall(DRAFT_CHECK_TOOL, arguments_digest(arguments)))


def draft_check_as(arguments: dict[str, Any], email: str) -> Any:
    """Mark the one ``erpnext__draft_check`` call with exactly ``arguments``
    that a person's own verified tap makes, asked as ``email`` with no turn:
    preparing the card an ERPNext alert suggests
    (``integrations.erpnext_alert_drafts``) or the follow-up of their own
    missed promise (``integrations.erpnext_promise_cards``), after
    ``verified.caller_refusal`` proved the tapper is that person. Code only."""
    asker = email.strip().lower()
    if "@" not in asker:
        raise ValueError("a draft is checked as a person's own ERPNext user")
    return _marked(DraftCall(DRAFT_CHECK_TOOL, arguments_digest(arguments), ErpnextCaller("user", asker)))


def draft_check_for_approver(arguments: dict[str, Any], approver_email: str) -> Any:
    """Mark the one ``erpnext__draft_check`` call with exactly ``arguments``
    that a credit raise makes as the approver chosen for it, before a card is
    left for someone other than the tapper (``integrations.erpnext_credit``,
    with who decides read from ERPNext's rules): so the card shows only what
    ERPNext gives its approver. Inside the tapper's verified request; reads,
    never writes. Code only."""
    email = approver_email.strip().lower()
    if "@" not in email:
        raise ValueError("a draft is checked as the approver's own ERPNext user")
    return _marked(DraftCall(DRAFT_CHECK_TOOL, arguments_digest(arguments), ErpnextCaller("user", email)))


def draft_recheck_as(arguments: dict[str, Any], approver_email: str) -> Any:
    """Mark the one ``erpnext__draft_check`` call with exactly ``arguments``
    that reads a waiting card again as its approver ``approver_email``, with
    no turn: a credit raise on the card list
    (``integrations.erpnext_credit.recheck``) or a flagged Dunning card on
    its approver's POST (``integrations.erpnext_card_keep_up.recheck``), only
    after ``verified.caller_refusal`` proved the viewer is that approver. It reads
    and never writes: draft_check saves nothing. Code only."""
    email = approver_email.strip().lower()
    if "@" not in email:
        raise ValueError("a card is read again as its approver's own ERPNext user")
    return _marked(DraftCall(DRAFT_CHECK_TOOL, arguments_digest(arguments), ErpnextCaller("user", email)))


def draft_executor_run(tool: str, arguments: dict[str, Any], approver_email: str) -> Any:
    """Mark the one draft call (``tool`` with exactly ``arguments``) the card
    executor makes for an approved card, run as ``approver_email``. Code only."""
    email = approver_email.strip().lower()
    # A draft tool only: of oe_connector's writes (is_erpnext_write), a
    # proposal is a watch job's alone (proposal_for_job), never a card's.
    if (
        "@" not in email or not is_erpnext_write(tool) or tool in ERPNEXT_PROPOSAL_TOOLS
        or not tool.startswith(DRAFT_TOOL_PREFIX + "_") or tool == DRAFT_CHECK_TOOL
    ):
        raise ValueError("a draft is created by a draft tool, as the person who approved it")
    return _marked(DraftCall(tool, arguments_digest(arguments), ErpnextCaller("user", email)))


class JobCheckRefused(Exception):
    """A job's check that may not be marked; ``reason`` is a short code for
    the run's record, the audit and the log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# A run's checks beyond its card cap, for a retry of a check that didn't answer.
JOB_CHECK_RETRIES = 2
DRAFT_CHECK_KEYS = frozenset({"operation", "doctype", "name", "fields"})


def job_check_cap(job: Any) -> int:
    """A job's checks a day, per job and day across its slots, restarts and
    workers (``watch_days.checks``): two runs' worth (a run and its one stale
    retry), each its card cap and JOB_CHECK_RETRIES."""
    return 2 * (int(job.card_cap_day) + JOB_CHECK_RETRIES)


def _take_job_check(job: Any, day: str) -> bool:
    """Count one of the job's checks for ``day`` in ``watch_days``, in one
    transaction; False past its cap or when the count can't be taken."""
    from openexecutive.watch.settings import take_day

    try:
        return take_day(job.id, day, "checks", 1, job_check_cap(job)) == 1
    except Exception:
        logger.warning("erpnext_caller: couldn't count job %s's check — refusing", job.id, exc_info=True)
        return False


def _reviewer_refusal(job_id: str, person_id: int | None, email: str) -> str | None:
    """Why ``person_id`` (asked as ``email``) can't have this job's card
    checked as them now, read from People and the job's row; None when they
    can: the job's current reviewer, on the team, active, not a demo person,
    not the principal, with that email."""
    from openexecutive.people.store import get_person
    from openexecutive.watch.settings import get_row

    if not isinstance(person_id, int) or isinstance(person_id, bool):
        return "job-check-reviewer"
    try:
        person = get_person(person_id)
        reviewer = get_row(job_id).reviewer_person_id
    except Exception:
        logger.warning("erpnext_caller: reviewer lookup for job %s failed — refusing", job_id, exc_info=True)
        return "job-check-reviewer"
    if (
        person is None or person.id != reviewer or not person.active or person.kind != "team"
        or person.demo or person.is_principal or _email_of(person) != email
    ):
        return "job-check-reviewer"
    return None


@contextmanager
def draft_check_for_job(
    job_id: str, arguments: dict[str, Any], email: str, *, person_id: int, day: str,
) -> Iterator[None]:
    """Mark the one ``erpnext__draft_check`` call with exactly ``arguments``
    a watch job's runner makes to check a card it will leave, asked as the
    job's reviewer (``person_id``, ``email``) with nobody watching. Code only:
    no tool sets it.

    Raises ``JobCheckRefused`` under a turn's session or any other marker (a
    watch read's included: it never nests), without per-person access, for a
    job that isn't registered and on or has no cards, unless ``arguments``
    are ``{operation, doctype, [name,] fields}`` with the fields exactly as
    the job's ``check_fields`` builds them (never ``asked_by`` or
    ``configured_by``: draft_check takes neither), unless the person is the
    job's current reviewer under that email, and past the day's cap
    (``job_check_cap``, counted in ``watch_days``)."""
    from openexecutive.orchestrator.schedule_tools import current_session
    from openexecutive.watch import registry
    from openexecutive.watch.settings import job_enabled

    if current_session.get() is not None:
        raise JobCheckRefused("job-check-in-turn")
    if other_marker_bound() or _watch_call.get() is not None:
        raise JobCheckRefused("job-check-with-other-marker")
    setting = signing_setting()
    if not setting:
        raise JobCheckRefused("job-check-needs-keys")
    try:
        load_private_key(setting)
    except ValueError:
        raise JobCheckRefused("key-malformed") from None
    job = registry.get(job_id)
    if job is None or job.check_fields is None:
        raise JobCheckRefused("job-check-unknown-job")
    if not job_enabled(job.id):
        raise JobCheckRefused("job-check-job-off")
    operation, doctype, fields = arguments.get("operation"), arguments.get("doctype"), arguments.get("fields")
    if (
        set(arguments) - DRAFT_CHECK_KEYS or not {"operation", "doctype", "fields"} <= set(arguments)
        or not isinstance(operation, str) or not isinstance(doctype, str) or not isinstance(fields, dict)
        or ("name" in arguments) == (operation == "create")
        or ("name" in arguments and not isinstance(arguments["name"], str))
        or job.check_fields(operation, doctype, fields, str(arguments.get("name") or "")) != fields
    ):
        raise JobCheckRefused("job-check-arguments")
    asker = email.strip().lower()
    if "@" not in asker:
        raise JobCheckRefused("job-check-reviewer")
    refused = _reviewer_refusal(job.id, person_id, asker)
    if refused is not None:
        raise JobCheckRefused(refused)
    # A day's checks, counted in the database: a restart never resets it, and
    # a check refused (its card's place given back) still counts.
    if not _take_job_check(job, day):
        raise JobCheckRefused("job-check-cap")
    token = _draft_call.set(DraftCall(
        DRAFT_CHECK_TOOL, arguments_digest(arguments), ErpnextCaller("user", asker),
        unattended=True, job=job.id, person_id=person_id,
    ))
    try:
        yield
    finally:
        _draft_call.reset(token)


def job_check_call() -> DraftCall | None:
    """The watch job's check being made (``draft_check_for_job``), or None."""
    call = _draft_call.get()
    return call if call is not None and call.unattended else None


def draft_marker_set() -> bool:
    """Whether any draft marker is set (a card's, a tap's, a job's check)."""
    return _draft_call.get() is not None


def job_check_refusal(call: DraftCall) -> str | None:
    """At call time, why a job's check may not be signed, or None: the
    reviewer read again from People (an email changed, or someone else
    reviews the job now, since the marker was set)."""
    if not call.unattended or call.caller is None or call.tool != DRAFT_CHECK_TOOL:
        return "job-check-tool"
    return _reviewer_refusal(call.job, call.person_id, call.caller.email)


def draft_call_for(tool: str, arguments: dict[str, Any]) -> DraftCall | None:
    """The marker covering exactly this call (normalized ``tool``, the
    arguments without any assertion), or None."""
    call = _draft_call.get()
    if call is None or call.tool != tool or call.digest != arguments_digest(arguments):
        return None
    return call


@dataclass(frozen=True)
class WatchCall:
    """One read a watch job's runner is about to make: the job, the gateway
    tool and the digest of its exact arguments."""

    job: str
    tool: str
    digest: str


_watch_call: ContextVar[WatchCall | None] = ContextVar("erpnext_watch_call", default=None)


class WatchRefused(Exception):
    """A watch marker that may not be set; ``reason`` is a short code for the
    run's record and the log, never ERPNext's text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def other_marker_bound() -> bool:
    """Whether any marker but a watch read's is set: the brief's, the
    oversight export's, a who-decides read's (``authority_run``), the
    answer check's, a supplier's, a draft's, a
    job's proposal, Home's read, a promise check's, a record check's, a
    person's export (``export_run``) or an approval limit's
    (``rule_check_run``, ``rule_card_run``)."""
    return bool(
        _brief_run.get()
        or _oversight_run.get()
        or _authority_call.get() is not None
        or _answer_check_run.get()
        or _supplier_run.get()
        or _draft_call.get() is not None
        or _proposal_call.get() is not None
        or _home_read.get() is not None
        or _promise_read.get() is not None
        or _record_check.get() is not None
        or _export_run.get() is not None
        or _rule_call.get() is not None
    )


def bound_besides_promise_read() -> bool:
    """Whether any marker but a promise check's is set (a watch read's and
    a record check's included)."""
    return bool(
        _brief_run.get()
        or _oversight_run.get()
        or _authority_call.get() is not None
        or _answer_check_run.get()
        or _supplier_run.get()
        or _draft_call.get() is not None
        or _proposal_call.get() is not None
        or _home_read.get() is not None
        or _watch_call.get() is not None
        or _record_check.get() is not None
        or _export_run.get() is not None
        or _rule_call.get() is not None
    )


def bound_besides_record_check() -> bool:
    """Whether any marker but a record check's is set (a watch read's and a
    promise check's included)."""
    return bool(
        _brief_run.get()
        or _oversight_run.get()
        or _authority_call.get() is not None
        or _answer_check_run.get()
        or _supplier_run.get()
        or _draft_call.get() is not None
        or _proposal_call.get() is not None
        or _home_read.get() is not None
        or _watch_call.get() is not None
        or _promise_read.get() is not None
        or _export_run.get() is not None
        or _rule_call.get() is not None
    )


def bound_besides_export() -> bool:
    """Whether any marker but a person's export (``export_run``) is set (a
    watch read's, a promise check's and a record check's included)."""
    return bool(
        _brief_run.get()
        or _oversight_run.get()
        or _authority_call.get() is not None
        or _answer_check_run.get()
        or _supplier_run.get()
        or _draft_call.get() is not None
        or _proposal_call.get() is not None
        or _home_read.get() is not None
        or _watch_call.get() is not None
        or _promise_read.get() is not None
        or _record_check.get() is not None
        or _rule_call.get() is not None
    )


def bound_besides_rule_call() -> bool:
    """Whether any marker but an approval limit's is set (a watch read's, a
    promise check's and a record check's included)."""
    return bool(
        _brief_run.get()
        or _oversight_run.get()
        or _authority_call.get() is not None
        or _answer_check_run.get()
        or _supplier_run.get()
        or _draft_call.get() is not None
        or _proposal_call.get() is not None
        or _home_read.get() is not None
        or _watch_call.get() is not None
        or _promise_read.get() is not None
        or _record_check.get() is not None
        or _export_run.get() is not None
    )


def any_marker_bound() -> bool:
    """Whether any code marker is set, a watch read's, a promise check's and
    a record check's included."""
    return other_marker_bound() or _watch_call.get() is not None


def _watch_today() -> date:
    from datetime import datetime

    from openexecutive.memory.workspace_settings import get_user_timezone

    return datetime.now(get_user_timezone()).date()


@contextmanager
def watch_run(job_id: str, tool: str, arguments: dict[str, Any], *, today: date | None = None) -> Iterator[None]:
    """Mark the one ERPNext read (gateway ``tool`` with exactly
    ``arguments``) a watch job's runner makes. Code only: no tool sets it.

    Raises ``WatchRefused`` when a turn's session or any other marker is
    bound, without per-person access, or unless ``job_id`` is registered and
    on and ``tool`` with ``arguments`` fits one of its listed reads
    (``today``, the run's day, bounds a ``$date``). It saves the marker it
    found and puts it back on exit, so it can't leak into what runs after."""
    from openexecutive.orchestrator.schedule_tools import current_session
    from openexecutive.watch import registry
    from openexecutive.watch.settings import job_enabled

    if current_session.get() is not None:
        raise WatchRefused("watch-in-turn")
    if other_marker_bound() or _watch_call.get() is not None:
        raise WatchRefused("watch-with-other-marker")
    setting = signing_setting()
    if not setting:
        raise WatchRefused("watch-needs-keys")
    try:
        load_private_key(setting)
    except ValueError:
        raise WatchRefused("key-malformed") from None
    job = registry.get(job_id)
    if job is None:
        raise WatchRefused("watch-unknown-job")
    if not job_enabled(job.id):
        raise WatchRefused("watch-job-off")
    if tool not in job.tools():
        raise WatchRefused("watch-tool-not-listed")
    plain = {k: v for k, v in arguments.items() if k != ASSERTION_ARG}
    if registry.read_for(job, tool, plain, today or _watch_today()) is None:
        raise WatchRefused("watch-arguments")
    prior = _watch_call.get()
    _watch_call.set(WatchCall(job.id, tool, arguments_digest(plain)))
    try:
        yield
    finally:
        _watch_call.set(prior)


def watch_call() -> WatchCall | None:
    """The watch read being made, or None outside one."""
    return _watch_call.get()


@dataclass(frozen=True)
class ProposalCall:
    """The one proposal a watch job's runner is about to leave: the job, the
    gateway tool and the digest of its exact arguments."""

    job: str
    tool: str
    digest: str


_proposal_call: ContextVar[ProposalCall | None] = ContextVar("erpnext_proposal_call", default=None)


@contextmanager
def proposal_for_job(job_id: str, tool: str, arguments: dict[str, Any], *, day: str) -> Iterator[None]:
    """Mark the one proposal (gateway ``tool`` with exactly ``arguments``) a
    watch job's runner leaves for a person to decide on in ERPNext, signed as
    that job's ``watch`` caller. Code only: no tool sets it.

    Raises ``WatchRefused`` under a turn's session or any other marker (a
    watch read's included: it never nests), without per-person access,
    unless ``job_id`` is registered, on and proposes with ``tool``, unless
    the job's own ``proposal_check`` accepts ``arguments`` under its current
    settings, and past the day's bound (``registry.PROPOSAL_CAP_DAY``,
    counted in ``watch_days``, so a restart never resets it)."""
    from openexecutive.orchestrator.schedule_tools import current_session
    from openexecutive.watch import registry
    from openexecutive.watch.settings import effective_settings, get_row, job_enabled, take_day

    if current_session.get() is not None:
        raise WatchRefused("proposal-in-turn")
    if other_marker_bound() or _watch_call.get() is not None:
        raise WatchRefused("proposal-with-other-marker")
    setting = signing_setting()
    if not setting:
        raise WatchRefused("watch-needs-keys")
    try:
        load_private_key(setting)
    except ValueError:
        raise WatchRefused("key-malformed") from None
    job = registry.get(job_id)
    if job is None or job.proposals is None or job.proposal_check is None:
        raise WatchRefused("watch-unknown-job")
    if tool != job.proposal_gateway_tool or tool not in ERPNEXT_PROPOSAL_TOOLS:
        raise WatchRefused("proposal-tool")
    if not job_enabled(job.id):
        raise WatchRefused("watch-job-off")
    plain = {k: v for k, v in arguments.items() if k != ASSERTION_ARG}
    try:
        fits = job.proposal_check(effective_settings(job, get_row(job.id)), plain) is True
    except Exception:
        fits = False
    if not fits:
        raise WatchRefused("proposal-arguments")
    try:
        taken = take_day(job.id, day, "proposals", 1, registry.PROPOSAL_CAP_DAY) == 1
    except Exception:
        logger.warning("erpnext_caller: couldn't count job %s's proposal — refusing", job.id, exc_info=True)
        taken = False
    if not taken:
        raise WatchRefused("proposal-cap")
    token = _proposal_call.set(ProposalCall(job.id, tool, arguments_digest(plain)))
    try:
        yield
    finally:
        _proposal_call.reset(token)


def proposal_call() -> ProposalCall | None:
    """The proposal being left (``proposal_for_job``), or None outside one."""
    return _proposal_call.get()


def proposal_call_for(tool: str, arguments: dict[str, Any]) -> ProposalCall | None:
    """The proposal marker covering exactly this call (normalized ``tool``,
    the arguments without any assertion), or None."""
    call = _proposal_call.get()
    if call is None or call.tool != tool or call.digest != arguments_digest(arguments):
        return None
    return call


# The proposed rules waiting for a System Manager (oe_connector's
# proposed_rules): Home's "Needs you" reads them from code, as the principal's
# own caller, never a turn (connected_systems.ERPNEXT_WITHHELD_TOOLS).
PROPOSED_RULES_TOOL = "erpnext__proposed_rules"
# A person's own reads for a meeting's one-pager (oe_connector's party_brief
# and find_parties, code only): made from code as that person's own ERPNext
# user when they press Prepare or search for a party on a meeting's page,
# never by a turn (briefing.meeting_press,
# connected_systems.ERPNEXT_WITHHELD_TOOLS).
PARTY_BRIEF_TOOL = "erpnext__party_brief"
FIND_PARTIES_TOOL = "erpnext__find_parties"
PERSON_READ_TOOLS = frozenset({PARTY_BRIEF_TOOL, FIND_PARTIES_TOOL})
# A person's own list of the web domains of the customers and suppliers
# they may read (oe_connector's party_domains, code only): read from code as
# their own ERPNext user when they open Home, never a turn
# (people.party_links, connected_systems.ERPNEXT_WITHHELD_TOOLS).
PARTY_DOMAINS_TOOL = "erpnext__party_domains"
HOME_READ_TOOLS = frozenset({PROPOSED_RULES_TOOL, PARTY_DOMAINS_TOOL}) | PERSON_READ_TOOLS
# oe_connector's bounds on both tools' arguments (the shared vector,
# tests/fixtures/erpnext/party_brief_vector.json).
PARTY_TYPES = ("Customer", "Supplier")
PARTY_NAME_MAX = 140
FIND_TEXT_MIN = 3
FIND_TEXT_MAX = 60


class _Once:
    """One use of a marker: the gateway takes it at the call it signs, and
    any second call under the same marker is refused."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._spent = False

    def take(self) -> bool:
        with self._lock:
            if self._spent:
                return False
            self._spent = True
            return True

    @property
    def spent(self) -> bool:
        return self._spent


@dataclass(frozen=True)
class HomeRead:
    """The one read Home's code makes as a person: the gateway tool, the
    digest of its exact arguments, and who it runs as. A person's own read
    (``party_brief_as``) also names them by ``person_id``, which the gateway
    reads again from People at the call, and is good for one call
    (``once``)."""

    tool: str
    digest: str
    caller: ErpnextCaller
    person_id: int | None = None
    once: _Once | None = field(default=None, compare=False)


_home_read: ContextVar[HomeRead | None] = ContextVar("erpnext_home_read", default=None)


@contextmanager
def proposed_rules_as(arguments: dict[str, Any], person: Any) -> Iterator[None]:
    """Mark the one ``erpnext__proposed_rules`` call with exactly
    ``arguments`` that Home makes for ``person``, as their own ERPNext user,
    with no turn. Code only. Raises ``WatchRefused`` unless ``person`` is the
    active principal with an email (oe_connector answers a System Manager
    only), without per-person access, or under a turn or any other marker."""
    from openexecutive.orchestrator.schedule_tools import current_session

    if current_session.get() is not None:
        raise WatchRefused("home-read-in-turn")
    if other_marker_bound() or _watch_call.get() is not None or _home_read.get() is not None:
        raise WatchRefused("home-read-with-other-marker")
    email = _email_of(person)
    if not email or getattr(person, "is_principal", False) is not True or getattr(person, "active", False) is not True:
        raise WatchRefused("home-read-not-principal")
    setting = signing_setting()
    if not setting:
        raise WatchRefused("watch-needs-keys")
    try:
        load_private_key(setting)
    except ValueError:
        raise WatchRefused("key-malformed") from None
    plain = {k: v for k, v in arguments.items() if k != ASSERTION_ARG}
    token = _home_read.set(HomeRead(PROPOSED_RULES_TOOL, arguments_digest(plain), ErpnextCaller("user", email)))
    try:
        yield
    finally:
        _home_read.reset(token)


@contextmanager
def party_domains_as(arguments: dict[str, Any], person: Any) -> Iterator[None]:
    """Mark the one ``erpnext__party_domains`` call with exactly
    ``arguments`` that Home's code makes for ``person``, as their own
    ERPNext user, with no turn. Code only; the arguments are code's (a party
    type and a page start). Raises ``WatchRefused`` unless ``person`` is an
    active, non-demo team member with an email whom party links and Act as
    me cover, without per-person access, or under a turn or any other
    marker. Whether the request is theirs is the caller's to prove first
    (``people.party_links.refresh_after_home``)."""
    from openexecutive.orchestrator.schedule_tools import current_session

    if current_session.get() is not None:
        raise WatchRefused("home-read-in-turn")
    if other_marker_bound() or _watch_call.get() is not None or _home_read.get() is not None:
        raise WatchRefused("home-read-with-other-marker")
    email = _email_of(person)
    plain = {k: v for k, v in arguments.items() if k != ASSERTION_ARG}
    if set(plain) - {"party_type", "start"} or plain.get("party_type") not in ("Customer", "Supplier") or (
        type(plain.get("start", 0)) is not int
    ):
        raise WatchRefused("party-read-arguments")
    from openexecutive.people import party_links

    if not email or not party_links.covers(person):
        raise WatchRefused("party-read-not-covered")
    setting = signing_setting()
    if not setting:
        raise WatchRefused("watch-needs-keys")
    try:
        load_private_key(setting)
    except ValueError:
        raise WatchRefused("key-malformed") from None
    token = _home_read.set(HomeRead(PARTY_DOMAINS_TOOL, arguments_digest(plain), ErpnextCaller("user", email)))
    try:
        yield
    finally:
        _home_read.reset(token)


def _bounded(value: Any, low: int, high: int) -> bool:
    return isinstance(value, str) and low <= len(value) <= high and value == value.strip() and value.isprintable()


def person_read_arguments_fit(tool: str, arguments: dict[str, Any]) -> bool:
    """Whether ``arguments`` are what oe_connector's ``party_brief`` or
    ``find_parties`` take, and nothing else (the shared vector's schemas)."""
    keys = set(arguments)
    party_type = arguments.get("party_type")
    if "party_type" in keys and not (isinstance(party_type, str) and party_type in PARTY_TYPES):
        return False
    if tool == PARTY_BRIEF_TOOL:
        return (
            keys <= {"party_type", "party", "company"} and {"party_type", "party"} <= keys
            and _bounded(arguments["party"], 1, PARTY_NAME_MAX)
            and ("company" not in keys or _bounded(arguments["company"], 1, PARTY_NAME_MAX))
        )
    if tool == FIND_PARTIES_TOOL:
        return keys <= {"text", "party_type"} and _bounded(arguments.get("text"), FIND_TEXT_MIN, FIND_TEXT_MAX)
    return False


def _person_refusal(person: Any) -> str | None:
    """Why ``person`` can't have a read made as them, or None: an active
    team member with an email, never a demo person. Fails closed."""
    try:
        from openexecutive.people.demo import is_demo_person

        person_id = getattr(person, "id", None)
        if (
            not isinstance(person_id, int) or isinstance(person_id, bool)
            or getattr(person, "active", False) is not True or getattr(person, "kind", "") != "team"
            or not _email_of(person)
        ):
            return "person-read-not-a-person"
        if getattr(person, "demo", False) or is_demo_person(person_id):
            return "person-read-demo"
    except Exception:
        logger.warning("erpnext_caller: checking a person's read failed — refusing", exc_info=True)
        return "person-read-not-a-person"
    return None


def _verified_as(person: Any, email: str, caller: Any) -> bool:
    """Whether the request's ``caller`` is ``person`` themselves, checked
    again here: ``verified.caller_refusal`` passes, and for a teammate it is
    their own signed sign-in (``caller_refusal`` passes the local operator
    for any address, which is the owner at the keyboard, never a teammate)."""
    from openexecutive.api.caller import Caller, signing_on
    from openexecutive.delegation.verified import caller_refusal

    if not isinstance(caller, Caller) or caller_refusal(caller, email) is not None:
        return False
    if getattr(person, "is_principal", False) is True:
        return True
    return signing_on() and caller.kind == "user" and caller.email == email


@contextmanager
def party_brief_as(arguments: dict[str, Any], person: Any, *, tool: str, caller: Any) -> Iterator[None]:
    """Mark the one ``erpnext__party_brief`` or ``erpnext__find_parties``
    call (``tool``) with exactly ``arguments`` that a person's own request
    makes, as their own ERPNext user, with no turn: their press of Prepare,
    or their search for a party, on a meeting's page
    (``briefing.meeting_press``). Code only: no tool sets it, and code with
    no request behind it (a scheduler job) has no ``caller`` to give.

    Raises ``WatchRefused`` under a turn or beside any other marker, for any
    other tool or arguments that aren't oe_connector's shape, unless
    ``person`` is an active team member with an email and not a demo
    person, without per-person access (``ERPNEXT_CALLER_PRIVATE_KEY``), and
    unless ``caller`` (the request's ``api.caller.Caller``) passes
    ``verified.caller_refusal`` for them and, for a teammate, is their own
    signed ``user`` sign-in. The gateway reads them again from People at the
    call, and signs one call under it (``HomeRead.once``)."""
    from openexecutive.orchestrator.schedule_tools import current_session

    if current_session.get() is not None:
        raise WatchRefused("person-read-in-turn")
    if other_marker_bound() or _watch_call.get() is not None:
        raise WatchRefused("person-read-with-other-marker")
    plain = {k: v for k, v in arguments.items() if k != ASSERTION_ARG}
    if tool not in PERSON_READ_TOOLS or plain != arguments or not person_read_arguments_fit(tool, plain):
        raise WatchRefused("person-read-arguments")
    refused = _person_refusal(person)
    if refused is not None:
        raise WatchRefused(refused)
    email = _email_of(person)
    setting = signing_setting()
    if not setting:
        raise WatchRefused("watch-needs-keys")
    try:
        load_private_key(setting)
    except ValueError:
        raise WatchRefused("key-malformed") from None
    if not _verified_as(person, email, caller):
        raise WatchRefused("person-read-not-verified")
    token = _home_read.set(HomeRead(
        tool, arguments_digest(plain), ErpnextCaller("user", email), person_id=person.id, once=_Once(),
    ))
    try:
        yield
    finally:
        _home_read.reset(token)


def person_read_refusal(call: HomeRead) -> str | None:
    """At call time, why a person's own read may not be signed, or None:
    the person read again from People (archived, made a demo person, or a
    new email since the marker was set). None for Home's other read."""
    if call.person_id is None:
        return None
    from openexecutive.people.store import get_person

    try:
        person = get_person(call.person_id)
    except Exception:
        logger.warning("erpnext_caller: re-reading a person's read failed — refusing", exc_info=True)
        return "person-read-not-a-person"
    refused = _person_refusal(person)
    if refused is not None:
        return refused
    return None if _email_of(person) == call.caller.email else "person-read-not-a-person"


def home_read() -> HomeRead | None:
    """Home's read being made (``proposed_rules_as`` or
    ``party_domains_as``) or a person's own (``party_brief_as``), or None."""
    return _home_read.get()


def home_read_for(tool: str, arguments: dict[str, Any]) -> HomeRead | None:
    """Home's read marker covering exactly this call, or None."""
    call = _home_read.get()
    if call is None or call.tool != tool or call.digest != arguments_digest(arguments):
        return None
    return call


# The two reads a promise's record and check make (integrations.erpnext_promises),
# and the only DocTypes they read.
PROMISE_READ_TOOLS = frozenset({"erpnext__get_record", "erpnext__list_records"})
PROMISE_DOCTYPES = frozenset({"Sales Invoice", "Purchase Order", "Purchase Receipt"})


@dataclass(frozen=True)
class PromiseRead:
    """The one read a promise's record or check makes as its owner: the
    gateway tool, the digest of its exact arguments, who it runs as, the
    owner's People id, and the API caller their request was verified as.
    ``spent`` holds a mark once the gateway let the call through, so the
    marker covers one call only."""

    tool: str
    digest: str
    caller: ErpnextCaller
    person_id: int
    api_kind: str = ""
    api_email: str = ""
    spent: list[bool] = field(default_factory=list, compare=False)
    # The API caller itself, to verify again when the gateway signs.
    api_caller: Any = field(default=None, compare=False)

    def take(self) -> bool:
        """Spend the marker; False when it was spent already."""
        if self.spent:
            return False
        self.spent.append(True)
        return True


_promise_read: ContextVar[PromiseRead | None] = ContextVar("erpnext_promise_read", default=None)


class PromiseReadRefused(Exception):
    """A promise read that may not be marked or signed; ``reason`` is a
    short code for the audit and the log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _promise_person_refusal(person: Any, api_kind: str, api_email: str, api_caller: Any = None) -> str | None:
    """Why ``person`` may not have a promise read made as them, or None:
    an active team member with an email, not a demo person, covered by
    ``ERPNEXT_PROMISES``, whose request's API caller ``api_caller`` is
    verified as them (the principal included), and a teammate only under
    signed sign-ins as their own ``user`` caller (local login's open mode
    passes any email)."""
    from openexecutive.api.caller import signing_on
    from openexecutive.config import get_settings
    from openexecutive.delegation.verified import caller_refusal

    pid = getattr(person, "id", None)
    if (
        person is None or not isinstance(pid, int) or isinstance(pid, bool)
        or getattr(person, "kind", None) != "team" or getattr(person, "active", False) is not True
    ):
        return "promise-read-person"
    if getattr(person, "demo", False) is not False:
        return "promise-read-demo"
    email = _email_of(person)
    if not email:
        return "promise-read-no-email"
    mode = get_settings().erpnext_promises
    principal = getattr(person, "is_principal", False) is True
    if mode == "off" or (mode == "principal" and not principal):
        return "promise-read-off"
    if not principal and not (signing_on() and api_kind == "user" and api_email == email):
        return "promise-read-unsigned"
    try:
        verified = api_caller is not None and caller_refusal(api_caller, email) is None
    except Exception:
        verified = False
    if not verified:
        return "promise-read-unverified"
    return None


@contextmanager
def promise_check_as(
    arguments: dict[str, Any], person: Any, *, tool: str, caller: Any = None,
) -> Iterator[None]:
    """Mark the one ``tool`` call (``erpnext__get_record`` or
    ``erpnext__list_records``) with exactly ``arguments`` that a promise's
    record or check makes for ``person``, as their own ERPNext user, with no
    turn. ``caller`` is the API caller (``api.caller.Caller``) the owner's
    request was verified as. Code only: no tool sets it.

    Raises ``PromiseReadRefused`` under a turn or beside any other marker,
    for another tool, for a person ``_promise_person_refusal`` refuses, and
    without per-person access."""
    from openexecutive.orchestrator.schedule_tools import current_session

    if current_session.get() is not None:
        raise PromiseReadRefused("promise-read-in-turn")
    if other_marker_bound() or _watch_call.get() is not None:
        raise PromiseReadRefused("promise-read-with-other-marker")
    if tool not in PROMISE_READ_TOOLS or arguments.get("doctype") not in PROMISE_DOCTYPES:
        raise PromiseReadRefused("promise-read-tool")
    api_kind = str(getattr(caller, "kind", "") or "")
    api_email = str(getattr(caller, "email", "") or "").strip().lower()
    refused = _promise_person_refusal(person, api_kind, api_email, caller)
    if refused is not None:
        raise PromiseReadRefused(refused)
    setting = signing_setting()
    if not setting:
        raise PromiseReadRefused("promise-read-needs-keys")
    try:
        load_private_key(setting)
    except ValueError:
        raise PromiseReadRefused("key-malformed") from None
    plain = {k: v for k, v in arguments.items() if k != ASSERTION_ARG}
    token = _promise_read.set(PromiseRead(
        tool, arguments_digest(plain), ErpnextCaller("user", _email_of(person)), int(person.id),
        api_kind=api_kind, api_email=api_email, api_caller=caller,
    ))
    try:
        yield
    finally:
        _promise_read.reset(token)


def promise_read() -> PromiseRead | None:
    """The promise read being made (``promise_check_as``), or None."""
    return _promise_read.get()


def promise_read_for(tool: str, arguments: dict[str, Any]) -> PromiseRead | None:
    """The promise read marker covering exactly this call, or None."""
    call = _promise_read.get()
    if call is None or call.tool != tool or call.digest != arguments_digest(arguments):
        return None
    return call


def promise_read_refusal(call: PromiseRead) -> str | None:
    """At call time, why a promise read may not be signed, or None: its
    owner read again from People (suspended, an email changed, the switch
    turned off since the marker was set)."""
    from openexecutive.people.store import get_person

    if call.tool not in PROMISE_READ_TOOLS or call.caller.kind != "user":
        return "promise-read-tool"
    try:
        person = get_person(call.person_id)
    except Exception:
        logger.warning("erpnext_caller: promise owner lookup failed — refusing", exc_info=True)
        return "promise-read-person"
    refused = _promise_person_refusal(person, call.api_kind, call.api_email, call.api_caller)
    if refused is None and _email_of(person) != call.caller.email:
        return "promise-read-person"
    return refused


# A record check (knowledge.record_check): whether a person may read the ERP
# record a company document is tagged to, or their search for one to tag it
# to, asked as them from their own Knowledge page request with no turn.
RECORD_CHECK_TOOL = "erpnext__list_records"


@dataclass(frozen=True)
class RecordCheck:
    """The one read a record check makes as a person: the gateway tool, the
    digest of its exact arguments, who it runs as, their People id and the
    API caller their request was verified as. Good for one call
    (``once``)."""

    tool: str
    digest: str
    caller: ErpnextCaller
    person_id: int
    api_caller: Any = field(default=None, compare=False)
    once: _Once = field(default_factory=_Once, compare=False)


_record_check: ContextVar[RecordCheck | None] = ContextVar("erpnext_record_check", default=None)


class RecordCheckRefused(Exception):
    """A record check that may not be marked; ``reason`` is a short code for
    the log, never the ERP's text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def verified_as(person: Any, email: str, caller: Any) -> bool:
    """Whether the request's ``caller`` is ``person`` themselves: the
    principal as Home's reads are (``verified.caller_refusal``), a teammate
    only by their own signed ``user`` sign-in, never the operator acting for
    them or local login's open mode, which pass for any address."""
    return _verified_as(person, email, caller)


def _record_check_person_refusal(person: Any, caller: Any) -> str | None:
    """Why ``person`` may not have a record checked as them from the request
    ``caller`` made, or None. Fails closed."""
    try:
        from openexecutive.knowledge.record_docs import switch_on
    except Exception:
        return "record-check-off"
    if not switch_on():
        return "record-check-off"
    refused = _person_refusal(person)
    if refused is not None:
        return refused
    try:
        if getattr(caller, "surface", "") == "host" or not _verified_as(person, _email_of(person), caller):
            return "record-check-not-verified"
    except Exception:
        logger.warning("erpnext_caller: verifying a record check failed — refusing", exc_info=True)
        return "record-check-not-verified"
    return None


@contextmanager
def record_check_as(arguments: dict[str, Any], person: Any, *, caller: Any) -> Iterator[None]:
    """Mark the one ``erpnext__list_records`` call with exactly
    ``arguments`` that a person's own Knowledge page request makes, as their
    own ERPNext user, with no turn: whether they may read the records a
    company document is tagged to, or their search for a record to tag one
    to (``knowledge.record_check``). Code only: no tool sets it.

    Raises ``RecordCheckRefused`` under a turn (a route's or a script's
    included) or beside any other marker,
    for arguments other than a check's or a search's as
    ``record_check.arguments_fit`` builds them, while ``ERPNEXT_RECORD_TAGS``
    is off, unless ``person`` is an active, non-demo team member with an
    email whom ``caller`` (the request's ``api.caller.Caller``, never a host
    origin's) is verified as (``verified_as``), and without per-person access
    (``ERPNEXT_CALLER_PRIVATE_KEY``). The gateway checks all of it again when
    it signs, and signs one call under it."""
    from openexecutive.knowledge.record_check import arguments_fit
    from openexecutive.orchestrator.schedule_tools import current_session

    if current_session.get() is not None or route_turn_kind() or in_script_call():
        # No turn of any kind: a person's own, a route's (the panel's, a
        # host page's, an AI app's) or a script's, where an evidence read
        # (evidence_turn) could be in progress.
        raise RecordCheckRefused("record-check-in-turn")
    if any_marker_bound():
        raise RecordCheckRefused("record-check-with-other-marker")
    plain = {k: v for k, v in arguments.items() if k != ASSERTION_ARG}
    if plain != arguments or not arguments_fit(plain):
        raise RecordCheckRefused("record-check-arguments")
    refused = _record_check_person_refusal(person, caller)
    if refused is not None:
        raise RecordCheckRefused(refused)
    setting = signing_setting()
    if not setting:
        raise RecordCheckRefused("record-check-needs-keys")
    try:
        load_private_key(setting)
    except ValueError:
        raise RecordCheckRefused("key-malformed") from None
    token = _record_check.set(RecordCheck(
        RECORD_CHECK_TOOL, arguments_digest(plain), ErpnextCaller("user", _email_of(person)), int(person.id),
        api_caller=caller,
    ))
    try:
        yield
    finally:
        _record_check.reset(token)


def record_check() -> RecordCheck | None:
    """The record check being made (``record_check_as``), or None."""
    return _record_check.get()


def record_check_for(tool: str, arguments: dict[str, Any]) -> RecordCheck | None:
    """The record check marker covering exactly this call, or None."""
    call = _record_check.get()
    if call is None or call.tool != tool or call.digest != arguments_digest(arguments):
        return None
    return call


def record_check_refusal(call: RecordCheck) -> str | None:
    """At call time, why a record check may not be signed, or None: the
    person read again from People (archived, made a demo person, a new
    email), the request's caller verified again, the switch read again."""
    from openexecutive.people.store import get_person

    if call.tool != RECORD_CHECK_TOOL or call.caller.kind != "user":
        return "record-check-tool"
    try:
        person = get_person(call.person_id)
    except Exception:
        logger.warning("erpnext_caller: re-reading a record check's person failed — refusing", exc_info=True)
        return "person-read-not-a-person"
    refused = _record_check_person_refusal(person, call.api_caller)
    if refused is None and _email_of(person) != call.caller.email:
        return "person-read-not-a-person"
    return refused


# A person's own export of ERP rows into a file (orchestrator.erp_files): the
# chat tool erp_file asks oe_connector's export_rows as the turn's own
# speaker, once to start (the manifest) and once per chunk, under the
# export_run marker its code sets. Never the model's call.
FILES_MODES = ("off", "principal", "all")
# The vector's sizes: a file is at most max_bytes, fetched in chunk_bytes.
EXPORT_MAX_BYTES = 20 * 2**20
EXPORT_CHUNK_BYTES = 2**20
EXPORT_MAX_CHUNKS = EXPORT_MAX_BYTES // EXPORT_CHUNK_BYTES + 1


def files_mode() -> str:
    """``ERPNEXT_FILES``: "off", "principal" or "all" (verified teammates
    too, each for themselves). Fails closed to "off"."""
    try:
        from openexecutive.config import get_settings

        mode = get_settings().erpnext_files
    except Exception:
        return "off"
    return mode if mode in FILES_MODES else "off"


def export_awaiting_pin() -> bool:
    """Whether ``export_rows`` has no digest in the pin: then nothing of a
    file reaches the ERP, and ``erp_file`` is offered nowhere. Fails closed."""
    try:
        from openexecutive.orchestrator.erpnext_tool_pin import TOOL_DIGESTS

        return EXPORT_TOOL.removeprefix("erpnext__") not in TOOL_DIGESTS
    except Exception:
        return True


def _export_text(value: Any) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= EXPORT_TEXT_MAX


def _export_texts(value: Any, low: int) -> bool:
    return (
        isinstance(value, list) and low <= len(value) <= EXPORT_FIELDS_MAX
        and all(_export_text(item) for item in value)
    )


def export_start_fits(arguments: Any) -> bool:
    """Whether ``arguments`` start an export in one of the vector's two
    shapes: a DocType with 1 to 30 fields, filters and an order, or a report
    with its filters and at most 30 columns. Nothing else."""
    if not isinstance(arguments, dict):
        return False
    keys = set(arguments)
    if "doctype" in keys:
        return (
            keys <= _EXPORT_DOCTYPE_KEYS and {"doctype", "fields"} <= keys
            and _export_text(arguments["doctype"]) and _export_texts(arguments["fields"], 1)
            and ("filters" not in keys or isinstance(arguments["filters"], dict | list))
            and ("order_by" not in keys or (
                isinstance(arguments["order_by"], str) and len(arguments["order_by"]) <= EXPORT_TEXT_MAX
            ))
        )
    if "report_name" in keys:
        return (
            keys <= _EXPORT_REPORT_KEYS and {"report_name", "filters"} <= keys
            and _export_text(arguments["report_name"]) and isinstance(arguments["filters"], dict)
            and ("columns" not in keys or _export_texts(arguments["columns"], 0))
        )
    return False


def export_chunk_fits(arguments: Any) -> bool:
    """Whether ``arguments`` fetch one chunk of a staged export: exactly an
    ``export_id`` of the vector's pattern and a whole ``chunk`` from 0."""
    if not isinstance(arguments, dict) or set(arguments) != _EXPORT_CHUNK_KEYS:
        return False
    export_id, chunk = arguments["export_id"], arguments["chunk"]
    return (
        isinstance(export_id, str) and EXPORT_ID.fullmatch(export_id) is not None
        and type(chunk) is int and 0 <= chunk < EXPORT_MAX_CHUNKS
    )


class _ExportSlots:
    """What one export marker has let through: its starts (at most
    ``EXPORT_STARTS``), the export its code bound after the last start, and
    each chunk of it, once."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.starts = 0
        self.export_id = ""
        self.chunks = 0
        self.taken: set[int] = set()

    def take_start(self) -> bool:
        with self._lock:
            if self.starts >= EXPORT_STARTS:
                return False
            self.starts += 1
            self.export_id, self.chunks, self.taken = "", 0, set()
            return True

    def bind(self, export_id: str, chunks: int) -> bool:
        """Bind the export the last start returned; once per start."""
        with self._lock:
            if (
                self.starts == 0 or self.export_id
                or not isinstance(export_id, str) or EXPORT_ID.fullmatch(export_id) is None
                or type(chunks) is not int or not 1 <= chunks <= EXPORT_MAX_CHUNKS
            ):
                return False
            self.export_id, self.chunks = export_id, chunks
            return True

    def take_chunk(self, export_id: str, chunk: int) -> bool:
        with self._lock:
            if not self.export_id or export_id != self.export_id or not 0 <= chunk < self.chunks:
                return False
            if chunk in self.taken:
                return False
            self.taken.add(chunk)
            return True

    def holds(self, export_id: str, chunk: int) -> bool:
        """Whether this chunk of the bound export was let through."""
        with self._lock:
            return bool(self.export_id) and export_id == self.export_id and chunk in self.taken


@dataclass(frozen=True)
class ExportRun:
    """One person's export, as ``erp_file``'s code makes it on their own
    turn: the digest of the start's exact arguments, who it runs as and their
    People id, and what it has let through so far (``slots``)."""

    start_digest: str
    caller: ErpnextCaller
    person_id: int
    slots: _ExportSlots = field(default_factory=_ExportSlots, compare=False)


_export_run: ContextVar[ExportRun | None] = ContextVar("erpnext_export_run", default=None)


class ExportRefused(Exception):
    """An export marker that may not be set; ``reason`` is a short code for
    the log and the audit row, never the ERP's text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def turn_speaker(session: Any) -> Any:
    """The People row of the person a turn signs as, when ``caller_for``
    signs it as a ``user`` and the session names that same person; else
    None. Raises what ``caller_for`` raises."""
    from openexecutive.people.store import find_person_by_email

    caller = caller_for(session)
    if caller.kind != "user" or not caller.email:
        return None
    person = find_person_by_email(caller.email)
    if person is None or _email_of(person) != caller.email:
        return None
    pid = getattr(session, "caller_person_id", None)
    if isinstance(pid, int) and not isinstance(pid, bool) and pid != getattr(person, "id", None):
        return None
    return person


def export_turn(session: Any) -> bool:
    """Whether ``session``'s turn is a person's own, on which they may make
    a file of ERP rows (``erp_file``). Plain code, true only when all of
    these hold:

    - ``ERPNEXT_FILES`` is on (for the principal alone under "principal"),
      per-person access is (``ERPNEXT_CALLER_PRIVATE_KEY``), and
      ``export_rows`` is pinned;
    - no route turn and no code marker but its own (``export_run``) is
      bound, and the call isn't a script's or a workflow's;
    - the session is attended, and is none of: ERPNext's panel, a host
      origin's page, another AI app's turn, a run a teammate queued, a demo
      person's turn, an email turn, a turn private to the principal or a
      replay;
    - the conversation is private to the speaker, the principal's included;
    - ``caller_for`` signs the turn as a ``user``: an active, non-demo team
      member with an email, the turn's own speaker.

    Never raises; fails closed."""
    try:
        if session is None:
            return False
        mode = files_mode()
        if _evaluating_files():
            mode = "all"
        elif mode == "off" or not signing_setting() or export_awaiting_pin():
            return False
        # Its own marker aside: the gateway asks again under it.
        if route_turn_kind() or bound_besides_export() or in_script_call() or in_workflow_call():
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
        person = turn_speaker(session)
        if person is None or _person_refusal(person) is not None:
            return False
        return mode == "all" or getattr(person, "is_principal", False) is True
    except Exception:
        return False


@contextmanager
def export_run(arguments: dict[str, Any], person: Any) -> Iterator[ExportRun]:
    """Mark one export of ERP rows, started with exactly ``arguments``, that
    ``erp_file``'s code makes on ``person``'s own turn as the turn's own
    caller: the start, once more if the staged export expired, and each
    chunk of the export its code binds (``ExportRun.slots.bind``). Code
    only: no tool sets it.

    Raises ``ExportRefused`` with no attended turn bound, inside a route
    turn (the panel's, a host page's, an AI app's), a script or a workflow,
    beside any other marker, with ``ERPNEXT_FILES`` off (or "principal" and
    a teammate), before the pin pair, for arguments other than the vector's,
    for anyone but an active, non-demo team member with an email, without
    per-person access, and unless the turn is theirs (``export_turn``) and
    signs as them. The gateway checks it all again at each call, and
    ``mint`` again before it signs."""
    from openexecutive.orchestrator.schedule_tools import current_session

    session = current_session.get()
    if session is None or getattr(session, "unattended", False) is not False:
        raise ExportRefused("export-no-turn")
    if route_turn_kind() or in_script_call() or in_workflow_call():
        raise ExportRefused("export-route")
    if any_marker_bound():
        raise ExportRefused("export-with-other-marker")
    mode = files_mode()
    if mode == "off":
        raise ExportRefused("export-off")
    if export_awaiting_pin():
        raise ExportRefused("export-awaiting-pin")
    plain = {k: v for k, v in arguments.items() if k != ASSERTION_ARG}
    if plain != arguments or not export_start_fits(plain):
        raise ExportRefused("export-arguments")
    refused = _person_refusal(person)
    if refused is not None:
        raise ExportRefused(refused)
    if mode == "principal" and getattr(person, "is_principal", False) is not True:
        raise ExportRefused("export-principal-only")
    setting = signing_setting()
    if not setting:
        raise ExportRefused("export-needs-keys")
    try:
        load_private_key(setting)
    except ValueError:
        raise ExportRefused("key-malformed") from None
    if not export_turn(session):
        raise ExportRefused("export-not-own-turn")
    email = _email_of(person)
    try:
        speaker = turn_speaker(session)
    except Exception:
        speaker = None
    if speaker is None or getattr(speaker, "id", None) != getattr(person, "id", None):
        raise ExportRefused("export-not-the-speaker")
    run = ExportRun(arguments_digest(plain), ErpnextCaller("user", email), int(person.id))
    token = _export_run.set(run)
    try:
        yield run
    finally:
        _export_run.reset(token)


def export_call() -> ExportRun | None:
    """The export being made (``export_run``), or None."""
    return _export_run.get()


def export_take(call: ExportRun, arguments: dict[str, Any]) -> str | None:
    """Let one call of ``call``'s export through, or say why not (a short
    code): its start, with exactly the marked arguments (twice at most), or
    one chunk of the export its code bound, each chunk once."""
    if export_start_fits(arguments):
        if arguments_digest(arguments) != call.start_digest:
            return "export-not-its-start"
        return None if call.slots.take_start() else "export-spent"
    if export_chunk_fits(arguments):
        return None if call.slots.take_chunk(arguments["export_id"], arguments["chunk"]) else "export-not-its-chunk"
    return "export-arguments"


def export_call_refusal(call: ExportRun) -> str | None:
    """At call time, why an export's call may not be signed, or None: the
    switch and the pin read again, a turn still bound and attended, and the
    person read again from People (archived, suspended, made a demo person,
    a new email, or a teammate once the switch is "principal")."""
    from openexecutive.orchestrator.schedule_tools import current_session
    from openexecutive.people.store import get_person

    if call.caller.kind != "user":
        return "export-tool"
    mode = files_mode()
    if mode == "off":
        return "export-off"
    if export_awaiting_pin():
        return "export-awaiting-pin"
    session = current_session.get()
    if session is None or getattr(session, "unattended", False) is not False:
        return "export-no-turn"
    try:
        person = get_person(call.person_id)
    except Exception:
        logger.warning("erpnext_caller: re-reading an export's person failed — refusing", exc_info=True)
        return "person-read-not-a-person"
    refused = _person_refusal(person)
    if refused is None and _email_of(person) != call.caller.email:
        refused = "person-read-not-a-person"
    if refused is None and mode == "principal" and getattr(person, "is_principal", False) is not True:
        refused = "export-principal-only"
    return refused


def _export_turn_refusal(email: str) -> str | None:
    """``mint``'s own read of the bound turn before it signs the export
    purpose: an attended turn none of the panel, a host page, another AI
    app, an email, a demo person, a queued run, a replay or an off-team
    sender sent, not private to the principal, in a conversation private to
    its speaker, whose own ERP caller (``caller_for``, from the session
    alone) is ``email``. Why not, or None. Fails closed."""
    from openexecutive.orchestrator.schedule_tools import current_session

    try:
        session = current_session.get()
        if session is None or getattr(session, "unattended", False) is not False:
            return "no export purpose outside a person's attended turn"
        if (
            any(
                getattr(session, flag, False) is not False
                for flag in (
                    "from_host", "from_mcp_client", "demo_caller", "replay", "sender_off_team",
                    "private_to_principal",
                )
            )
            or str(getattr(session, "erpnext_panel_email", None) or "")
            or str(getattr(session, "email_from", None) or "")
            or str(getattr(session, "origin_channel", "") or "").strip().lower() in ("email", "erpnext")
            or getattr(session, "run_for_person_id", None) is not None
        ):
            return "no export purpose on the panel's, a host page's, an AI app's, an email's or a demo person's turn"
        from openexecutive.memory.history_chat import private_chat

        if not private_chat(session):
            return "no export purpose in a conversation others read"
        if caller_for(session) != ErpnextCaller("user", email):
            return "no export purpose for anyone but the turn's own speaker"
    except Exception:
        logger.warning("erpnext_caller: export purpose turn checks unreadable — refusing", exc_info=True)
        return "no export purpose while its checks can't be read"
    return None


def _export_purpose_refusal(caller: ErpnextCaller, tool: str, arguments: dict[str, Any]) -> str | None:
    """``mint``'s own check before it signs ``purpose: "export"``, whatever
    the gateway decided: a ``user``, ``export_rows`` in one of the vector's
    shapes, never on a route turn, in a script or a workflow, or beside
    another marker, with the switch on and the pin pair landed, inside the
    export marker for this caller and for exactly this call (its start's
    arguments, or a chunk of its bound export the gateway let through), with
    the person read again from People, the turn read again from the session
    and the stores."""
    plain = {k: v for k, v in arguments.items() if k != ASSERTION_ARG}
    if caller.kind != "user" or f"erpnext__{tool}" != EXPORT_TOOL:
        return "only a person's own export carries the export purpose"
    start, chunk = export_start_fits(plain), export_chunk_fits(plain)
    if not (start or chunk):
        return "only the export shapes carry the export purpose"
    if route_turn_kind():
        return "no export purpose on the panel's, a host page's or an AI app's turn"
    if in_script_call() or in_workflow_call() or bound_besides_export():
        return "no export purpose inside a script, a workflow or another code marker"
    if files_mode() == "off":
        return "ERP files are off on this install"
    if export_awaiting_pin():
        return "ERP files wait for their pin pair"
    marked = _export_run.get()
    if marked is None or marked.caller != caller:
        return "no export purpose outside its own marker"
    if start and arguments_digest(plain) != marked.start_digest:
        return "no export purpose outside its own marker"
    if chunk and not marked.slots.holds(plain["export_id"], plain["chunk"]):
        return "no export purpose outside its own marker"
    why = export_call_refusal(marked)
    if why is not None:
        return f"no export purpose: {why}"
    return _export_turn_refusal(caller.email) or _evidence_store_refusal(caller.email, PURPOSE_EXPORT)


@dataclass(frozen=True)
class RuleCall:
    """The one call an approval limit makes as a person: the gateway tool,
    the digest of its exact arguments, who it runs as and their People id.
    ``in_turn``: the tool's check on their own turn (``rule_check_run``);
    otherwise the card's proposal on their own tap, with no turn
    (``rule_card_run``), whose request was verified as ``api_caller``. Good
    for one call (``once``)."""

    tool: str
    digest: str
    caller: ErpnextCaller
    person_id: int
    in_turn: bool
    api_caller: Any = field(default=None, compare=False)
    once: _Once = field(default_factory=_Once, compare=False)


_rule_call: ContextVar[RuleCall | None] = ContextVar("erpnext_rule_call", default=None)


class RuleCallRefused(Exception):
    """An approval limit's marker that may not be set; ``reason`` is a short
    code for the log and the audit row, never the ERP's text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def rules_on() -> bool:
    """``ERPNEXT_APPROVAL_RULES``: whether a person may ask for an approval
    limit at all. Fails closed."""
    try:
        from openexecutive.config import get_settings

        return get_settings().erpnext_approval_rules is True
    except Exception:
        return False


def rule_cards_awaiting_pin() -> bool:
    """Whether either approval-limit tool (``rule_check``,
    ``propose_approval_rule``) has no digest in the pin: then nothing of a
    person's approval limit reaches the ERP, its own markers included. Fails
    closed."""
    try:
        from openexecutive.orchestrator.erpnext_tool_pin import TOOL_DIGESTS

        return any(tool.removeprefix("erpnext__") not in TOOL_DIGESTS for tool in RULE_TOOLS)
    except Exception:
        return True


def _rule_amount(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return 0 < value <= RULE_AMOUNT_MAX and round(float(value), 2) == float(value)


def _rule_text(value: Any) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= RULE_TEXT_MAX and value == value.strip()


def rule_arguments_refusal(tool: str, arguments: Any) -> str | None:
    """Why ``arguments`` aren't the shared vector's shape for ``tool``
    (``rule_check`` or ``propose_approval_rule``), as a short code, or None."""
    if not isinstance(arguments, dict):
        return "rule-arguments"
    if tool == RULE_CHECK_TOOL:
        keys = set(arguments)
        currency = arguments.get("currency")
        if (
            keys - _RULE_CHECK_KEYS or not keys >= _RULE_CHECK_REQUIRED
            or not _rule_text(arguments.get("company"))
            or arguments.get("transaction") not in RULE_TRANSACTIONS
            or not _rule_amount(arguments.get("at_or_above"))
            or not _rule_text(arguments.get("approving_role"))
            or ("currency" in arguments and not (isinstance(currency, str) and _RULE_CURRENCY.fullmatch(currency)))
        ):
            return "rule-arguments"
        return None
    if tool == APPROVAL_RULE_TOOL:
        fingerprint = arguments.get("expected_fingerprint")
        if (
            set(arguments) != _RULE_PROPOSE_KEYS
            or not _rule_text(arguments.get("company"))
            or arguments.get("transaction") not in RULE_TRANSACTIONS
            or not _rule_amount(arguments.get("at_or_above"))
            or not _rule_text(arguments.get("approving_role"))
            or not (isinstance(fingerprint, str) and _RULE_FINGERPRINT.fullmatch(fingerprint))
        ):
            return "rule-arguments"
        return None
    return "rule-tool"


def _rule_marker_refusal(tool: str, arguments: dict[str, Any], person: Any) -> tuple[str, dict[str, Any]]:
    """The checks both rule markers share, before anything is bound: the
    switch, the pin, no other marker, the arguments, the person, and
    per-person access. Raises ``RuleCallRefused``; returns the person's
    email and the arguments without any assertion."""
    if any_marker_bound():
        raise RuleCallRefused("rule-with-other-marker")
    if not rules_on():
        raise RuleCallRefused("rule-off")
    if rule_cards_awaiting_pin():
        raise RuleCallRefused("rule-awaiting-pin")
    plain = {k: v for k, v in arguments.items() if k != ASSERTION_ARG}
    if plain != arguments or rule_arguments_refusal(tool, plain) is not None:
        raise RuleCallRefused("rule-arguments")
    refused = _person_refusal(person)
    if refused is not None:
        raise RuleCallRefused(refused)
    setting = signing_setting()
    if not setting:
        raise RuleCallRefused("rule-needs-keys")
    try:
        load_private_key(setting)
    except ValueError:
        raise RuleCallRefused("key-malformed") from None
    return _email_of(person), plain


@contextmanager
def rule_check_run(arguments: dict[str, Any], person: Any) -> Iterator[None]:
    """Mark the one ``erpnext__rule_check`` call with exactly ``arguments``
    that ``propose_erpnext_rule`` makes on ``person``'s own turn, as the
    turn's own caller. Code only: no tool sets it.

    Raises ``RuleCallRefused`` with no attended turn bound, inside a route
    turn (the panel's, a host page's, an AI app's), a script or a workflow,
    beside any other marker, with ``ERPNEXT_APPROVAL_RULES`` off, before the
    pin pair, for arguments other than the vector's, for anyone but an
    active, non-demo team member with an email, and without per-person
    access. The gateway checks the turn's caller again when it signs, and
    signs one call under it."""
    from openexecutive.orchestrator.schedule_tools import current_session

    session = current_session.get()
    if session is None or getattr(session, "unattended", False) is not False:
        raise RuleCallRefused("rule-check-no-turn")
    if route_turn_kind() or in_script_call() or in_workflow_call():
        raise RuleCallRefused("rule-check-route")
    email, plain = _rule_marker_refusal(RULE_CHECK_TOOL, arguments, person)
    token = _rule_call.set(RuleCall(
        RULE_CHECK_TOOL, arguments_digest(plain), ErpnextCaller("user", email), int(person.id), True,
    ))
    try:
        yield
    finally:
        _rule_call.reset(token)


@contextmanager
def rule_card_run(arguments: dict[str, Any], person: Any, *, caller: Any) -> Iterator[None]:
    """Mark the one ``erpnext__propose_approval_rule`` call (exactly
    ``arguments``) that an approval-limit card's executor makes
    on ``person``'s own tap, as their own ERPNext user, with no turn. Code
    only: no tool sets it.

    Raises ``RuleCallRefused`` under any turn (a person's own, a route's or
    a script's) or workflow, beside any other marker, with
    ``ERPNEXT_APPROVAL_RULES`` off, with either tool unpinned, for any
    arguments but the vector's, for anyone but an active, non-demo team
    member with an email, unless the request's ``caller`` is verified as
    them (``verified_as``: a teammate only by their own signed sign-in) and
    isn't a host origin's page, and without per-person access. The gateway
    and ``mint`` check the person and the caller again, and one call is
    signed under it."""
    from openexecutive.orchestrator.schedule_tools import current_session

    if current_session.get() is not None or route_turn_kind() or in_script_call() or in_workflow_call():
        raise RuleCallRefused("rule-card-in-turn")
    email, plain = _rule_marker_refusal(APPROVAL_RULE_TOOL, arguments, person)
    if not _rule_card_caller_ok(person, email, caller):
        raise RuleCallRefused("rule-card-not-verified")
    token = _rule_call.set(RuleCall(
        APPROVAL_RULE_TOOL, arguments_digest(plain), ErpnextCaller("user", email), int(person.id), False,
        api_caller=caller,
    ))
    try:
        yield
    finally:
        _rule_call.reset(token)


def _rule_card_caller_ok(person: Any, email: str, caller: Any) -> bool:
    """Whether the request ``caller`` is ``person`` on this app's own page or
    frame: never a host origin's page, and verified as them. Fails closed."""
    try:
        return getattr(caller, "surface", "") != "host" and _verified_as(person, email, caller)
    except Exception:
        logger.warning("erpnext_caller: verifying an approval-limit card's caller failed — refusing", exc_info=True)
        return False


def rule_call() -> RuleCall | None:
    """The approval limit's call being made (``rule_check_run`` or
    ``rule_card_run``), or None."""
    return _rule_call.get()


def rule_call_for(tool: str, arguments: dict[str, Any]) -> RuleCall | None:
    """The approval-limit marker covering exactly this call (normalized
    ``tool``, the arguments without any assertion), or None."""
    call = _rule_call.get()
    if call is None or call.tool != tool or call.digest != arguments_digest(arguments):
        return None
    return call


def rule_call_refusal(call: RuleCall) -> str | None:
    """At call time, why an approval limit's call may not be signed, or
    None: the switch and the pin read again, the call still its marker's
    own kind (the check on a turn, the proposal on a tap with none), and the
    person read again from People (archived, made a demo person, a new
    email); for the card, the request's caller verified again."""
    from openexecutive.orchestrator.schedule_tools import current_session
    from openexecutive.people.store import get_person

    if call.caller.kind != "user" or call.tool not in RULE_TOOLS:
        return "rule-tool"
    if (call.tool == RULE_CHECK_TOOL) != call.in_turn:
        return "rule-tool"
    if not rules_on():
        return "rule-off"
    if rule_cards_awaiting_pin():
        return "rule-awaiting-pin"
    if call.in_turn != (current_session.get() is not None):
        return "rule-card-in-turn" if not call.in_turn else "rule-check-no-turn"
    try:
        person = get_person(call.person_id)
    except Exception:
        logger.warning("erpnext_caller: re-reading an approval limit's person failed — refusing", exc_info=True)
        return "person-read-not-a-person"
    refused = _person_refusal(person)
    if refused is None and _email_of(person) != call.caller.email:
        refused = "person-read-not-a-person"
    if refused is None and not call.in_turn and not _rule_card_caller_ok(person, call.caller.email, call.api_caller):
        refused = "rule-card-not-verified"
    return refused


def _rule_turn_refusal(email: str) -> str | None:
    """``mint``'s own read of the bound turn before it signs the rule
    purpose for the check: an attended turn none of the panel, a host page,
    another AI app, an email, a demo person, a queued run, a replay or an
    off-team sender sent, in a conversation private to its speaker, whose
    own ERP caller (``caller_for``, from the session alone) is ``email``.
    Why not, or None. Fails closed."""
    from openexecutive.orchestrator.schedule_tools import current_session

    try:
        session = current_session.get()
        if session is None or getattr(session, "unattended", False) is not False:
            return "no rule purpose outside a person's attended turn"
        if (
            any(
                getattr(session, flag, False) is not False
                for flag in (
                    "from_host", "from_mcp_client", "demo_caller", "replay", "sender_off_team",
                    "private_to_principal",
                )
            )
            or str(getattr(session, "erpnext_panel_email", None) or "")
            or str(getattr(session, "email_from", None) or "")
            or str(getattr(session, "origin_channel", "") or "").strip().lower() in ("email", "erpnext")
            or getattr(session, "run_for_person_id", None) is not None
        ):
            return "no rule purpose on the panel's, a host page's, an AI app's, an email's or a demo person's turn"
        from openexecutive.memory.history_chat import private_chat

        if not private_chat(session):
            return "no rule purpose in a conversation others read"
        if caller_for(session) != ErpnextCaller("user", email):
            return "no rule purpose for anyone but the turn's own speaker"
    except Exception:
        logger.warning("erpnext_caller: rule purpose turn checks unreadable — refusing", exc_info=True)
        return "no rule purpose while its checks can't be read"
    return None


def _rule_purpose_refusal(caller: ErpnextCaller, tool: str, arguments: dict[str, Any]) -> str | None:
    """``mint``'s own check before it signs ``purpose: "rule"``, whatever the
    gateway decided: a ``user``, ``rule_check`` or ``propose_approval_rule``
    with the vector's arguments, never on a route turn, in a script or a
    workflow, or beside another marker, with the switch on and both tools
    pinned, inside the rule marker for exactly
    this call and this caller, with the person read again from People; on
    the turn, the turn read again from the session and the stores; on the
    card, no turn at all."""
    from openexecutive.orchestrator.schedule_tools import current_session

    named = f"erpnext__{tool}"
    plain = {k: v for k, v in arguments.items() if k != ASSERTION_ARG}
    if caller.kind != "user" or named not in RULE_TOOLS:
        return "only a person's approval-limit check or card carries the rule purpose"
    if rule_arguments_refusal(named, plain) is not None:
        return "only the approval-limit shapes carry the rule purpose"
    if route_turn_kind():
        return "no rule purpose on the panel's, a host page's or an AI app's turn"
    if in_script_call() or in_workflow_call() or bound_besides_rule_call():
        return "no rule purpose inside a script, a workflow or another code marker"
    if not rules_on():
        return "approval limits are off on this install"
    if rule_cards_awaiting_pin():
        return "approval limits wait for their pin pair"
    marked = rule_call_for(named, plain)
    if marked is None or marked.caller != caller:
        return "no rule purpose outside its own marker"
    why = rule_call_refusal(marked)
    if why is not None:
        return f"no rule purpose: {why}"
    if marked.in_turn:
        return _rule_turn_refusal(caller.email) or _evidence_store_refusal(caller.email, PURPOSE_RULE)
    if current_session.get() is not None:
        return "no rule purpose for a card's proposal inside a turn"
    return None


class CallerRefused(Exception):
    """This turn may not ask ERPNext; ``message`` is for the model."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.message = message
        # A short code for the audit row and the log.
        self.reason = reason


def signing_setting() -> str:
    """``ERPNEXT_CALLER_PRIVATE_KEY``, stripped; "" when phase 2 is off."""
    from openexecutive.config import get_settings

    return (get_settings().erpnext_caller_private_key or "").strip()


def _email_of(person: Any) -> str:
    email = getattr(person, "email", None)
    return email.strip().lower() if isinstance(email, str) and "@" in email else ""


# A host turn's refusals (``_host_caller``) point to what works instead,
# naming neither this app nor ERPNext: the person sees one product.
_HOST_LOOKUP_REFUSED = (
    "Records can't be looked up in this chat right now. Say so in a sentence, "
    "without naming systems, and suggest asking in the Ask panel instead. Do "
    "not retry."
)


def _host_caller(session: Any) -> ErpnextCaller:
    """Who a host origin's turn asks ERPNext as: the person signed in to this
    app, and only them. The page proves nothing about who wrote the turn, so
    nothing it sends names anyone; the session's signed caller does
    (``api.caller``, verified per request), and the conversation must be
    private to them."""
    from openexecutive.api.caller import signing_on
    from openexecutive.memory.history_chat import private_chat
    from openexecutive.people.store import get_person

    if not (
        getattr(session, "from_web_chat", False) is True
        and getattr(session, "web_caller_signed_in", False) is True
        and signing_on()
    ):
        raise CallerRefused(_HOST_LOOKUP_REFUSED, "host_unsigned")
    pid = getattr(session, "caller_person_id", None)
    if not isinstance(pid, int) or isinstance(pid, bool):
        raise CallerRefused(_HOST_LOOKUP_REFUSED, "host_no_person")
    try:
        person = get_person(pid)
        private = private_chat(session)
    except Exception:
        logger.warning("erpnext_caller: host caller lookup failed — refusing", exc_info=True)
        raise CallerRefused(_HOST_LOOKUP_REFUSED, "lookup_failed") from None
    if person is None or not person.active or person.kind != "team":
        raise CallerRefused(_HOST_LOOKUP_REFUSED, "host_no_person")
    if not private:
        raise CallerRefused(
            "Figures are only given in a private conversation with the person who "
            "asked, and others can read this one. Say so without naming systems.",
            "shared_conversation",
        )
    email = _email_of(person)
    if not email:
        raise CallerRefused(_HOST_LOOKUP_REFUSED, "host_no_email")
    return ErpnextCaller("user", email)


def caller_for(session: Any) -> ErpnextCaller:
    """Who this turn asks ERPNext as; raises ``CallerRefused`` when no one
    may. Fails closed: no session or a failed roster read refuses."""
    from openexecutive.orchestrator.content_trust import principal_speaking
    from openexecutive.orchestrator.people_tools import teammate_on_verified_surface

    # A watch job's read first, before any session logic: it is `watch`
    # only alone, with no turn bound and no other marker set.
    watch = _watch_call.get()
    if watch is not None:
        if session is not None or other_marker_bound():
            raise CallerRefused(
                "A watch job's read runs on its own, never inside a turn or another run.",
                "watch-not-alone",
            )
        return ErpnextCaller("watch", job=watch.job)
    supplier = in_supplier_run()
    if supplier:
        return ErpnextCaller("supplier", supplier=supplier)
    if in_brief_run() or in_oversight_run() or in_authority_run():
        return ErpnextCaller("service")
    if session is None:
        raise CallerRefused("ERPNext is not available outside a conversation.", "no_session")
    panel_email = getattr(session, "erpnext_panel_email", "")
    if isinstance(panel_email, str) and "@" in panel_email and getattr(session, "unattended", False) is not True:
        return ErpnextCaller("user", panel_email.strip().lower())
    if getattr(session, "unattended", False) is True:
        raise CallerRefused(
            "ERPNext is not available in a run nobody is watching, such as a "
            "scheduled follow-up. Say so; the person can ask again in a chat.",
            "unattended",
        )
    if getattr(session, "from_host", False) is True:
        return _host_caller(session)
    try:
        if principal_speaking(session):
            from openexecutive.people.store import find_principal_person

            email = _email_of(find_principal_person())
            if not email:
                raise CallerRefused(
                    "ERPNext answers each person as their own ERPNext user, found by "
                    "email, and the account owner's People entry has no email. Say so, and "
                    "that adding the email they sign in to ERPNext with fixes it.",
                    "principal_no_email",
                )
            return ErpnextCaller("user", email)
        teammate = teammate_on_verified_surface(session)
    except CallerRefused:
        raise
    except Exception:
        logger.warning("erpnext_caller: speaker lookup failed — refusing", exc_info=True)
        raise CallerRefused(
            "ERPNext is not available right now: who is asking could not be checked.",
            "lookup_failed",
        ) from None
    if teammate is None:
        raise CallerRefused(
            "ERPNext data is shared only with people the Executive has verified, "
            "on their own turn. Say you cannot look it up for this person; do not "
            "retry with another tool.",
            "unverified",
        )
    from openexecutive.memory.history_chat import private_chat

    if not private_chat(session):
        raise CallerRefused(
            "ERPNext figures are only given in a private conversation with the "
            "person who asked, and others can read this one. Ask them to message "
            "you directly or use the web app.",
            "shared_conversation",
        )
    if getattr(session, "from_web_chat", False) is True:
        from openexecutive.api.caller import signing_on

        if not (signing_on() and getattr(session, "web_caller_signed_in", False) is True):
            raise CallerRefused(
                "ERPNext answers teammates in the web app only when sign-ins are "
                "signed (CALLER_ASSERTION_PUBLIC_KEYS). Say you cannot look it up "
                "for them here; an operator can turn signed sign-ins on.",
                "web_unsigned",
            )
    email = _email_of(teammate)
    if not email:
        raise CallerRefused(
            "ERPNext answers each person as their own ERPNext user, found by email, "
            "and this person's People entry has no email. Say you cannot look it up.",
            "teammate_no_email",
        )
    return ErpnextCaller("user", email)


def attachment_reads_on() -> bool:
    """``ERPNEXT_ATTACHMENT_READS``: whether a person may read a record's
    attachment in their own conversation at all. Fails closed."""
    try:
        from openexecutive.config import get_settings

        return get_settings().erpnext_attachment_reads is True
    except Exception:
        return False


def evidence_turn(session: Any) -> bool:
    """Whether ``session``'s turn is a person's own, on which they may read a
    document attached to an ERPNext record (``EVIDENCE_TOOL``). Plain code,
    true only when all of these hold:

    - ``ERPNEXT_ATTACHMENT_READS`` is on and per-person access is
      (``ERPNEXT_CALLER_PRIVATE_KEY``): without signed callers oe_connector
      refuses it anyway;
    - no route turn (``route_turn``) and no code marker is bound, and the
      call isn't a script's (``script_calls``);
    - the session is attended, and is none of: ERPNext's panel, a host
      origin's page, another AI app's turn, a run a teammate queued, a demo
      person's turn, an email turn or a replay;
    - the conversation is private to the speaker, the principal's included;
    - ``caller_for`` signs the turn as a ``user``: the principal on a surface
      that proved it, or a verified teammate, in the web app only under
      signed sign-ins.

    Never raises; fails closed."""
    try:
        if session is None:
            return False
        if not ((attachment_reads_on() and signing_setting()) or _evaluating(session)):
            return False
        if route_turn_kind() or any_marker_bound() or in_script_call() or in_workflow_call():
            return False
        if getattr(session, "unattended", False) is not False:
            return False
        if any(
            getattr(session, flag, False) is not False
            for flag in ("from_host", "from_mcp_client", "demo_caller", "replay", "sender_off_team")
        ):
            return False
        if getattr(session, "erpnext_panel_email", "") or getattr(session, "email_from", ""):
            return False
        if str(getattr(session, "origin_channel", "") or "").strip().lower() in ("email", "erpnext"):
            return False
        run_for = getattr(session, "run_for_person_id", None)
        if run_for is not None:
            return False
        from openexecutive.memory.history_chat import private_chat

        if not private_chat(session):
            return False
        return caller_for(session).kind == "user"
    except Exception:
        return False


def party_story_on() -> bool:
    """``ERPNEXT_PARTY_STORY``: whether a person may have a customer's or
    supplier's story told at all. Fails closed."""
    try:
        from openexecutive.config import get_settings

        return get_settings().erpnext_party_story is True
    except Exception:
        return False


def story_turn(session: Any) -> bool:
    """Whether ``session``'s turn is a person's own, on which they may read a
    customer's or supplier's story (``STORY_TOOL``). Plain code, true only
    when all of these hold:

    - ``ERPNEXT_PARTY_STORY`` is on and per-person access is
      (``ERPNEXT_CALLER_PRIVATE_KEY``): without signed callers oe_connector
      refuses it anyway;
    - the turn is on no surface ``party_story.surface_refusal`` names: no
      route turn or code marker is bound, the call isn't a script's, and the
      session is an attended turn of this app's own web Conversations, in a
      conversation private to the speaker (the principal's included), never
      ERPNext's panel, a host page's, a chat app's, an email's, another AI
      app's, a demo person's, a queued run or a replay;
    - ``caller_for`` signs the turn as a ``user``.

    Never raises; fails closed."""
    try:
        if session is None or not (signing_setting() or _evaluating_story()):
            return False
        from openexecutive.orchestrator.party_story import surface_refusal

        if surface_refusal(session) is not None:
            return False
        return caller_for(session).kind == "user"
    except Exception:
        return False


def _evaluating(session: Any) -> bool:
    """Whether an eval's stand-in for the attachment tool is bound
    (``erpnext_attachments.eval_attachments``): it stands in for the switch and
    the key on that scenario's turn only, and reaches no ERPNext."""
    from openexecutive.orchestrator.erpnext_attachments import eval_attachments

    return eval_attachments.get() is not None and session is not None


def _evaluating_files() -> bool:
    """Whether an eval's stand-in for the export is bound
    (``erp_file_tools.eval_files``): it stands in for the switch, the key and
    the pin in ``export_turn`` on that scenario's turn only, and reaches no
    ERPNext. ``export_run`` and ``mint`` never read it."""
    from openexecutive.orchestrator.erp_file_tools import eval_files

    return eval_files.get() is not None


def _evaluating_story() -> bool:
    """Whether an eval's stand-in for the story read is bound
    (``party_story.eval_story``): it stands in for the key on that scenario's
    turn only, and reaches no ERPNext. ``mint`` never reads it."""
    from openexecutive.orchestrator.party_story import eval_story

    return eval_story.get() is not None


def canonical_json(value: Any) -> str:
    """The one spelling both sides hash: sorted keys, no spaces, UTF-8."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def arguments_digest(arguments: dict[str, Any]) -> str:
    """SHA-256 (hex) of the call's arguments, the assertion itself left out."""
    plain = {k: v for k, v in arguments.items() if k != ASSERTION_ARG}
    return hashlib.sha256(canonical_json(plain).encode("utf-8")).hexdigest()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _evidence_store_refusal(email: str, purpose: str = PURPOSE_EVIDENCE) -> str | None:
    """``mint``'s own reads before it signs the evidence or story purpose,
    from the stores rather than the session's flags: a turn is bound (an
    unattended run with none never signs it), the person signed for is on
    the roster and no demo person, and the conversation is shared with
    nobody and no host origin's page wrote in it. Never a chat app's shared
    space (a channel, a group, a thread in one), nor, on a web turn, a chat
    app's conversation continued in the web app (the chat app reads it
    back), nor a conversation the store says another person owns, nor, on
    a web turn, a stored one with no owner. Why not,
    or None. Fails closed."""
    try:
        from openexecutive.memory import episodic, session_store
        from openexecutive.memory.conversation_ids import channel_namespaced, shared_space
        from openexecutive.orchestrator.schedule_tools import current_session
        from openexecutive.people.store import find_person_by_email

        session = current_session.get()
        if session is None or getattr(session, "unattended", False) is not False:
            return f"no {purpose} purpose outside a person's attended turn"
        person = find_person_by_email(email)
        if person is None or getattr(person, "demo", True) is not False:
            return f"no {purpose} purpose for a demo person or one off the roster"
        session_id = str(getattr(session, "session_id", "") or "")
        if not session_id:
            return f"no {purpose} purpose outside a stored conversation"
        if shared_space(session_id) or (
            getattr(session, "from_web_chat", False) is True and channel_namespaced(session_id)
        ):
            return f"no {purpose} purpose in a chat app's conversation others read"
        db_path = episodic.DB_PATH
        exists, owner = session_store.get_session_owner(session_id, db_path=db_path)
        if owner is not None and owner != getattr(person, "id", None):
            return f"no {purpose} purpose in a conversation someone else owns"
        if exists and owner is None and getattr(session, "from_web_chat", False) is True:
            # A stored web conversation with no owner was started by someone
            # off the roster (or before their People row was read): its
            # starter reads it back, so the person signed for doesn't own it.
            return f"no {purpose} purpose in a conversation someone else owns"
        if session_store.shared_with(session_id, db_path=db_path):
            return f"no {purpose} purpose in a shared conversation"
        if session_store.host_wrote(session_id, db_path=db_path):
            return f"no {purpose} purpose in a conversation a host page wrote in"
    except Exception:
        logger.warning("erpnext_caller: %s store checks unreadable — refusing", purpose, exc_info=True)
        return f"no {purpose} purpose while its checks can't be read"
    return None


def _story_session_refusal(email: str) -> str | None:
    """``mint``'s own read of the bound turn before it signs the story
    purpose, beside the stores': a turn of this app's own web chat that no
    chat app, panel, email, AI app, demo person, queued run or off-team
    sender sent, whose speaker (read from People by the turn's
    ``caller_person_id``) is the person signed for, in a conversation of the web chat's
    own (never an id in a chat app's namespace) that the session store says
    that speaker owns. Why not, or None."""
    from openexecutive.memory.conversation_ids import channel_namespaced
    from openexecutive.orchestrator.schedule_tools import current_session

    session = current_session.get()
    if session is None or getattr(session, "from_web_chat", False) is not True:
        return "no story purpose outside the web app's own Conversations"
    if str(getattr(session, "origin_channel", "") or "").strip():
        return "no story purpose on a chat app's, ERPNext's or an email's turn"
    if channel_namespaced(str(getattr(session, "session_id", "") or "")):
        return "no story purpose in a chat app's conversation continued in the web app"
    if any(
        getattr(session, flag, False) is not False
        for flag in ("from_host", "from_mcp_client", "demo_caller", "replay", "shared_chat")
    ) or str(getattr(session, "erpnext_panel_email", None) or ""):
        return "no story purpose on a host page's, an AI app's, a demo person's or a shared turn"
    if (
        getattr(session, "run_for_person_id", None) is not None
        or getattr(session, "sender_off_team", False) is not False
        or str(getattr(session, "email_from", None) or "")
    ):
        return "no story purpose on a queued run's, an email's or an off-team sender's turn"
    pid = getattr(session, "caller_person_id", None)
    try:
        from openexecutive.people.store import get_person

        speaker = get_person(pid) if isinstance(pid, int) and not isinstance(pid, bool) else None
    except Exception:
        return "no story purpose while its checks can't be read"
    if speaker is None or _email_of(speaker) != email:
        return "no story purpose for anyone but the turn's own speaker"
    from openexecutive.orchestrator.party_story import speakers_own

    # The session store's own word, never an eval's stand-in.
    if not speakers_own(session, store_only=True):
        return "no story purpose in a conversation that isn't the speaker's own"
    return None


def mint(
    setting: str,
    caller: ErpnextCaller,
    *,
    tool: str,
    arguments: dict[str, Any],
    now: int | None = None,
    jti: str | None = None,
    purpose: str | None = None,
) -> str:
    """One assertion for one call of ``tool`` (oe_connector's own name, e.g.
    ``run_report``) with exactly ``arguments``; ``purpose`` adds that claim
    (``PURPOSE_DRAFT``, a person's only; ``PURPOSE_EVIDENCE``, a person's
    read of a record's attachment only, never on a route turn, and only
    after ``_evidence_store_refusal``'s own reads; ``PURPOSE_STORY``, a
    person's read of one party's story only, under the same checks and
    ``_story_session_refusal``'s; ``PURPOSE_EXPORT``, a person's own export
    of ERP rows only, ``_export_purpose_refusal``'s; ``PURPOSE_RULE``, a
    person's approval limit only, ``_rule_purpose_refusal``'s). Raises
    ``ValueError`` on a malformed key; the message never includes it."""
    if caller.kind == "watch":
        if caller.email or caller.supplier or not WATCH_JOB_ID.fullmatch(caller.job):
            raise ValueError("a watch caller is named by its job's id")
        if purpose is not None or tool.startswith("draft"):
            raise ValueError("a watch job only reads: no draft tool, no purpose")
        if is_erpnext_write(f"erpnext__{tool}"):
            # Its one write is a proposal, only inside that job's own marker
            # for exactly these arguments.
            marked = proposal_call_for(f"erpnext__{tool}", {k: v for k, v in arguments.items() if k != ASSERTION_ARG})
            if marked is None or marked.job != caller.job:
                raise ValueError("a watch job writes only the proposal its runner marked")
    elif caller.job:
        raise ValueError("only a watch caller names a job")
    if caller.kind == "user" and "@" not in caller.email:
        raise ValueError("a user is named by their email")
    if caller.kind == "service" and (caller.email or caller.supplier):
        raise ValueError("the service caller names no one")
    if caller.kind == "supplier" and (caller.email or not valid_supplier(caller.supplier)):
        raise ValueError("a supplier caller is named by its Supplier in ERPNext")
    if caller.kind == "user" and caller.supplier:
        raise ValueError("a user is named by their email")
    if purpose == PURPOSE_EVIDENCE:
        # Its own check, from its own source: a person's read of a record's
        # attachment, never on a route turn the panel, a host page or another
        # AI app bound, whatever the gateway's turn rule said.
        if caller.kind != "user" or f"erpnext__{tool}" != EVIDENCE_TOOL:
            raise ValueError("only a person's read of a record's attachment carries the evidence purpose")
        if route_turn_kind():
            raise ValueError("no evidence purpose on the panel's, a host page's or an AI app's turn")
        if in_script_call() or in_workflow_call() or any_marker_bound():
            raise ValueError("no evidence purpose inside a script, a workflow or a code marker")
        if not attachment_reads_on():
            raise ValueError("attachment reads are off on this install")
        why = _evidence_store_refusal(caller.email)
        if why is not None:
            raise ValueError(why)
    elif purpose == PURPOSE_STORY:
        # Its own check, as the evidence purpose's: a person's read of one
        # party's story, never on a route turn the panel, a host page or
        # another AI app bound, whatever story_turn said.
        if caller.kind != "user" or f"erpnext__{tool}" != STORY_TOOL:
            raise ValueError("only a person's read of a party's story carries the story purpose")
        if route_turn_kind():
            raise ValueError("no story purpose on the panel's, a host page's or an AI app's turn")
        if in_script_call() or in_workflow_call() or any_marker_bound():
            raise ValueError("no story purpose inside a script, a workflow or a code marker")
        if not party_story_on():
            raise ValueError("a party's story is off on this install")
        why = _story_session_refusal(caller.email) or _evidence_store_refusal(caller.email, PURPOSE_STORY)
        if why is not None:
            raise ValueError(why)
    elif purpose == PURPOSE_EXPORT:
        # Its own check, from its own sources: a person's own export, for
        # exactly the calls its marker let through.
        why = _export_purpose_refusal(caller, tool, arguments)
        if why is not None:
            raise ValueError(why)
    elif purpose == PURPOSE_RULE:
        # Its own check, from its own sources: a person's approval-limit
        # check or card, for exactly the call its marker names.
        why = _rule_purpose_refusal(caller, tool, arguments)
        if why is not None:
            raise ValueError(why)
    elif purpose is not None and (purpose != PURPOSE_DRAFT or caller.kind != "user"):
        raise ValueError("only a person's draft carries a purpose")
    if f"erpnext__{tool}" == EXPORT_TOOL and purpose != PURPOSE_EXPORT:
        # export_rows is only ever a person's own export, under its purpose.
        raise ValueError("an export of ERP rows carries the export purpose")
    if (
        caller.kind == "user" and purpose != PURPOSE_RULE
        and f"erpnext__{tool}" in RULE_TOOLS
    ):
        # A person's rule_check or propose_approval_rule is only ever an approval
        # limit's, under its own purpose and checks.
        raise ValueError("a person's approval-limit call carries the rule purpose")
    if caller.kind == "user" and f"erpnext__{tool}" in ERPNEXT_PROPOSAL_TOOLS - RULE_TOOLS:
        # propose_rule, a Bank Transaction Rule, is only ever the bank-rules
        # job's, never a person's under any purpose.
        raise ValueError("a bank rule's proposal is only ever a watch job's")
    kid, key = load_private_key(setting)
    iat = int(time.time()) if now is None else now
    claims: dict[str, Any] = {
        "args": arguments_digest(arguments),
        "aud": AUDIENCE,
        "exp": iat + LIFETIME_S,
        "iat": iat,
        "jti": jti or secrets.token_urlsafe(18),
        "kid": kid,
        "kind": caller.kind,
        "sub": (
            caller.supplier if caller.kind == "supplier" else caller.job if caller.kind == "watch" else caller.email
        ),
        "tool": tool,
    }
    if purpose is not None:
        claims["purpose"] = purpose
    signing_input = f"{VERSION}.{_b64url(canonical_json(claims).encode('utf-8'))}"
    return f"{signing_input}.{_b64url(key.sign(signing_input.encode('ascii')))}"


def with_assertion(
    setting: str,
    caller: ErpnextCaller,
    *,
    tool: str,
    arguments: dict[str, Any],
    purpose: str | None = None,
) -> dict[str, Any]:
    """A copy of ``arguments`` carrying a fresh assertion in ``ASSERTION_ARG``,
    replacing whatever the model put there."""
    plain = {k: v for k, v in arguments.items() if k != ASSERTION_ARG}
    return {**plain, ASSERTION_ARG: mint(setting, caller, tool=tool, arguments=plain, purpose=purpose)}
