"""Who decides, read from ERPNext's own rules: oe_connector's ``may_decide``
asked by OpenExecutive's own code, one team member at a time.

**What it asks.** Whether one person on the team may decide one kind of
document (approve it at an amount, or raise a customer's credit limit) in
ERPNext, by its Authorization Rules, workflows and permissions. The answer is
one verdict (``yes``, ``no`` or ``depends``), a code and a fixed reason; never
a list of users, a record or a figure (the shared ``who_decides_vector.json``).

**Who asks.** Only this module, inside ``erpnext_caller.authority_run``,
which binds the call to its exact arguments and makes it as the ``service``
caller (the person asked is an argument, never the caller). The gateway
refuses ``erpnext__may_decide`` anywhere else, lets nothing else run inside
the marker, and never offers the tool to a model. The person is always a
People row on the team (active, not a contact, not a demo person, with an
email): nothing a model or a message writes names them.

**Who it is asked for.** A lookup names its asker, a People row on the
team (``asker_id``), and its use (``USES``); it is refused in a run nobody is
watching, and without the caller key (the call is always signed). The
callers decide whose turns may ask; this module holds the floor.

**When.** Only with ``ERPNEXT_ROLE_READS`` on here and
``oe_connector_role_reads`` on the site, and only while the tool's pin lists
it; otherwise every lookup falls back to People's scopes, and says so. Only
about a People row: a lookup takes its id, never an address, so whoever asks
can't probe an email for an ERP account or its roles.
Answers are cached ten minutes per person, email and arguments. This
install asks at most ``CALLS_PER_HOUR`` times an hour (the site allows 600),
and one asker at most ``CALLS_PER_ASKER_HOUR``, so nobody can use up the hour
for everyone. Each lookup leaves one private audit row with ids and the
verdict (a cache hit too), never the reason or an email; this side's own
pacing refusals are counted in the log, not audited.

**What it trusts.** The reason names roles, workflows and states a System
Manager wrote: callers show it wrapped as ERPNext's content, to the
principal only. An answer in another currency than the company's is dropped.
"""
from __future__ import annotations

import logging
import math
import re
import time
import unicodedata
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

# An eval's stand-in for oe_connector's who-decides reads
# (evals.who_decides_stub), bound by the eval runner for one scenario's turn
# only, for who_decides_in_erp alone: it stands in for ERPNEXT_ROLE_READS
# and the caller key in that tool's lookups (use "who_decides"), answering
# may_decide, describe_doctype and the company's currency itself, so that
# turn reaches no ERPNext. Every other use while it is bound gets "off"
# (routing, the credit raise and a card's line never act on a stand-in's
# verdict), and role_reads_on() stays the switch's alone. Nothing else sets it.
eval_who_decides: ContextVar[Any] = ContextVar("who_decides_eval", default=None)

TOOL = "erpnext__may_decide"
DECIDE_DOCTYPES = frozenset({
    "Purchase Order", "Purchase Invoice", "Purchase Receipt", "Sales Order", "Sales Invoice", "Quotation",
    "Delivery Note", "Material Request", "Dunning", "Customer",
})
ACTIONS = frozenset({"approve", "raise_credit"})
# The codes and what each decides (who_decides_vector.json, "codes").
CODES: dict[str, str] = {
    "rule_role": "yes", "rule_user": "yes", "workflow_role": "yes", "may_submit": "yes", "credit_role": "yes",
    "rule_needs_role": "no", "rule_needs_user": "no", "workflow_needs_role": "no", "self_approval": "no",
    "no_submit": "no", "no_company": "no", "credit_needs_role": "no", "no_user": "no", "not_a_decider": "no",
    "depends_discount": "depends", "depends_condition": "depends", "depends_workflow": "depends",
}
# The site's refusals this side falls back from, matched on their words.
OFF_WORDS = "Reading who decides is off on this site"
LIMITED_WORDS = "Too many who-decides reads"
REASON_MAX = 400
EMAIL_MAX = 320
CACHE_S = 600.0
CALLS_PER_HOUR = 500
CALLS_PER_ASKER_HOUR = 100
# What a lookup is for (the audit row's ``use``).
USES = frozenset({"who_decides", "route", "credit", "card_line"})
# The most people one lookup asks (erp_deciders).
ASK_MAX = 25

