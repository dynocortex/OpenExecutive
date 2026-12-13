"""A person's own promises from customers and suppliers
(``integrations.erpnext_promises``).

  GET  /promises               — the caller's own open promises, and those
                                 closed in the last 12 months, and their
                                 promise cards still waiting (``waiting_cards``,
                                 decision ids). Reads
                                 OpenExecutive's own rows only: never
                                 ERPNext, and never writes.
  POST /promises/record        — record one: ``doctype``, ``name``,
                                 ``maker``, ``amount`` (to pay) or ``lines``
                                 (to deliver), ``by``, ``source`` and an
                                 optional ``quote`` and ``party``. The
                                 document is read in ERPNext as the caller.
  POST /promises/check         — check the caller's promises against ERPNext
                                 as them (at most three reads a request), or
                                 the one ``id`` names.
  POST /promises/{id}/close    — close by hand: ``kept``, ``not_needed``,
                                 ``error`` or ``new_date`` with ``by``.
  POST /promises/{id}/reopen   — reopen by hand: open, and held.
  POST /promises/forget        — delete all of the caller's promises.
  GET  /promises/recordable    — the caller's own cards that offer "Record
                                 a promise" (an overdue alert's, a
                                 collections Dunning, a late-deliveries
                                 ToDo), each with its form's prefill. Own
                                 rows only; [] unless the switch covers them.
  POST /promises/{id}/follow-up — on a missed promise, leave the ToDo draft
                                 card that follows it up, checked in ERPNext
                                 as the caller.

Home shows the viewer's own (GET /today's ``promises`` and
``promises_total``, built by ``home_for``) to a request verified as them by
the same rule (``erpnext_promise_cards.caller_is_owner``), a host origin's
page included (the ERP's own Home shows them), their missed and
due ones count in its Needs you and GET /badges' Home count
(``needs_you_promises``), and those a check closed in the last day join its
Done for you. All of it reads this app's own rows, read only, never ERPNext. GET
/workspace's ``promises_on`` says whether this page answers the caller, so
the navigation lists it only then.

Each answers its owner alone, verified as themselves (``api.caller`` and
``delegation.verified.caller_refusal``); anyone else gets 404, the principal
included on a teammate's promise. A teammate only under signed sign-ins
(local login's open mode takes any email at its word), and never a call a
host origin's page made. A promise shows and is changed only while its
owner's People email is the one it was recorded under. With
``ERPNEXT_PROMISES`` off only GET and forget answer. None of these is on the
host list a host origin's page may call. ``source`` is a label for the owner
only: nothing trusts it.
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter()
logger = logging.getLogger(__name__)

_GONE = HTTPException(status_code=404, detail={"code": "not_found", "message": "That isn't there."})


class LineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item: str = Field(min_length=1, max_length=140)


class RecordIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doctype: Literal["Sales Invoice", "Purchase Order"]
    name: str = Field(min_length=1, max_length=140)
    maker: Literal["customer", "supplier"]
    by: date
    source: Literal["speaker", "card"]
    # To pay: left out for everything outstanding. To deliver: no lines for
    # every line still to receive.
    amount: float | None = None
    lines: list[LineIn] = Field(default_factory=list, max_length=50)
    party: str = Field("", max_length=140)
    quote: str | None = Field(None, max_length=400)


class CheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int | None = None


class CloseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Literal["kept", "not_needed", "error", "new_date"]
    by: date | None = None


class LineOut(BaseModel):
    item: str
    qty: float


class PromiseOut(BaseModel):
    id: int
    maker: str
    party: str
    doctype: str
    name: str
    company: str
    currency: str
    amount: float | None
    outstanding_when_made: float | None
    lines: list[LineOut]
    by: str
    made_on: str
    source: str
    quote: str | None
    state: str
    reason: str
    outcome_day: str | None
    outcome_doc: str | None
    note: str
    held: bool
    open: bool
    checked_at: str | None
    closed_at: str | None
    replaced_by: int | None
    # To pay: the invoice's outstanding at the last check; None until one.
    outstanding: float | None = None


class PromisesOut(BaseModel):
    # Whether this person may record and check promises now.
    enabled: bool
    promises: list[PromiseOut]
    # Their promise cards still waiting for a tap, newest first (decision
    # ids; each card's view is GET /decisions/{id}): the inbox watcher's
    # cards from mail sit under no chat reply. [] while the switch is off.
    waiting_cards: list[int] = Field(default_factory=list)


class CheckOut(PromisesOut):
    reads: int


class ForgetOut(BaseModel):
    promises: int
    proposals: int


class RecordableOut(BaseModel):
    # The card it is on: a draft card's decision id, or an alert's id.
    decision_id: int | None
    alert_id: int | None
    doctype: str
    name: str
    maker: str
    amount: float | None
    currency: str | None
    by: str


class RecordablesOut(BaseModel):
    cards: list[RecordableOut]


class FollowUpOut(BaseModel):
    decision_id: int
    already_waiting: bool


def _out(p: Any) -> PromiseOut:
    return PromiseOut(
        id=p.id, maker=p.maker, party=p.party, doctype=p.doctype, name=p.name, company=p.company,
        currency=p.currency, amount=p.amount, outstanding_when_made=p.outstanding_when_made,
        lines=[LineOut(item=line.item, qty=line.qty) for line in p.lines], by=p.by, made_on=p.made_on,
        source=p.source, quote=p.quote, state=p.state, reason=p.reason, outcome_day=p.outcome_day,
        outcome_doc=p.outcome_doc, note=p.note, held=p.held, open=p.live, checked_at=p.checked_at,
        closed_at=p.closed_at, replaced_by=p.replaced_by,
        outstanding=p.outstanding_checked if p.doctype == "Sales Invoice" else None,
    )


def _owner(request: Request) -> tuple[Any, Any]:
    """The caller's own active team entry and the verified API caller, or
    404: someone the API can't prove is that person, a demo person, a
    contact, or nobody on the roster."""
    from openexecutive.api import caller as api_caller
    from openexecutive.delegation.verified import caller_refusal
    from openexecutive.people.store import get_person

    who = api_caller.caller(request)
    if who.surface == api_caller.HOST_SURFACE:
        raise _GONE
    try:
        person_id = api_caller.person_id_for(who)
        person = get_person(person_id) if person_id is not None else None
    except Exception:
        logger.warning("promises: caller lookup failed")
        raise _GONE from None
    email = (getattr(person, "email", None) or "").strip().lower()
    if (
        person is None or person.id is None or not person.active or person.kind != "team" or person.demo
        or "@" not in email or caller_refusal(who, email) is not None
    ):
        raise _GONE
    if not person.is_principal and not api_caller.signing_on():
        raise _GONE
    return person, who


def promises_on(request: Request) -> bool:
    """Whether the Promises page answers the caller: they are its owner as
    the routes verify one, and the switch covers them (GET /workspace's
    ``promises_on``). Never raises."""
    from openexecutive.integrations import erpnext_promises as store

    try:
        person, _ = _owner(request)
        return store.covers(person)
    except HTTPException:
        return False
    except Exception:
        logger.warning("promises: couldn't tell whether the page answers the caller")
        return False


def home_viewer(person: Any, who: Any) -> bool:
    """Whether Home shows ``person``'s own promises to the API caller
    ``who``: verified as them by the rule every promise route keeps
    (``erpnext_promise_cards.caller_is_owner``: an active team member with an
    email who isn't a demo person, ``caller_refusal`` passing, signed
    sign-ins for a teammate), and covered by the switch. A host origin's
    page is accepted (``allow_host``): the ERP's own Home shows the
    signed-in person these read-only rows and their count. The /promises
    routes still refuse it."""
    from openexecutive.integrations import erpnext_promises as store
    from openexecutive.integrations.erpnext_promise_cards import caller_is_owner

    if person is None or getattr(person, "id", None) is None or getattr(person, "demo", False) is not False:
        return False
    return caller_is_owner(who, person, allow_host=True) and store.covers(person)


def home_for(person: Any, who: Any) -> Any:
    """``person``'s own promises as Home shows them to ``who``
    (``erpnext_promises.HomeView``), or None when Home shows none."""
    from openexecutive.integrations import erpnext_promises as store

    if not home_viewer(person, who):
        return None
    return store.home(person.id, store.email_of(person))


def needs_you_promises(person_id: int | None, who: Any) -> int:
    """The viewer's missed and due promises, for Home's Needs you count (GET
    /today and GET /badges alike). Never raises."""
    from openexecutive.people.store import get_person

    if person_id is None:
        return 0
    try:
        view = home_for(get_person(person_id), who)
    except Exception:
        logger.warning("promises: counting the viewer's promises failed")
        return 0
    return view.needs_you if view is not None else 0


def _refused(refused: Any) -> HTTPException:
    from openexecutive.prompts.connected_systems import in_product_reply

    return HTTPException(
        status_code=refused.status, detail={"code": refused.code, "message": in_product_reply(refused.message)},
    )


def _listed(person: Any) -> PromisesOut:
    from openexecutive.integrations import erpnext_promises as store
    from openexecutive.integrations.erpnext_promise_cards import waiting_cards

    enabled = store.covers(person)
    return PromisesOut(
        enabled=enabled,
        promises=[_out(p) for p in store.listed(person.id, store.email_of(person))],
        waiting_cards=waiting_cards(person.id) if enabled else [],
    )


@router.get("/promises", response_model=PromisesOut)
def get_promises(request: Request) -> PromisesOut:
    person, _ = _owner(request)
    return _listed(person)


@router.post("/promises/record", response_model=PromiseOut)
async def record_promise(body: RecordIn, request: Request) -> PromiseOut:
    from openexecutive.integrations import erpnext_promises as store

    person, who = _owner(request)
    if not store.covers(person):
        raise _GONE
    terms = store.Terms(
        doctype=body.doctype, name=body.name.strip(), maker=body.maker, by=body.by.isoformat(),
        source=body.source, amount=body.amount, items=tuple(line.item.strip() for line in body.lines),
        party=body.party.strip(), quote=(body.quote or "").strip() or None,
    )
    try:
        return _out(await store.record(person, who, terms))
    except store.PromiseRefused as refused:
        raise _refused(refused) from None


@router.post("/promises/check", response_model=CheckOut)
async def check_promises(request: Request, body: CheckIn | None = None) -> CheckOut:
    from openexecutive.integrations import erpnext_promises as store

    person, who = _owner(request)
    if not store.covers(person):
        raise _GONE
    try:
        result = await store.check(person, who, promise_id=body.id if body is not None else None)
    except store.PromiseRefused as refused:
        raise _refused(refused) from None
    listed = _listed(person)
    return CheckOut(
        enabled=listed.enabled, promises=listed.promises, waiting_cards=listed.waiting_cards, reads=result.reads,
    )


@router.post("/promises/forget", response_model=ForgetOut)
def forget_promises(request: Request) -> ForgetOut:
    from openexecutive.integrations import erpnext_promises as store

    person, _ = _owner(request)
    counts = store.forget(person.id)
    return ForgetOut(promises=counts["promises"], proposals=counts["proposals"])


@router.get("/promises/recordable", response_model=RecordablesOut)
def get_recordable(request: Request) -> RecordablesOut:
    from openexecutive.integrations.erpnext_promise_cards import recordable

    person, _ = _owner(request)
    try:
        found = recordable(person)
    except Exception:
        logger.warning("promises: the recordable cards couldn't be read")
        found = []
    return RecordablesOut(cards=[RecordableOut(**c) for c in found])


@router.post("/promises/{promise_id}/follow-up", response_model=FollowUpOut)
async def follow_up_promise(promise_id: int, request: Request) -> FollowUpOut:
    from openexecutive.integrations import erpnext_promises as store
    from openexecutive.integrations.erpnext_promise_cards import CardRefused, follow_up

    person, who = _owner(request)
    if not store.covers(person):
        raise _GONE
    try:
        decision_id, new = await follow_up(person, who, promise_id)
    except CardRefused as refused:
        raise _refused(refused) from None
    return FollowUpOut(decision_id=decision_id, already_waiting=not new)


@router.post("/promises/{promise_id}/close", response_model=PromiseOut)
def close_promise(promise_id: int, body: CloseIn, request: Request) -> PromiseOut:
    from openexecutive.integrations import erpnext_promises as store

    person, _ = _owner(request)
    if not store.covers(person):
        raise _GONE
    try:
        return _out(store.close(
            person, promise_id, body.outcome, new_by=body.by.isoformat() if body.by is not None else None,
        ))
    except store.PromiseRefused as refused:
        raise _refused(refused) from None


@router.post("/promises/{promise_id}/reopen", response_model=PromiseOut)
def reopen_promise(promise_id: int, request: Request) -> PromiseOut:
    from openexecutive.integrations import erpnext_promises as store

    person, _ = _owner(request)
    if not store.covers(person):
        raise _GONE
    try:
        return _out(store.reopen(person, promise_id))
    except store.PromiseRefused as refused:
        raise _refused(refused) from None
