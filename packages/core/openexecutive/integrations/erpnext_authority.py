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

**When.** Only with ``ERPNEXT_ROLE_READS`` on here and
``oe_connector_role_reads`` on the site, and only once the tool's pin lists
it; until then every lookup falls back to People's scopes, and says so.
Answers are cached ten minutes per person and arguments, and this install
asks at most ``CALLS_PER_HOUR`` times an hour (the site allows 600). Each
call leaves one private audit row with ids and the verdict, never the reason.

**What it trusts.** The reason names roles, workflows and states a System
Manager wrote: callers show it wrapped as ERPNext's content, to the
principal only. An answer in another currency than the company's is dropped.
"""
from __future__ import annotations

import logging
import math
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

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
# The most people one lookup asks (erp_deciders).
ASK_MAX = 25

_RESULT_KEYS = frozenset({"decides", "code", "reason", "doctype", "company", "currency", "amount", "action"})
_CURRENCY_RE = re.compile(r"[A-Z]{3}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_calls: deque[float] = deque()
_cache: dict[tuple[Any, ...], tuple[float, Verdict]] = {}


@dataclass(frozen=True)
class Verdict:
    """One answer about one person. ``decides`` is yes, no or depends; when
    the read didn't run, ``decides`` is "" and ``fallback`` says why (off,
    limited, error, no_person, not_connected)."""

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
    if not isinstance(company, str) or not company.strip() or len(company) > 140:
        raise ValueError("company")
    args: dict[str, Any] = {"person": email, "doctype": doctype, "company": company, "action": action, "own": own}
    if action == "approve":
        if isinstance(amount, bool) or not isinstance(amount, int | float) or not math.isfinite(amount) or amount < 0:
            raise ValueError("amount")
        args["amount"] = float(amount)
    elif amount is not None:
        raise ValueError("amount")
    return args


def parse_result(raw: Any, args: dict[str, Any], expected_currency: str = "") -> Verdict | None:
    """An answer in the contract's exact shape that echoes ``args`` (and, when
    given, ``expected_currency``), else None."""
    if not isinstance(raw, dict) or set(raw) != _RESULT_KEYS:
        return None
    decides, code, reason, currency = raw["decides"], raw["code"], raw["reason"], raw["currency"]
    if decides not in ("yes", "no", "depends") or CODES.get(str(code)) != decides:
        return None
    if (
        not isinstance(reason, str) or not reason or len(reason) > REASON_MAX or _CONTROL_RE.search(reason)
        or reason != reason.strip()
    ):
        return None
    if raw["doctype"] != args["doctype"] or raw["company"] != args["company"] or raw["action"] != args["action"]:
        return None
    if not isinstance(currency, str) or not _CURRENCY_RE.fullmatch(currency):
        return None
    if expected_currency and currency != expected_currency:
        return None
    amount = raw["amount"]
    if args["action"] == "raise_credit":
        if amount is not None:
            return None
    elif isinstance(amount, bool) or not isinstance(amount, int | float) or float(amount) != args["amount"]:
        return None
    return Verdict(decides=str(decides), code=str(code), reason=reason, currency=currency)


def _room(now: float) -> bool:
    while _calls and now - _calls[0] > 3600:
        _calls.popleft()
    if len(_calls) >= CALLS_PER_HOUR:
        return False
    _calls.append(now)
    return True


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
    person: Any, *, doctype: str, company: str, amount: float | None = None, action: str = "approve",
    own: bool = False, use: str = "who_decides", asker_id: int | None = None, expected_currency: str = "",
) -> Verdict:
    """Whether ``person`` (a People row) may decide this in ERPNext. Never
    raises: a lookup that can't run says why (``Verdict.fallback``), and the
    caller falls back to People's scopes."""
    from openexecutive.integrations import erpnext_drafts as drafts
    from openexecutive.orchestrator import erpnext_caller

    if not role_reads_on():
        return Verdict("", fallback="off")
    email = _team_email(person)
    if not email:
        return Verdict("", fallback="no_person")
    try:
        args = arguments(email, doctype=doctype, company=company, amount=amount, action=action, own=own)
    except ValueError:
        return Verdict("", fallback="error")
    key = (person.id, doctype, company, args.get("amount"), action, own, expected_currency)
    now = time.monotonic()
    held = _cache.get(key)
    if held is not None and now - held[0] < CACHE_S:
        return held[1]
    if not _room(now):
        verdict = Verdict("", fallback="limited")
        _audit(use, asker_id, int(person.id), args, verdict)
        return verdict
    try:
        with erpnext_caller.authority_run(args):
            raw = await drafts._call(TOOL, args)
    except Exception:
        logger.warning("erpnext_authority: the who-decides read failed", exc_info=True)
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
    if verdict.decides:
        _cache[key] = (now, verdict)
    _audit(use, asker_id, int(person.id), args, verdict)
    return verdict


def team() -> list[Any]:
    """The people a lookup may ask about, in ``find_approvers``' order:
    active team members, not demo, with an email; others first, the
    principal last, then the fastest response."""
    from openexecutive.people.store import list_people

    found = [p for p in list_people() if _team_email(p)]
    return sorted(found, key=lambda p: (bool(p.is_principal), p.response_sla_hours, p.id))


async def erp_deciders(
    *, doctype: str, company: str, amount: float | None = None, action: str = "approve", own: bool = False,
    exclude: frozenset[int] = frozenset(), want: int = 1, use: str = "who_decides", asker_id: int | None = None,
    expected_currency: str = "",
) -> tuple[list[tuple[Any, Verdict]], str]:
    """Up to ``want`` team members ERPNext says may decide this, asked in
    order, at most ``ASK_MAX``; and the fallback that stopped the lookup ("",
    off, limited, error) so the caller uses People's scopes and says so."""
    found: list[tuple[Any, Verdict]] = []
    for person in [p for p in team() if p.id not in exclude][:ASK_MAX]:
        verdict = await may_decide(
            person, doctype=doctype, company=company, amount=amount, action=action, own=own, use=use,
            asker_id=asker_id, expected_currency=expected_currency,
        )
        if verdict.fallback in ("off", "limited", "error"):
            return found, verdict.fallback
        if verdict.yes:
            found.append((person, verdict))
            if len(found) >= want:
                break
    return found, ""