_RESULT_KEYS = frozenset({"decides", "code", "reason", "doctype", "company", "currency", "amount", "action"})
_CURRENCY_RE = re.compile(r"[A-Z]{3}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# Invisible characters isprintable() lets through: variation selectors, the
# grapheme joiner, Hangul fillers, the blank Braille pattern (and, kept for
# clarity, the format and direction characters it already refuses).
_HIDDEN_RE = re.compile("[\u17b4\u17b5\u180b-\u180d\u180f\ufe00-\ufe0f\U000e0100-\U000e01ef\u034f\u115f\u1160\u3164\uffa0\u2800]")
_FORMAT_RE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\U000e0000-\U000e007f]")
_calls: deque[float] = deque()
_asker_calls: dict[int, deque[float]] = {}
_cache: dict[tuple[Any, ...], tuple[float, Verdict]] = {}
# The cache hits audited this cache period, by asker and key: one row each.
_hits_audited: dict[tuple[Any, ...], float] = {}


@dataclass(frozen=True)
class Verdict:
    """One answer about one person. ``decides`` is yes, no or depends; when
    the read didn't run, ``decides`` is "" and ``fallback`` says why (off,
    limited, error, no_person, no_asker, unattended)."""

    decides: str
    code: str = ""
    reason: str = ""
    currency: str = ""
    fallback: str = ""

    @property
    def yes(self) -> bool:
        return self.decides == "yes"


def role_reads_on() -> bool:
    """``ERPNEXT_ROLE_READS``: this install reads who decides from ERPNext."""
    from openexecutive.config import get_settings

    return bool(get_settings().erpnext_role_reads)


def _team_email(person: Any) -> str:
    """The person's email when they may be asked about: active, on the team,
    not a demo person; else ""."""
    from openexecutive.delegation.gmail import normalize_email

    if (
        person is None or getattr(person, "id", None) is None or not getattr(person, "active", False)
        or getattr(person, "kind", "") != "team" or getattr(person, "demo", False)
    ):
        return ""
    email = normalize_email(getattr(person, "email", "") or "")
    return email if "@" in email and len(email) <= EMAIL_MAX else ""


def arguments(email: str, *, doctype: str, company: str, amount: float | None, action: str, own: bool) -> dict[str, Any]:
    """The call's arguments in the contract's shape; raises ValueError for
    one it would refuse."""
    if doctype not in DECIDE_DOCTYPES:
        raise ValueError("doctype")
    if action not in ACTIONS or (action == "raise_credit" and doctype != "Customer"):
        raise ValueError("action")
    if not isinstance(company, str) or not company.strip() or len(company) > 140 or not company.isprintable():
        raise ValueError("company")
    if not isinstance(own, bool):
        raise ValueError("own")
    args: dict[str, Any] = {"person": email, "doctype": doctype, "company": company, "action": action, "own": own}
    if action == "approve":
        try:
            finite = isinstance(amount, int | float) and not isinstance(amount, bool) and math.isfinite(amount)
        except OverflowError:
            finite = False
        if not finite or amount is None or amount < 0:
            raise ValueError("amount")
        args["amount"] = float(amount)
    elif amount is not None:
        raise ValueError("amount")
    return args


def parse_result(raw: Any, args: dict[str, Any], expected_currency: str) -> Verdict | None:
    """An answer in the contract's exact shape that echoes ``args`` and
    ``expected_currency`` (the company's), else None."""
    if not isinstance(raw, dict) or set(raw) != _RESULT_KEYS:
        return None
    decides, code, reason, currency = raw["decides"], raw["code"], raw["reason"], raw["currency"]
    if decides not in ("yes", "no", "depends") or CODES.get(str(code)) != decides:
        return None
    if (
        not isinstance(reason, str) or not reason or len(reason) > REASON_MAX or _CONTROL_RE.search(reason)
        or reason != reason.strip() or not reason.isprintable() or _FORMAT_RE.search(reason)
        or _HIDDEN_RE.search(reason) or _stray_marks(reason)
    ):
        return None
    if raw["doctype"] != args["doctype"] or raw["company"] != args["company"] or raw["action"] != args["action"]:
        return None
    if not isinstance(currency, str) or not _CURRENCY_RE.fullmatch(currency):
        return None
    if currency != expected_currency:
        return None
    amount = raw["amount"]
    if args["action"] == "raise_credit":
        if amount is not None:
            return None
    elif isinstance(amount, bool) or not isinstance(amount, int | float) or amount != args["amount"]:
        return None
    return Verdict(decides=str(decides), code=str(code), reason=reason, currency=currency)


def _stray_marks(text: str) -> bool:
    """Whether a combining mark follows anything but a letter, or marks
    stack past three: text that renders as nothing, or hides bytes."""
    run = 0
    for i, ch in enumerate(text):
        if unicodedata.category(ch) in ("Mn", "Me"):
            run += 1
            # After a letter, or a spacing vowel sign (Devanagari's), only.
            before = unicodedata.category(text[i - 1]) if i else ""
            if run > 3 or i == 0 or (run == 1 and not (before.startswith("L") or before == "Mc")):
                return True
        else:
            run = 0
    return False


def _room(asker_id: int, now: float) -> bool:
    mine = _asker_calls.setdefault(asker_id, deque())
    for held in (_calls, mine):
        while held and now - held[0] > 3600:
            held.popleft()
    if len(_calls) >= CALLS_PER_HOUR or len(mine) >= CALLS_PER_ASKER_HOUR:
        return False
    _calls.append(now)
    mine.append(now)
    return True


def _prune(now: float) -> None:
    for key in [k for k, (at, _v) in _cache.items() if now - at >= CACHE_S]:
        _cache.pop(key, None)
    for key in [k for k, at in _hits_audited.items() if now - at >= CACHE_S]:
        _hits_audited.pop(key, None)


def _asker_ok(asker_id: object) -> bool:
    """A People row on the team, active and not a demo person."""
    from openexecutive.people.store import get_person

    if not isinstance(asker_id, int) or isinstance(asker_id, bool):
        return False
    person = get_person(asker_id)
    return (
        person is not None and person.active and getattr(person, "kind", "") == "team"
        and not getattr(person, "demo", False)
    )


def _unattended() -> bool:
    """A scheduled run's turn (a session flagged unattended). A watch read
    bound is refused by authority_run itself; other session-less code is
    the caller's to keep out (the second PR admits only attended uses)."""
    from openexecutive.orchestrator import erpnext_caller
    from openexecutive.orchestrator.schedule_tools import current_session

    session = current_session.get()
    return (
        session is not None and getattr(session, "unattended", False) is True
    ) or erpnext_caller.watch_call() is not None


def _audit(use: str, asker_id: int | None, person_id: int, args: dict[str, Any], verdict: Verdict) -> None:
    from openexecutive.audit import log_event as audit_log

    audit_log(
        "erpnext_authority_read",
        f"Who decides in ERPNext ({use}): {verdict.decides or verdict.fallback}",
        actor="erpnext_authority",
        details={
            "use": use, "asker_id": asker_id, "person_id": person_id, "doctype": args["doctype"],
            "company": args["company"], "action": args["action"],
            "verdict": verdict.decides or "", "fallback": verdict.fallback, "code": verdict.code,
        },
        private=True,
        principal_only=True,
    )


async def may_decide(
    person_id: int, *, doctype: str, company: str, expected_currency: str, asker_id: int, use: str,
    amount: float | None = None, action: str = "approve", own: bool = False,
) -> Verdict:
    """Whether the People row ``person_id`` (read fresh) may decide this in
    ERPNext, asked for ``asker_id`` (a team member) for ``use``. Never
    raises: a lookup that can't run says why (``Verdict.fallback``), and the
    caller falls back to People's scopes. ``expected_currency`` is the
    company's: an answer in any other is dropped."""
    from openexecutive.integrations import erpnext_drafts as drafts
    from openexecutive.orchestrator import erpnext_caller
    from openexecutive.people.store import get_person

    case = eval_who_decides.get()
    if case is not None and use != "who_decides":
        # A stand-in's verdict is for who_decides_in_erp's answer only.
        return Verdict("", fallback="off")
    if not (role_reads_on() or case is not None):
        return Verdict("", fallback="off")
    if not all(isinstance(v, str) for v in (doctype, company, action, use, expected_currency)):
        return Verdict("", fallback="error")
    if use not in USES or not _asker_ok(asker_id):
        return Verdict("", fallback="no_asker")
    if _unattended():
        return Verdict("", fallback="unattended")
    if not (erpnext_caller.signing_setting() or case is not None) or not _CURRENCY_RE.fullmatch(
        expected_currency or ""
    ):
        return Verdict("", fallback="error")
    person = get_person(person_id) if isinstance(person_id, int) and not isinstance(person_id, bool) else None
    email = _team_email(person)
    if person is None or not email:
        return Verdict("", fallback="no_person")
    try:
        args = arguments(email, doctype=doctype, company=company, amount=amount, action=action, own=own)
    except ValueError:
        return Verdict("", fallback="error")
    key = (person.id, email, doctype, company, args.get("amount"), action, own, expected_currency)
    now = time.monotonic()
    _prune(now)
    # An eval's answers are its scenario's own: never cached, never read back.
    held = _cache.get(key) if case is None else None
    if held is not None:
        # One audit row per asker and question a cache period, not per hit.
        # Keyed by the entry's own time, so a refreshed answer is audited again.
        if _hits_audited.get((asker_id, key)) != held[0]:
            _hits_audited[(asker_id, key)] = held[0]
            _audit(use, asker_id, person_id, args, held[1])  # never an eval's: it isn't cached
        return held[1]
    if not _room(asker_id, now):
        # Counted in the log, not audited: a flood can't bury the audit log.
        logger.warning("erpnext_authority: this side's hourly reads are used up")
        return Verdict("", fallback="limited")
    try:
        if case is not None:
            # The eval's stand-in answers; nothing is signed or sent.
            raw = case.may_decide(args)
        else:
            with erpnext_caller.authority_run(args):
                raw = await drafts._call(TOOL, args)
    except Exception as exc:
        # The type only: an error that echoed its input would carry the email.
        logger.warning("erpnext_authority: the who-decides read failed (%s)", type(exc).__name__)
        raw = None
    checked = drafts._result(raw) if raw is not None else {}
    if "decides" in checked:
        verdict = parse_result(checked, args, expected_currency) or Verdict("", fallback="error")
    else:
        said = drafts._refusal_text(raw) if raw is not None else ""
        if OFF_WORDS in said:
            verdict = Verdict("", fallback="off")
        elif LIMITED_WORDS in said:
            verdict = Verdict("", fallback="limited")
        else:
            # Any other refusal is this side's bug: logged by code, never shown.
            logger.warning("erpnext_authority: may_decide refused a call this side built")
            verdict = Verdict("", fallback="error")
    if verdict.decides and _team_email(get_person(person_id)) != email:
        # Deactivated, or another email, while the call was out: not them.
        verdict = Verdict("", fallback="no_person")
    if verdict.decides and case is None:
        _cache[key] = (now, verdict)
        _hits_audited[(asker_id, key)] = now
    if case is None:
        # A stand-in's verdict is no ERPNext read: no audit row.
        _audit(use, asker_id, person_id, args, verdict)
    return verdict


def team() -> list[Any]:
    """The people a lookup may ask about, in ``find_approvers``' order:
    active team members, not demo, with an email; others first, the
    principal last, then the fastest response."""
    from openexecutive.people.store import list_people

    found = [p for p in list_people() if _team_email(p)]
    return sorted(found, key=lambda p: (bool(p.is_principal), p.response_sla_hours, p.id))


async def erp_deciders(
    *, doctype: str, company: str, expected_currency: str, asker_id: int, use: str, amount: float | None = None,
    action: str = "approve", own: bool = False, exclude: frozenset[int] = frozenset(), want: int = 1,
) -> tuple[list[tuple[Any, Verdict]], str]:
    """Up to ``want`` team members ERPNext says may decide this, asked in
    order, at most ``ASK_MAX``; and the fallback that stopped the lookup (""
    or one of off, limited, error, no_asker, unattended) so the caller uses
    People's scopes and says so. Someone changed or gone mid-lookup is
    skipped. ``asker_id`` must be the verified speaker, never an id a model
    gave."""
    found: list[tuple[Any, Verdict]] = []
    from openexecutive.people.store import get_person

    for listed in [p for p in team() if p.id not in exclude][:ASK_MAX]:
        verdict = await may_decide(
            int(listed.id), doctype=doctype, company=company, amount=amount, action=action, own=own, use=use,
            asker_id=asker_id, expected_currency=expected_currency,
        )
        if verdict.fallback == "no_person":
            # Changed or gone since the list was read: never named.
            continue
        if verdict.fallback:
            return found, verdict.fallback
        person = get_person(int(listed.id))
        if verdict.yes and person is not None:
            found.append((person, verdict))
            if len(found) >= want:
                break
    return found, ""
