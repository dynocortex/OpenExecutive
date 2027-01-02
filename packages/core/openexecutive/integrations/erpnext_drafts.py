"""ERPNext drafts a person approves: ``propose_erpnext_draft`` and its cards.

ERPNext phase 4 (design: oe_connector's ``docs/erpnext-integration.md``,
"Writes come last", and ``docs/finished_work/erpnext-phase4-plan.md``). The Executive can
prepare ERPNext documents as unsubmitted drafts: in 4a a ToDo (a follow-up
assigned to someone) and a Material Request (a restock); in 4b a Quotation
(to a customer) and a Purchase Order (to a supplier), which ERPNext prices
(``PRICED``). An install offers only the DocTypes ``ERPNEXT_DRAFT_DOCTYPES``
lists (``enabled_doctypes``), by default 4a's two. Nothing is written until a
person taps Approve on a card that shows exactly what will be written, and
then once, with no model call. A person finishes every document in ERPNext:
nothing here submits, cancels, amends, deletes or sends.

**Propose** (``handle_propose``). The model gives the DocType and its fields.
They are checked for shape here (``check_fields``: only the fields
oe_connector takes, the right types and lengths), then by oe_connector itself,
as the asking person, without saving (``erpnext__draft_check``, inside
``erpnext_caller.draft_check_run``, the only way the gateway lets it through
from a turn). What it returns fills in the card (``card_view``), as plain
text labelled as ERPNext's. Offered only where ERPNext reads are, to the
person speaking for themselves (``offer_refusal``, ``_proposer``): the
principal, and with ``ERPNEXT_DRAFTS_TEAMMATES`` (4b) a verified teammate in
a conversation nobody else reads. In ERPNext's own panel, the team member
whose People email is the ERPNext user oe_connector signed may have one
proposed too, under the same rules; ERPNext's word is no proof of who is
speaking, so that card is approved only in the OpenExecutive web app,
signed in (``approve``). Never on an unattended run, a turn private to the
principal, an email turn or a turn that read their mail
(``delegation.lockdown``).

**The card** is an ``erpnext_draft`` decision for that person, theirs alone
(``approver_only``) and never an alert: ``CARDS_PER_TURN`` a turn,
``OPEN_CARDS_MAX`` waiting, dropped after ``CARD_TTL``. It is shown on Today
and in the chat that proposed it (``GET /erpnext/drafts``).

**Approve** (``approve``, from ``POST /decisions/{id}/approve``). Only the
card's person, known to the API as them (``verified.caller_refusal``). The
card is claimed first, so it runs once; then the stored call is made exactly
as stored, inside ``erpnext_caller.draft_executor_run``: the only marker under
which the gateway passes a draft tool, signed as the approver with
``purpose: "draft"``. oe_connector inserts it as their ERPNext user, with
``docstatus = 0``, keyed by the card (``idempotency_key``), so a retried
approval returns the same draft. On failure the card waits again with the
reason (``last_error``), up to ``ATTEMPTS_MAX`` tries. A card an approval
closes keeps our own code for why (``closed_code``), and the conversation's
later turns are told what became of its cards in fixed words, never the ERP's
(``decided_cards_note``, in the user turn).

**Only what the card showed.** ``draft_check`` returns a fingerprint of the
draft it read; the card keeps it and the approval sends it back
(``expected_fingerprint``). oe_connector builds the draft again then, and
makes nothing if it now comes out differently (a source document, a price
or a rate changed since): that card is closed with the reason
(``CHANGED_SINCE_PROPOSED``), and asking again leaves a card with the draft
as it is now. Asking again while the card still waits, when ERPNext now reads
it differently, closes that card and leaves a new one: a card is never
changed under a screen that shows it.

Take the lead never makes one: unattended runs are not offered the tool, and
the gateway refuses every ``erpnext__draft*`` call outside the executor's
marker, so a draft always waits on its card.

**A watch job's cards** (``leave_job_card``, ``source: "watch"``): a job's
code builds the card's fields (never a model), ERPNext checks them as the
job's reviewer (``erpnext_caller.draft_check_for_job``), and the card goes
through ``propose`` like any other, for the reviewer, keyed by the job's
finding. Approving one also needs (``_job_approval``): the job registered
and on, the approver its stored and current reviewer (never the principal,
never a demo person), the fields as the job's ``check_fields`` builds them,
a fingerprint, and **separation of duties** whatever ``ERPNEXT_DRAFT_SOD``
says: whoever set the job up (``configured_by_person_id``) never approves its
cards, and a card whose configurer is gone is refused too
(``SOD_JOB_TEXT`` / ``SOD_CONFIGURER_GONE_TEXT``, closed as ``sod_refused``). The write tool then gets
``asked_by: "job:<id>"`` and ``configured_by``, the configurer's current
email, so oe_connector applies its own rule as well. A job's card may change
an existing document (the payment-checks job's hold on a draft invoice,
``draft_update``) or, only from that job, put ERPNext's own Block Invoice on
a submitted one (``integrations.erpnext_block``, checked again at approval:
the job's setting, ``ERPNEXT_BLOCK_INVOICE`` and the pin), or, only from the
bank-matching job, reconcile a bank line with its vouchers
(``integrations.erpnext_match``: ``ERPNEXT_BANK_MATCH``, the pin, the slice
of ERPNext's check stored with the card, and the approver's day cap), or,
only from the invoice-capture job, fill a supplier's mailed draft Purchase
Invoice from the order or receipt it bills (``integrations.erpnext_fill``:
``ERPNEXT_INVOICE_FILL``, the pin, the owner's sender gate on the stored
slice, the assignee, and the approver's day cap).
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

DECISION_CLASS = "erpnext_draft"
PROPOSE = "propose_erpnext_draft"

# What may be drafted, and the oe_connector tool that inserts each. An
# install offers only those ERPNEXT_DRAFT_DOCTYPES lists (enabled_doctypes).
DRAFT_TOOLS: dict[str, str] = {
    "ToDo": "erpnext__draft_todo",
    "Material Request": "erpnext__draft_material_request",
    # Phase 4b: they face a customer or commit money once submitted.
    "Quotation": "erpnext__draft_quotation",
    "Purchase Order": "erpnext__draft_purchase_order",
    # Phase 0 (S2): a payment reminder for an overdue invoice. Submitting it
    # sends nothing; the letter goes out only when a person prints or emails it.
    "Dunning": "erpnext__draft_dunning",
    # A customer's dispute of one invoice, recorded in oe_connector's own
    # OE Dispute (it stops reminders for that invoice and decides nothing),
    # and against an open one only, a credit note (a return Sales Invoice)
    # or a return Delivery Note. Each stays off until ERPNEXT_DRAFT_DOCTYPES
    # lists it and its tool is pinned (connected_systems.erpnext_draft_doctypes).
    # The shared contract: tests/fixtures/erpnext/disputes_vector.json.
    "OE Dispute": "erpnext__draft_dispute",
    "Sales Invoice": "erpnext__draft_credit_note",
    "Delivery Note": "erpnext__draft_return_delivery",
    # A transfer between two of the company's own warehouses (a Material
    # Transfer Stock Entry). It moves stock only when a person submits it,
    # at the valuation of that moment; oe_connector sets the type, the units
    # and each line's warehouses itself, and never a rate or a date.
    "Stock Entry": "erpnext__draft_stock_transfer",
}
def drafts_off_text(doctype: object) -> str:
    """The refusal for a kind of draft that isn't turned on, in its words
    (integrations.erpnext_words): "Purchase order drafts are turned off here."."""
    from openexecutive.integrations import erpnext_words

    if not isinstance(doctype, str) or doctype not in DRAFT_TOOLS:
        return "Drafts of this kind are turned off here."
    return f"{erpnext_words.capitalised(erpnext_words.kind_words(doctype))} drafts are turned off here."
# The drafts ERPNext prices: its draft_check returns each line's rate and
# amount and the totals (a missing rate comes from its price list).
PRICED: frozenset[str] = frozenset({"Quotation", "Purchase Order"})
# The dispute kinds, by DocType as the vector keys them: a Sales Invoice is
# only ever a credit note here, and a Delivery Note only a return.
DISPUTE = "OE Dispute"
CREDIT_NOTE = "Sales Invoice"
RETURN_DELIVERY = "Delivery Note"
DISPUTE_KINDS: frozenset[str] = frozenset({DISPUTE, CREDIT_NOTE, RETURN_DELIVERY})
# What each is called on a card, in a chip and in the conversation's note.
KIND_NOUNS: dict[str, str] = {DISPUTE: "dispute", CREDIT_NOTE: "credit note", RETURN_DELIVERY: "return delivery"}
DISPUTE_REASONS = ("Short shipped", "Damaged", "Wrong price", "Not received", "Wrong item", "Other")
DISPUTE_NOTE_MAX = 300
ROW_MAX = 10_000
# The vector's demo_refusal: a demo account never records a dispute, a credit
# note or a return, at proposal or approval.
DEMO_REFUSAL = "A demo account doesn't record disputes, credit notes or returns."
# A teammate's card of these kinds is approved only signed in as themselves.
OWN_SIGN_IN_TEXT = (
    "A dispute, credit note or return card is approved only by its own person, signed in as themselves."
)
# What a dispute's card says, in code's words.
DISPUTE_CARD_WORDS = (
    "Recording it stops reminders for this invoice. Anyone who may read the invoice in the ERP reads the "
    "dispute and its note. It decides nothing about who is right."
)
# How oe_connector refuses a reminder (build_dunning) for an invoice with an
# open dispute (the vector's ``disputed.words``): matched by its start only.
DISPUTED_CODE = "DISPUTED: This invoice has an open dispute"
DISPUTED_TEXT = "This invoice has an open dispute in the ERP, so no reminder was made and the card is closed."
# Added to a waiting reminder card once its invoice's dispute is recorded here.
DISPUTED_FLAG_NOTE = (
    "This invoice now has an open dispute in the ERP. Approving this reminder will be refused and the card "
    "closed; dismiss it if it isn't needed."
)
# The most of ERPNext's own notes and unreadable parts a dispute card keeps.
ERP_NOTES_MAX = 10
# The records behind a dispute ERPNext may say it couldn't read as the
# person; any other name is counted, never shown in the app's words.
NOT_SHOWN_DOCTYPES = frozenset({
    "Customer", "Delivery Note", "Item", "Item Price", "Price List", "Quality Inspection", "Sales Invoice",
    "Sales Order",
})

CARDS_PER_TURN = 3
OPEN_CARDS_MAX = 10
CARD_TTL = timedelta(days=3)
ATTEMPTS_MAX = 5
CALL_TIMEOUT_S = 60.0
MAX_LINES = 20
TEXT_MAX = 1000
NAME_MAX = 140
WHY_MAX = 300
QTY_MAX = 1_000_000
# oe_connector's own bound on a line's rate (drafts._priced_lines).
RATE_MAX = 1_000_000_000
# On a card asked for in ERPNext's panel, whose word named the person.
PANEL_NOTE = (
    "Asked for in the ERP's panel. Approve it only if you asked for it there; "
    "otherwise dismiss it."
)
# On a card asked for from ERPNext's desk: signed in, but the turn's
# words came through another app's page, which a script there may have written.
DESK_NOTE = (
    "Asked for from the ERP's desk. Approve it only if you asked for it there; "
    "otherwise dismiss it."
)
# Where a card was asked for, when not in this app's own chat.
ASKED_IN_PANEL = "erpnext_panel"
ASKED_IN_DESK = "erpnext_desk"
# What the card shows of any one ERPNext value, and of a failure.
SHOWN_MAX = 300

_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# oe_connector's own key rule (drafts._KEY_RE).
_KEY_RE = re.compile(r"[A-Za-z0-9_:.-]{8,140}")
# A draft's name as ERPNext gives it (MAT-MR-2026-00012, a ToDo's hash).
_DOC_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._/-]{0,139}")
# draft_check's fingerprint of the draft a card shows (oe_connector's
# drafts.fingerprint), and how oe_connector's refusal of a draft that no
# longer matches it begins (drafts.CHANGED_SINCE_PROPOSED): keep both in step.
_FINGERPRINT_RE = re.compile(r"[0-9a-f]{64}")
CHANGED_SINCE_PROPOSED = "This draft changed since its card was proposed"
# How oe_connector's separation-of-duties refusal begins (drafts.SOD_REFUSED).
SOD_REFUSED = "Separation of duties"
_CURRENCY_RE = re.compile(r"[A-Z]{3}")

_TODO_FIELDS = frozenset({"description", "allocated_to", "priority", "date", "reference_type", "reference_name"})
_MR_FIELDS = frozenset({"company", "material_request_type", "schedule_date", "items"})
_MR_LINE_FIELDS = frozenset({"item_code", "qty", "warehouse"})
_QUOTATION_FIELDS = frozenset({"company", "customer", "valid_till", "items"})
_PO_FIELDS = frozenset({"company", "supplier", "schedule_date", "items", "material_request", "supplier_quotation"})
_PRICED_LINE_FIELDS = frozenset({"item_code", "qty", "rate", "warehouse"})
_DUNNING_FIELDS = frozenset({"sales_invoice", "dunning_type", "posting_date"})
# How oe_connector refuses a Dunning whose invoice gained an overdue
# installment after the card's check (build_dunning): nothing was made, and
# approving again would refuse again, so the card closes as changed.
_DUNNING_STALE = "posting_date must be after every overdue installment"
# What the card shows of the letter's text: a preview, marked when cut.
LETTER_SHOWN_MAX = 600
# How much of a letter's text is read to make that preview.
LETTER_READ_MAX = 20_000


def enabled_doctypes() -> tuple[str, ...]:
    """The DocTypes this install drafts (``connected_systems.erpnext_draft_doctypes``)."""
    from openexecutive.config import get_settings
    from openexecutive.prompts.connected_systems import erpnext_draft_doctypes

    return erpnext_draft_doctypes(get_settings())


class ApproveRefused(Exception):
    """Why an approval was refused: an HTTP status, a code and what to tell them."""

    def __init__(self, status: int, code: str, message: str) -> None:
        # Shown to the person as it is: in the product's words on an install
        # with a name ("changed in the ERP", never the part's name).
        from openexecutive.prompts.connected_systems import in_product_reply

        message = in_product_reply(message)
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass
class DraftCard:
    decision_id: int
    created_at: str
    expires_at: str
    why: str
    doctype: str
    # What will be written, as ERPNext checked it: label and value pairs, and
    # a Material Request's lines.
    fields: list[dict[str, str]] = field(default_factory=list)
    lines: list[dict[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # Why the last approval didn't make it, when it was tried.
    last_error: str = ""
    # Where it was asked for when that was not OpenExecutive itself:
    # "erpnext_panel" (ERPNext's word named the person), "erpnext_desk"
    # (ERPNext's desk page sent the words, signed in), else "".
    asked_in: str = ""
    # "create" for a new draft; "update" or "comment" for a card that
    # changes or comments on an existing document (erpnext_changes); "credit"
    # for a credit-limit raise (erpnext_credit); "block" for a hold on a
    # submitted supplier invoice (erpnext_block); "match" for a bank line
    # matched with its vouchers (erpnext_match); "fill" for a supplier's
    # mailed draft invoice filled from its order or receipt (erpnext_fill).
    operation: str = "create"
    # A credit-limit raise ERPNext reads differently now than when the card
    # was left (erpnext_credit.recheck, GET /erpnext/drafts only): approving
    # it is refused.
    changed: bool = False
    # A Dunning card ERPNext's answer for its invoice flagged
    # (integrations.erpnext_card_keep_up, GET /erpnext/drafts only): the page
    # asks for its check (POST /erpnext/drafts/{id}/recheck).
    flagged: bool = False
    # A watch job's card: the job's title (code's), and the reason step's
    # line for it, a model's words shown as "Why now".
    job_title: str = ""
    why_now: str = ""
    # A dispute card's records, as ERPNext's check read them
    # (``erpnext_evidence.parse_evidence``): for the person's eyes only, never
    # in the model's copy of the card.
    evidence: list[dict[str, Any]] = field(default_factory=list)
    # ERPNext's own lines beside them (the check's notes): the ERP's text,
    # shown apart from the card's notes and labelled as the ERP's.
    erp_notes: list[str] = field(default_factory=list)


def _one_line(value: Any, limit: int = SHOWN_MAX) -> str:
    from openexecutive.utils.prompt_blocks import plain

    return " ".join(plain(str(value if value is not None else "")).split())[:limit].strip()


def _error(message: str) -> str:
    return json.dumps({"error": message})


# ---------------------------------------------------------------------------
# What a draft may say
# ---------------------------------------------------------------------------

def _name(value: Any, label: str, *, required: bool) -> str | None:
    if value in (None, ""):
        if required:
            raise ValueError(f"`{label}` is required.")
        return None
    if not isinstance(value, str):
        raise ValueError(f"`{label}` must be text.")
    text = _one_line(value, NAME_MAX + 1)
    if not text and required:
        raise ValueError(f"`{label}` is required.")
    if len(text) > NAME_MAX:
        raise ValueError(f"`{label}` is longer than {NAME_MAX} characters.")
    return text or None


def _date(value: Any, label: str, *, required: bool) -> str | None:
    if value in (None, ""):
        if required:
            raise ValueError(f"`{label}` is required, as YYYY-MM-DD.")
        return None
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value.strip()):
        raise ValueError(f"`{label}` must be a date as YYYY-MM-DD.")
    try:
        datetime.strptime(value.strip(), "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"`{label}` is not a real date.") from None
    return value.strip()


def _todo(fields: dict[str, Any]) -> dict[str, Any]:
    from openexecutive.utils.prompt_blocks import plain

    extra = set(fields) - _TODO_FIELDS
    if extra:
        raise ValueError(f"A ToDo takes only {', '.join(sorted(_TODO_FIELDS))}; not {', '.join(sorted(extra))}.")
    description = fields.get("description")
    if not isinstance(description, str) or not plain(description).strip():
        raise ValueError("`description` is required: what the follow-up is.")
    text = plain(description).strip()
    if len(text) > TEXT_MAX:
        raise ValueError(f"`description` is longer than {TEXT_MAX} characters.")
    out: dict[str, Any] = {
        "description": text,
        "allocated_to": _name(fields.get("allocated_to"), "allocated_to", required=True),
    }
    priority = fields.get("priority")
    if priority not in (None, ""):
        if priority not in ("Low", "Medium", "High"):
            raise ValueError("`priority` must be Low, Medium or High.")
        out["priority"] = priority
    if (due := _date(fields.get("date"), "date", required=False)) is not None:
        out["date"] = due
    reference_type = _name(fields.get("reference_type"), "reference_type", required=False)
    reference_name = _name(fields.get("reference_name"), "reference_name", required=False)
    if bool(reference_type) != bool(reference_name):
        raise ValueError("Give `reference_type` and `reference_name` together (e.g. Sales Invoice and its name), or neither.")
    if reference_type:
        out["reference_type"], out["reference_name"] = reference_type, reference_name
    return out


def _only(fields: dict[str, Any], allowed: frozenset[str], doctype: str) -> None:
    extra = set(fields) - allowed
    if extra:
        raise ValueError(f"A {doctype} takes only {', '.join(sorted(allowed))}; not {', '.join(sorted(extra))}.")


def _lines(items: Any, *, priced: bool, warehouse_required: bool) -> list[dict[str, Any]]:
    """A draft's item lines: item_code, qty and a warehouse, and on a priced
    draft an optional rate (left out, ERPNext's price list sets it)."""
    allowed = _PRICED_LINE_FIELDS if priced else _MR_LINE_FIELDS
    listed = "item_code, qty, rate and warehouse" if priced else "item_code, qty and warehouse"
    if not isinstance(items, list) or not items:
        raise ValueError(f"`items` must be a list of {{{', '.join(sorted(allowed))}}}.")
    if len(items) > MAX_LINES:
        raise ValueError(f"At most {MAX_LINES} items on one draft.")
    lines: list[dict[str, Any]] = []
    for number, raw in enumerate(items, start=1):
        if not isinstance(raw, dict) or set(raw) - allowed:
            raise ValueError(f"Item {number}: give only {listed}.")
        qty = raw.get("qty")
        if isinstance(qty, bool) or not isinstance(qty, int | float) or not 0 < qty <= QTY_MAX:
            raise ValueError(f"Item {number}: `qty` must be a positive number.")
        line: dict[str, Any] = {
            "item_code": _name(raw.get("item_code"), f"item {number} item_code", required=True),
            "qty": qty,
        }
        rate = raw.get("rate")
        if rate is not None:
            if isinstance(rate, bool) or not isinstance(rate, int | float) or not 0 <= rate <= RATE_MAX:
                raise ValueError(f"Item {number}: `rate` must be a number of at least 0, or left out for the price list.")
            line["rate"] = rate
        warehouse = _name(raw.get("warehouse"), f"item {number} warehouse", required=warehouse_required)
        if warehouse is not None:
            line["warehouse"] = warehouse
        lines.append(line)
    return lines


_STOCK_TRANSFER_FIELDS = frozenset({"company", "from_warehouse", "to_warehouse", "items", "remarks"})
_STOCK_TRANSFER_LINE_FIELDS = frozenset({"item_code", "qty"})


def _stock_transfer(fields: dict[str, Any]) -> dict[str, Any]:
    """A transfer between two warehouses: the company, the two warehouses
    (never the same one), one line per item of only its code and a quantity
    in its stock unit, and optional plain remarks. Nothing else: no type,
    rate, date, unit, batch or link, which oe_connector sets or refuses."""
    from openexecutive.utils.prompt_blocks import plain

    _only(fields, _STOCK_TRANSFER_FIELDS, "Stock Entry")
    out: dict[str, Any] = {
        "company": _name(fields.get("company"), "company", required=True),
        "from_warehouse": _name(fields.get("from_warehouse"), "from_warehouse", required=True),
        "to_warehouse": _name(fields.get("to_warehouse"), "to_warehouse", required=True),
    }
    if out["from_warehouse"] == out["to_warehouse"]:
        raise ValueError("`from_warehouse` and `to_warehouse` must be two different warehouses.")
    items = fields.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("`items` must be a list of {item_code, qty}.")
    if len(items) > MAX_LINES:
        raise ValueError(f"At most {MAX_LINES} items on one draft.")
    lines: list[dict[str, Any]] = []
    for number, raw in enumerate(items, start=1):
        if not isinstance(raw, dict) or set(raw) != _STOCK_TRANSFER_LINE_FIELDS:
            raise ValueError(f"Item {number}: give exactly item_code and qty.")
        qty = raw.get("qty")
        if isinstance(qty, bool) or not isinstance(qty, int | float) or not 0 < qty <= QTY_MAX:
            raise ValueError(f"Item {number}: `qty` must be a positive number.")
        code = _name(raw.get("item_code"), f"item {number} item_code", required=True)
        if any(line["item_code"] == code for line in lines):
            raise ValueError(f"Item {number}: {code} is on the draft already; give one line per item.")
        lines.append({"item_code": code, "qty": qty})
    out["items"] = lines
    remarks = fields.get("remarks")
    if remarks not in (None, ""):
        if not isinstance(remarks, str):
            raise ValueError("`remarks` must be text.")
        text = plain(remarks).strip()
        if len(text) > TEXT_MAX:
            raise ValueError(f"`remarks` is longer than {TEXT_MAX} characters.")
        if text:
            out["remarks"] = text
    return out


def _material_request(fields: dict[str, Any]) -> dict[str, Any]:
    _only(fields, _MR_FIELDS, "Material Request")
    out: dict[str, Any] = {
        "company": _name(fields.get("company"), "company", required=True),
        "schedule_date": _date(fields.get("schedule_date"), "schedule_date", required=True),
    }
    kind = fields.get("material_request_type")
    if kind not in (None, ""):
        if kind not in ("Purchase", "Material Transfer"):
            raise ValueError("`material_request_type` must be Purchase or Material Transfer.")
        out["material_request_type"] = kind
    out["items"] = _lines(fields.get("items"), priced=False, warehouse_required=True)
    return out


def _quotation(fields: dict[str, Any]) -> dict[str, Any]:
    _only(fields, _QUOTATION_FIELDS, "Quotation")
    out: dict[str, Any] = {
        "company": _name(fields.get("company"), "company", required=True),
        "customer": _name(fields.get("customer"), "customer", required=True),
    }
    if (valid_till := _date(fields.get("valid_till"), "valid_till", required=False)) is not None:
        out["valid_till"] = valid_till
    out["items"] = _lines(fields.get("items"), priced=True, warehouse_required=False)
    return out


def _purchase_order(fields: dict[str, Any]) -> dict[str, Any]:
    """From lines (supplier, schedule_date, items with a warehouse), or from
    a submitted Material Request (with the supplier to order from) or
    Supplier Quotation (its own supplier), whose lines ERPNext's own mapper
    brings over: then no items are given."""
    _only(fields, _PO_FIELDS, "Purchase Order")
    out: dict[str, Any] = {"company": _name(fields.get("company"), "company", required=True)}
    material_request = _name(fields.get("material_request"), "material_request", required=False)
    supplier_quotation = _name(fields.get("supplier_quotation"), "supplier_quotation", required=False)
    if material_request and supplier_quotation:
        raise ValueError("Give a `material_request` or a `supplier_quotation`, not both.")
    source = material_request or supplier_quotation
    if source and fields.get("items") not in (None, []):
        raise ValueError("With a `material_request` or `supplier_quotation`, ERPNext takes the lines from it: leave out `items`.")
    supplier = _name(fields.get("supplier"), "supplier", required=not supplier_quotation)
    if supplier is not None:
        out["supplier"] = supplier
    schedule_date = _date(fields.get("schedule_date"), "schedule_date", required=not source)
    if schedule_date is not None:
        out["schedule_date"] = schedule_date
    if material_request:
        out["material_request"] = material_request
    elif supplier_quotation:
        out["supplier_quotation"] = supplier_quotation
    else:
        out["items"] = _lines(fields.get("items"), priced=True, warehouse_required=True)
    return out


def _dunning(fields: dict[str, Any]) -> dict[str, Any]:
    _only(fields, _DUNNING_FIELDS, "Dunning")
    out: dict[str, Any] = {"sales_invoice": _name(fields.get("sales_invoice"), "sales_invoice", required=True)}
    dunning_type = _name(fields.get("dunning_type"), "dunning_type", required=False)
    if dunning_type:
        out["dunning_type"] = dunning_type
    posting_date = _posting_date(fields)
    if posting_date:
        out["posting_date"] = posting_date
    return out


def _posting_date(fields: dict[str, Any]) -> str | None:
    """A Dunning's, credit note's or return's optional ``posting_date``."""
    posting_date = _date(fields.get("posting_date"), "posting_date", required=False)
    # A day's grace for ERPNext's own time zone; it refuses a future date itself.
    if posting_date and posting_date > (datetime.now(UTC) + timedelta(days=1)).date().isoformat():
        raise ValueError("posting_date can't be in the future.")
    return posting_date


def _dispute_rows(lines: Any, *, rate: bool) -> list[dict[str, Any]]:
    """A dispute kind's lines: each a row of its document by place (from 1),
    the quantity, and where ``rate`` an optional rate. Each row once."""
    listed = "row, qty and an optional rate" if rate else "row and qty"
    allowed = {"row", "qty", "rate"} if rate else {"row", "qty"}
    if not isinstance(lines, list) or not lines:
        raise ValueError(f"`lines` must be a list of {{{listed}}}.")
    if len(lines) > MAX_LINES:
        raise ValueError(f"At most {MAX_LINES} lines.")
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for number, raw in enumerate(lines, start=1):
        if not isinstance(raw, dict) or set(raw) - allowed:
            raise ValueError(f"Line {number}: give only {listed}.")
        row = raw.get("row")
        if isinstance(row, bool) or not isinstance(row, int) or not 1 <= row <= ROW_MAX:
            raise ValueError(f"Line {number}: `row` must be the row's number, from 1.")
        if row in seen:
            raise ValueError(f"Row {row} is given twice.")
        seen.add(row)
        qty = raw.get("qty")
        if isinstance(qty, bool) or not isinstance(qty, int | float) or not 0 < qty <= QTY_MAX:
            raise ValueError(f"Line {number}: `qty` must be a positive number.")
        line: dict[str, Any] = {"row": row, "qty": qty}
        given = raw.get("rate")
        if rate and given is not None:
            if isinstance(given, bool) or not isinstance(given, int | float) or not 0 <= given <= RATE_MAX:
                raise ValueError(f"Line {number}: `rate` must be a number of at least 0, or left out.")
            line["rate"] = given
        out.append(line)
    return out


def _dispute(fields: dict[str, Any]) -> dict[str, Any]:
    """An OE Dispute: the invoice, a reason from the fixed list, the disputed
    rows and an optional note: the person's short account of what the
    customer says (plain text, one line), read by anyone who may read the
    invoice."""
    from openexecutive.utils.prompt_blocks import plain

    _only(fields, frozenset({"sales_invoice", "reason", "lines", "note"}), DISPUTE)
    out: dict[str, Any] = {"sales_invoice": _name(fields.get("sales_invoice"), "sales_invoice", required=True)}
    reason = fields.get("reason")
    if reason not in DISPUTE_REASONS:
        raise ValueError(f"reason is one of: {', '.join(DISPUTE_REASONS)}.")
    out["reason"] = reason
    out["lines"] = _dispute_rows(fields.get("lines"), rate=True)
    note = fields.get("note")
    if note not in (None, ""):
        if not isinstance(note, str):
            raise ValueError(f"The note is plain text of at most {DISPUTE_NOTE_MAX} characters.")
        text = " ".join(plain(note).split())
        if len(text) > DISPUTE_NOTE_MAX:
            raise ValueError(f"The note is plain text of at most {DISPUTE_NOTE_MAX} characters.")
        if text:
            out["note"] = text
    return out


def _credit_note(fields: dict[str, Any]) -> dict[str, Any]:
    """A credit note: a return Sales Invoice against a disputed invoice, only
    for rows its open dispute names, at an optional lower rate."""
    _only(fields, frozenset({"sales_invoice", "dispute", "lines", "posting_date"}), "credit note")
    out: dict[str, Any] = {
        "sales_invoice": _name(fields.get("sales_invoice"), "sales_invoice", required=True),
        "dispute": _name(fields.get("dispute"), "dispute", required=True),
        "lines": _dispute_rows(fields.get("lines"), rate=True),
    }
    posting_date = _posting_date(fields)
    if posting_date:
        out["posting_date"] = posting_date
    return out


def _return_delivery(fields: dict[str, Any]) -> dict[str, Any]:
    """A return Delivery Note of goods coming back, for rows behind its open
    dispute."""
    _only(fields, frozenset({"delivery_note", "dispute", "lines", "posting_date"}), "return delivery")
    out: dict[str, Any] = {
        "delivery_note": _name(fields.get("delivery_note"), "delivery_note", required=True),
        "dispute": _name(fields.get("dispute"), "dispute", required=True),
        "lines": _dispute_rows(fields.get("lines"), rate=False),
    }
    posting_date = _posting_date(fields)
    if posting_date:
        out["posting_date"] = posting_date
    return out


# The kinds whose posting date the check settles and the card pins, and what
# the card calls the document.
_PINS_POSTING_DATE: dict[str, str] = {"Dunning": "letter", CREDIT_NOTE: "credit note", RETURN_DELIVERY: "return"}


def pin_from_check(doctype: str, fields: dict[str, Any], summary: Any) -> dict[str, Any] | str:
    """``fields`` with what ERPNext's check settled that approval must send
    again, or why no card can be left. A Dunning keeps the letter date the
    check used (its summary's ``posting_date``), so a card approved on a
    later day builds the same letter with the same interest; a credit note
    and a return keep theirs likewise. Only the format is checked here:
    ERPNext dates it in its own time zone, and checks the date again at
    approval."""
    what = _PINS_POSTING_DATE.get(doctype)
    if what is None or fields.get("posting_date"):
        return fields
    got = summary.get("posting_date") if isinstance(summary, dict) else None
    if not isinstance(got, str) or not _DATE_RE.fullmatch(got):
        return f"ERPNext didn't say which date the {what} has, so no card was left. Try again in a moment."
    try:
        datetime.strptime(got, "%Y-%m-%d")
    except ValueError:
        return f"ERPNext gave the {what} an impossible date, so no card was left."
    # The same bound approval re-checks (_posting_date), so no card is left
    # that approval would refuse.
    if got > (datetime.now(UTC) + timedelta(days=1)).date().isoformat():
        return f"ERPNext dated the {what} in the future, so no card was left."
    return {**fields, "posting_date": got}


_SHAPES = {
    "ToDo": _todo,
    "Material Request": _material_request,
    "Quotation": _quotation,
    "Purchase Order": _purchase_order,
    "Dunning": _dunning,
    DISPUTE: _dispute,
    CREDIT_NOTE: _credit_note,
    RETURN_DELIVERY: _return_delivery,
    "Stock Entry": _stock_transfer,
}


def check_fields(doctype: Any, fields: Any) -> dict[str, Any] | str:
    """``fields`` as they will be stored and sent, or why they can't be.
    Shape only: oe_connector checks what they name (``draft_check``)."""
    enabled = enabled_doctypes()
    if doctype not in enabled:
        return f"`doctype` must be one of {', '.join(enabled)}; nothing else can be drafted here."
    if not isinstance(fields, dict):
        return "`fields` must be an object."
    try:
        return _SHAPES[doctype](fields)
    except ValueError as exc:
        return str(exc)


# ---------------------------------------------------------------------------
# Who may propose one
# ---------------------------------------------------------------------------

def drafts_on() -> bool:
    """``ERPNEXT_DRAFTS_ENABLED`` with per-person access on and a DocType
    listed, and ERPNext connected to the running gateway."""
    from openexecutive.config import get_settings
    from openexecutive.orchestrator.mcp_gateway import gateway_server_names, get_active_gateway
    from openexecutive.prompts.connected_systems import ERPNEXT_SERVER, erpnext_drafts_on

    return erpnext_drafts_on(get_settings()) and ERPNEXT_SERVER in gateway_server_names(get_active_gateway())


def teammates_on() -> bool:
    """``ERPNEXT_DRAFTS_TEAMMATES``: verified teammates may have drafts too."""
    from openexecutive.config import get_settings

    return bool(get_settings().erpnext_drafts_teammates)


def _proposer(session: Any) -> tuple[Any, str] | str:
    """Who this turn's draft is for, and their ERPNext email: the person
    ERPNext would answer on this turn as their own user
    (``erpnext_caller.caller_for``), when that is the principal or, with
    ``teammates_on``, a verified teammate (which ``caller_for`` already holds
    to a conversation nobody else reads, and in the web chat to signed
    sign-ins). In ERPNext's panel (4b) it is the team member whose People
    email is the ERPNext user oe_connector signed: ERPNext's word, never
    proof of who is speaking, which is why a card asked for there is only
    approved in the OpenExecutive app, signed in (``approve``). Otherwise why
    not. Raises if a lookup fails."""
    from openexecutive.orchestrator import erpnext_caller
    from openexecutive.orchestrator.content_trust import principal_speaking
    from openexecutive.orchestrator.people_tools import teammate_on_verified_surface
    from openexecutive.orchestrator.schedule_tools import erpnext_panel_turn, host_turn
    from openexecutive.people.store import find_person_by_email, find_principal_person, get_person

    panel_person: Any = None
    host_person: Any = None
    if erpnext_panel_turn(session):
        panel_person = find_person_by_email(str(session.erpnext_panel_email).strip().lower())
        if panel_person is None or not panel_person.active or panel_person.kind != "team":
            return "This ERPNext user is not on the team in OpenExecutive, so no draft can be proposed for them."
        principal = bool(panel_person.is_principal)
    elif host_turn(session):
        # ERPNext's desk: the person signed in to this app, whom
        # caller_for below holds to a signed sign-in and a private
        # conversation (erpnext_caller._host_caller). The page names no one.
        pid = getattr(session, "caller_person_id", None)
        host_person = get_person(pid) if isinstance(pid, int) and not isinstance(pid, bool) else None
        if host_person is None or not host_person.active or host_person.kind != "team":
            return "Who is asking could not be matched to someone on the team, so no draft can be proposed."
        principal = bool(host_person.is_principal)
    else:
        principal = principal_speaking(session)
    if not principal and not teammates_on():
        return "Only the account owner can have drafts prepared in ERPNext."
    try:
        caller = erpnext_caller.caller_for(session)
    except erpnext_caller.CallerRefused as refused:
        return refused.message
    if caller.kind != "user" or "@" not in caller.email:
        return "ERPNext drafts are made only as a person's own ERPNext user."
    if panel_person is not None:
        person = panel_person
    elif host_person is not None:
        person = host_person
    else:
        person = find_principal_person() if principal else teammate_on_verified_surface(session)
    email = (getattr(person, "email", None) or "").strip().lower()
    if person is None or getattr(person, "id", None) is None or email != caller.email:
        return "Who is asking could not be matched to their ERPNext user, so no draft can be proposed."
    return person, email


def offer_refusal(session: Any) -> str | None:
    """Why this turn may not propose a draft, or None: the person speaking,
    for themselves (``_proposer``: the principal, or with ``teammates_on`` a
    verified teammate in a private conversation, or the team member ERPNext's
    panel names), on their own turn (not an email, which quotes mail; not a
    run nobody is watching; not a turn private to the principal). Fails
    closed."""
    try:
        if not drafts_on():
            return "ERPNext drafts are not turned on here."
        if session is None or getattr(session, "unattended", False) is True:
            return "ERPNext drafts are proposed only in a conversation with the person, never in a run nobody is watching."
        # A host origin's page (ERPNext's desk: its Conversations screen and
        # the docked panel's chat) may propose, as the person signed in to
        # this app (``_proposer``: erpnext_caller's host caller, signed, on a
        # conversation private to them). It never approves: a card is
        # approved only in this app's own page or frame (``approve``), signed
        # in.
        if getattr(session, "private_to_principal", False) is True or str(getattr(session, "origin_channel", "") or "") == "email":
            return "ERPNext drafts are proposed only when the person asks in a chat, never from an email."
        who = _proposer(session)
        if isinstance(who, str):
            return who
    except Exception:
        logger.warning("erpnext_drafts: couldn't tell who is asking — refusing", exc_info=True)
        return "Who is asking could not be checked, so no draft can be proposed right now."
    return None


def offered(session: Any) -> bool:
    """Whether this turn is offered ``propose_erpnext_draft`` at all."""
    return offer_refusal(session) is None


# ---------------------------------------------------------------------------
# The card
# ---------------------------------------------------------------------------

def _payload(card: Any) -> dict[str, Any]:
    try:
        payload = json.loads(getattr(card, "proposed_payload_json", ""))
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _created_at(card: Any) -> datetime | None:
    try:
        created = datetime.fromisoformat(card.created_at)
    except (TypeError, ValueError):
        return None
    return created if created.tzinfo is not None else created.replace(tzinfo=UTC)


def _live(card: Any, now: datetime) -> bool:
    created = _created_at(card)
    return created is not None and now - created <= CARD_TTL


def card_live(card: Any, now: datetime | None = None) -> bool:
    """Whether a draft card is within its time (``CARD_TTL``)."""
    return _live(card, now or datetime.now(UTC))


# Cards an approval in this process is carrying out right now. The API runs
# as one process (docker/Dockerfile, make dev), so a draft card left
# `executing` and not in here was abandoned mid-approval: a cancelled
# request or a restart. As inbox.SENDING is for reply cards.
_APPROVING: set[int] = set()


def _tidy(person_id: int, now: datetime) -> None:
    """Put back ``person_id``'s draft cards an approval abandoned, and close
    the ones past ``CARD_TTL``, so neither lingers in the ledger. Putting one
    back is safe even if ERPNext made the draft: approving again sends the
    same card key, and oe_connector returns the draft it already made."""
    from openexecutive.memory.decision_ledger import (
        STATUS_EXECUTING,
        STATUS_PROPOSED,
        close_externally,
        list_instances,
        release_claim,
    )

    for card in list_instances(DECISION_CLASS, status=STATUS_EXECUTING, approver_person_id=person_id, limit=1000):
        if card.id not in _APPROVING and release_claim(card.id):
            logger.warning("erpnext_drafts: card %d was left mid-approval; it waits again", card.id)
    for card in list_instances(DECISION_CLASS, status=STATUS_PROPOSED, approver_person_id=person_id, limit=1000):
        if not _live(card, now):
            close_externally(card.id, reason="expired")


def open_cards(person_id: int, *, now: datetime | None = None) -> list[Any]:
    """``person_id``'s draft cards still waiting, newest first (``_tidy``
    first, so an abandoned card is back and an expired one is gone)."""
    from openexecutive.memory.decision_ledger import STATUS_PROPOSED, list_instances

    at = now or datetime.now(UTC)
    try:
        _tidy(person_id, at)
    except Exception:
        logger.warning("erpnext_drafts: couldn't tidy the draft cards", exc_info=True)
    found = list_instances(DECISION_CLASS, status=STATUS_PROPOSED, approver_person_id=person_id, limit=1000)
    return sorted((c for c in found if _live(c, at)), key=lambda c: c.created_at, reverse=True)


def _shown(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        # The number as sent, not rounded: 0.004 must not read as 0.
        return format(value, ".15g")
    if isinstance(value, int):
        return str(value)
    return _one_line(value)


def card_view(doctype: str, summary: Any, fields: dict[str, Any]) -> dict[str, Any]:
    """What the card shows: what approval will send (the stored ``fields``,
    and a Material Request's stored lines), as plain text. ERPNext's own
    reading (``draft_check``'s summary) fills only what the fields leave to
    it (a default it will apply) and the extras: a ToDo's reference, the
    estimated value, the items it couldn't price."""
    got: dict[str, Any] = summary if isinstance(summary, dict) else {}
    shown: list[dict[str, str]] = []
    lines: list[dict[str, str]] = []
    notes: list[str] = []

    def add(label: str, *keys: str) -> None:
        for key in keys:
            value = fields.get(key)
            if value in (None, "", []):
                value = got.get(key)
            if value not in (None, "", []):
                shown.append({"label": label, "value": _shown(value)})
                return

    if doctype == "ToDo":
        add("Assigned to", "allocated_to")
        # The stored description in full, as approval sends it: up to
        # TEXT_MAX, longer than SHOWN_MAX, so a cut here would hide text the
        # assignee receives under the approver's name. Already plain()ed.
        if fields.get("description"):
            shown.append({"label": "What", "value": str(fields["description"])})
        add("Priority", "priority")
        add("Due", "date")
        reference = got.get("reference")
        if reference in (None, "") and fields.get("reference_type"):
            reference = f"{fields['reference_type']} {fields['reference_name']}"
        if reference not in (None, ""):
            shown.append({"label": "On", "value": _one_line(reference)})
    elif doctype in PRICED:
        _priced_view(doctype, got, fields, add, shown, lines, notes)
    elif doctype == "Dunning":
        _dunning_view(got, fields, add, shown, notes)
    elif doctype == DISPUTE:
        _dispute_view(got, fields, add, shown, lines, notes)
    elif doctype in (CREDIT_NOTE, RETURN_DELIVERY):
        _return_view(doctype, got, fields, add, shown, lines, notes)
    elif doctype == "Stock Entry":
        _transfer_view(got, fields, add, shown, lines, notes)
    else:
        add("Company", "company")
        add("Type", "material_request_type")
        add("Needed by", "schedule_date")
        # The stored lines, every one approval inserts; never ERPNext's list,
        # which could merge or leave one out.
        for row in (fields.get("items") or [])[:MAX_LINES]:
            if isinstance(row, dict):
                lines.append({
                    "item_code": _one_line(row.get("item_code"), NAME_MAX),
                    "qty": _shown(row.get("qty")),
                    "warehouse": _one_line(row.get("warehouse"), NAME_MAX),
                })
        value = got.get("estimated_value")
        currency = got.get("currency")
        if isinstance(value, int | float) and not isinstance(value, bool):
            code = currency if isinstance(currency, str) and _CURRENCY_RE.fullmatch(currency) else ""
            shown.append({"label": "Estimated value", "value": f"{value:,.2f} {code}".strip()})
        unpriced = got.get("unpriced_items")
        if isinstance(unpriced, list) and unpriced:
            names = ", ".join(_one_line(u, NAME_MAX) for u in unpriced[:MAX_LINES])
            notes.append(f"No valuation or last purchase rate in the ERP, so not in the estimate: {names}")
    return {"fields": shown, "lines": lines, "notes": notes}


def _transfer_view(
    got: dict[str, Any], fields: dict[str, Any], add: Callable[..., None],
    shown: list[dict[str, str]], lines: list[dict[str, str]], notes: list[str],
) -> None:
    """A stock transfer's card: from where to where, each stored line, and
    ERPNext's own figures beside it (each line's value now and the stock at
    both ends), said to be valued at submit."""
    add("Company", "company")
    add("From", "from_warehouse")
    add("To", "to_warehouse")
    if fields.get("remarks"):
        shown.append({"label": "Remarks", "value": _one_line(fields["remarks"], TEXT_MAX)})
    valuation = got.get("valuation") if isinstance(got.get("valuation"), dict) else {}
    assert isinstance(valuation, dict)
    code = _currency(valuation.get("currency"))
    rates = {
        v["item_code"]: v for v in valuation.get("lines") or []
        if isinstance(v, dict) and isinstance(v.get("item_code"), str)
    } if isinstance(valuation.get("lines"), list) else {}
    stock = {
        s["item_code"]: s for s in got.get("stock") or []
        if isinstance(s, dict) and isinstance(s.get("item_code"), str)
    } if isinstance(got.get("stock"), list) else {}

    def money(value: Any) -> str:
        return f"{value:,.2f} {code}".strip() if isinstance(value, int | float) and not isinstance(value, bool) else ""

    # The stored lines, every one approval sends.
    for row in (fields.get("items") or [])[:MAX_LINES]:
        if not isinstance(row, dict):
            continue
        rate = rates.get(row.get("item_code")) or {}
        lines.append({
            "item_code": _one_line(row.get("item_code"), NAME_MAX),
            "qty": _shown(row.get("qty")),
            "rate": money(rate.get("rate")),
            "amount": money(rate.get("amount")),
        })
        held = stock.get(row.get("item_code"))
        if isinstance(held, dict):
            shown.append({
                "label": f"Stock of {_one_line(row.get('item_code'), NAME_MAX)}",
                "value": (
                    f"{_shown(fields.get('from_warehouse'))}: {_shown(held.get('from_on_hand'))} on hand, "
                    f"{_shown(held.get('from_free'))} free; {_shown(fields.get('to_warehouse'))}: "
                    f"{_shown(held.get('to_on_hand'))} on hand, {_shown(held.get('to_projected'))} projected"
                ),
            })
    if (total := money(valuation.get("total"))):
        shown.append({"label": "Value moved, at today's valuation", "value": total})
    notes.append(
        "Approving makes an unsubmitted transfer as you. It moves stock only once someone submits it in the ERP, "
        "at the valuation of that moment."
    )


def _letter(value: Any) -> str:
    """A letter's text as the card shows it: tags out, one line, a preview
    marked when cut."""
    from openexecutive.utils.html_tags import strip_tags

    # A preview needs only the start: a template of any size costs the same.
    raw = str(value or "")[:LETTER_READ_MAX]
    # A paragraph or line break is a space, so its words don't run together.
    # Unambiguous, so it stays linear on any input (a `<br` then a long run
    # of spaces with no `>` can't backtrack).
    spaced = re.sub(r"<\s*(?:/\s*(?:p|div|li|h\d)\s*|br\s*(?:/\s*)?)>", " ", raw, flags=re.IGNORECASE)
    text = " ".join(strip_tags(spaced).split())
    return text if len(text) <= LETTER_SHOWN_MAX else text[:LETTER_SHOWN_MAX].rstrip() + "…"


def _dunning_view(
    got: dict[str, Any], fields: dict[str, Any], add: Callable[..., None],
    shown: list[dict[str, str]], notes: list[str],
) -> None:
    """A Dunning's card: whom it reminds of what, each overdue installment,
    the charges it adds and what the letter says. All of it ERPNext's own
    reading (draft_check's summary) of the stored fields."""
    currency = _currency(got.get("currency"))
    add("Customer", "customer_name", "customer")
    add("Invoice", "sales_invoice")
    add("Reminder type", "dunning_type")
    add("Letter date", "posting_date")
    raw_rows = got.get("rows")
    rows: list[Any] = raw_rows if isinstance(raw_rows, list) else []
    for row in rows[:MAX_LINES]:
        if not isinstance(row, dict):
            continue
        due = _one_line(row.get("due_date"), 20)
        days = row.get("overdue_days")
        days_text = f", {days} days overdue" if isinstance(days, int) and not isinstance(days, bool) else ""
        shown.append({
            "label": f"Due {due}",
            "value": f"{_money(row.get('outstanding'))} {currency} outstanding{days_text}, "
                     f"interest {_money(row.get('interest'))}".replace("  ", " "),
        })
    if len(rows) > MAX_LINES:
        notes.append(f"And {len(rows) - MAX_LINES} more overdue installments.")
    for label, key in (("Fee", "dunning_fee"), ("Interest", "total_interest"),
                       ("Charges it adds", "dunning_amount"), ("The letter asks for", "grand_total")):
        if _number(got.get(key)) is not None:
            shown.append({"label": label, "value": f"{_money(got.get(key))} {currency}".strip()})
    # The letter as the customer would read it: a template's text, shown as
    # a field (never in the app's own notes), tags out, a marked preview.
    for label, key in (("Letter", "body_text"), ("Closing", "closing_text")):
        text = _letter(got.get(key))
        if text:
            shown.append({"label": label, "value": text})


def _checked_rows(got: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """The check's lines by their row, each row once (the first)."""
    raw = got.get("lines")
    out: dict[int, dict[str, Any]] = {}
    for line in raw if isinstance(raw, list) else []:
        if not isinstance(line, dict):
            continue
        row = line.get("row")
        if isinstance(row, int) and not isinstance(row, bool) and row not in out:
            out[row] = line
    return out


def _stored_rows(fields: dict[str, Any]) -> list[dict[str, Any]]:
    raw = fields.get("lines")
    return [r for r in raw if isinstance(r, dict)][:MAX_LINES] if isinstance(raw, list) else []


def _dispute_view(
    got: dict[str, Any], fields: dict[str, Any], add: Callable[..., None],
    shown: list[dict[str, str]], lines: list[dict[str, str]], notes: list[str],
) -> None:
    """A dispute's card: the invoice, the reason, each disputed row as stored
    with ERPNext's item, invoiced rate and amount beside it, the disputed
    amount, the note as approval sends it, and what recording it does."""
    currency = _currency(got.get("currency"))
    add("Customer", "customer")
    add("Invoice", "sales_invoice")
    add("Reason", "reason")
    checked = _checked_rows(got)
    for row in _stored_rows(fields):
        number = row.get("row")
        match = checked.get(number) if isinstance(number, int) else None
        lines.append({
            "row": _shown(row.get("row")),
            "item": _one_line(match.get("item_code"), NAME_MAX) if match else "",
            "qty": _shown(row.get("qty")),
            "rate": _money(match.get("invoiced_rate")) if match else "",
            "amount": _money(match.get("amount")) if match else "",
        })
        if match is None:
            notes.append(f"The ERP's check gave no figures for row {_shown(row.get('row'))}.")
        elif "rate" in row:
            notes.append(
                f"Row {_shown(row.get('row'))}: the customer expected {_money(row.get('rate'))} {currency} a unit, "
                f"against the invoiced {_money(match.get('invoiced_rate'))}.".replace("  ", " ")
            )
    if _number(got.get("disputed_amount")) is not None:
        shown.append({"label": "Disputed amount", "value": f"{_money(got['disputed_amount'])} {currency}".strip()})
    # The stored note, as approval sends it: already plain, one line.
    if isinstance(fields.get("note"), str) and fields["note"]:
        shown.append({"label": "Note", "value": fields["note"]})
    notes.append(DISPUTE_CARD_WORDS)


def _return_view(
    doctype: str, got: dict[str, Any], fields: dict[str, Any], add: Callable[..., None],
    shown: list[dict[str, str]], lines: list[dict[str, str]], notes: list[str],
) -> None:
    """A credit note's or a return's card: what it returns against, its
    dispute and date, each row as ERPNext's check built it (cut to the stored
    rows), a credit note's taxes and totals and where its credit goes, a
    return's warehouse."""
    currency = _currency(got.get("currency"))
    company_currency = _currency(got.get("company_currency"))
    against = fields.get("sales_invoice") if doctype == CREDIT_NOTE else fields.get("delivery_note")
    add("Customer", "customer")
    shown.append({
        "label": "Credits invoice" if doctype == CREDIT_NOTE else "Returns delivery",
        "value": _one_line(against, NAME_MAX),
    })
    add("Dispute", "dispute")
    add("Posting date", "posting_date")
    warehouse = _one_line(got.get("warehouse"), NAME_MAX) if doctype == RETURN_DELIVERY else ""
    if warehouse:
        shown.append({"label": "Comes back into", "value": warehouse})
    checked = _checked_rows(got)
    for row in _stored_rows(fields):
        number = row.get("row")
        match = checked.get(number) if isinstance(number, int) else None
        if match is None:
            stored_qty = _number(row.get("qty"))
            lines.append({
                "row": _shown(row.get("row")), "item": "", "qty": _shown(-stored_qty) if stored_qty is not None else "",
                "rate": "", "amount": "",
            })
            notes.append(f"The ERP's check gave no figures for row {_shown(row.get('row'))}.")
            continue
        lines.append({
            "row": _shown(row.get("row")),
            "item": _one_line(match.get("item_code"), NAME_MAX),
            "qty": _shown(match.get("qty")),
            "rate": _money(match.get("rate")),
            "amount": _money(match.get("amount")),
        })
        there = _one_line(match.get("warehouse"), NAME_MAX)
        if doctype == RETURN_DELIVERY and there and there != warehouse:
            notes.append(f"Row {_shown(row.get('row'))} comes back into {there}.")
    taxes = got.get("taxes")
    for tax in (taxes if isinstance(taxes, list) else [])[:MAX_LINES]:
        if isinstance(tax, dict) and _number(tax.get("tax_amount")) is not None:
            shown.append({
                "label": f"Tax: {_one_line(tax.get('description'), 60) or 'tax'}",
                "value": f"{_money(tax['tax_amount'])} {currency}".strip(),
            })
    raw_totals = got.get("totals")
    totals: dict[str, Any] = raw_totals if isinstance(raw_totals, dict) else {}
    if doctype == CREDIT_NOTE and _number(totals.get("net_total")) is not None:
        shown.append({"label": "Net total", "value": f"{_money(totals['net_total'])} {currency}".strip()})
    grand = _number(totals.get("grand_total"))
    if grand is not None:
        shown.append({"label": "Grand total", "value": f"{_money(grand)} {currency}".strip()})
        base = _number(totals.get("base_grand_total"))
        if company_currency and company_currency != currency and base is not None:
            shown.append({"label": f"In {company_currency}", "value": f"{_money(base)} {company_currency}"})
    if doctype == CREDIT_NOTE:
        if isinstance(got.get("remarks"), str) and got["remarks"].strip():
            shown.append({"label": "Remarks", "value": _one_line(got["remarks"])})
        invoice = _one_line(against, NAME_MAX)
        if got.get("settles_invoice") is True and grand is not None:
            notes.append(f"Once submitted, it lowers what {invoice} owes by {_money(abs(grand))} {currency}.".replace("  ", " "))
        elif got.get("settles_invoice") is False:
            notes.append(
                f"The ERP keeps this credit on the credit note itself, as it is more than {invoice} still owes: "
                "someone allocates it in the ERP."
            )
        if got.get("stays_billed") is True:
            notes.append("Nothing comes back, so the delivery stays billed.")
        elif got.get("stays_billed") is False:
            notes.append("The delivery shows the credited quantity as unbilled again, so it can be invoiced again.")
        notes.append(
            "A person submits it in the ERP. The ERP's approval limits don't apply to a credit note, so its size "
            "is checked here."
        )
    else:
        notes.append(
            "Once submitted, the goods come back into stock. The credit is a separate step: a credit note "
            "against the invoice, here or in the ERP."
        )


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _money(value: Any) -> str:
    amount = _number(value)
    return "" if amount is None else f"{amount:,.2f}"


def _currency(value: Any) -> str:
    return value if isinstance(value, str) and _CURRENCY_RE.fullmatch(value) else ""


def _priced_view(
    doctype: str, got: dict[str, Any], fields: dict[str, Any], add: Callable[..., None],
    shown: list[dict[str, str]], lines: list[dict[str, str]], notes: list[str],
) -> None:
    """``card_view`` for a Quotation or Purchase Order. Stored lines are shown
    as stored, with ERPNext's rate and amount beside each where its reading
    is that same line. A Purchase Order from a source document has no stored
    lines: approval sends the source, and ERPNext's mapper makes the lines,
    so the card shows the ones it made at the check and says so."""
    add("Company", "company")
    if doctype == "Quotation":
        add("Customer", "customer")
        add("Valid till", "valid_till")
    else:
        add("Supplier", "supplier")
        add("Needed by", "schedule_date")
    source_doctype, source = (
        ("Material Request", fields.get("material_request")) if fields.get("material_request")
        else ("Supplier Quotation", fields.get("supplier_quotation")) if fields.get("supplier_quotation")
        else ("", None)
    )
    if source:
        shown.append({"label": "From", "value": f"{source_doctype} {_one_line(source, NAME_MAX)}"})
    items = got.get("items")
    checked = [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []

    def line(row: dict[str, Any], rate: Any, amount: Any) -> dict[str, str]:
        return {
            "item_code": _one_line(row.get("item_code"), NAME_MAX),
            "qty": _shown(row.get("qty")),
            "warehouse": _one_line(row.get("warehouse"), NAME_MAX),
            "rate": _money(rate),
            "amount": _money(amount),
        }

    if source:
        for row in checked[:MAX_LINES]:
            lines.append(line(row, row.get("rate"), row.get("amount")))
        notes.append(
            f"ERPNext takes these lines from {source_doctype} {_one_line(source, NAME_MAX)}. If what it would "
            "bring over, or its prices, change before you approve, nothing is made and you're asked to look "
            "again."
        )
        if len(checked) > MAX_LINES:
            notes.append(f"And {len(checked) - MAX_LINES} more lines, as the ERP lists them.")
    else:
        priced_by_erpnext: list[str] = []
        unmatched: list[str] = []
        for index, row in enumerate(fields.get("items") or []):
            if not isinstance(row, dict):
                continue
            match = checked[index] if index < len(checked) else {}
            # ERPNext may give an item's code in its own case.
            same = (
                str(match.get("item_code") or "").casefold() == str(row.get("item_code") or "").casefold()
                and _number(match.get("qty")) == _number(row.get("qty"))
            )
            rate = row.get("rate") if "rate" in row else (match.get("rate") if same else None)
            lines.append(line(row, rate, match.get("amount") if same else None))
            name = _one_line(row.get("item_code"), NAME_MAX)
            if not same:
                unmatched.append(name)
            elif "rate" not in row and _number(match.get("rate")) is not None:
                priced_by_erpnext.append(name)
            elif "rate" in row and _number(match.get("rate")) not in (None, _number(row["rate"])):
                notes.append(f"The ERP's pricing rules made {name}'s rate {_money(match.get('rate'))}.")
        if priced_by_erpnext:
            notes.append(
                f"Rates from the ERP's price list at the check, for {', '.join(priced_by_erpnext)}; "
                "if they change before you approve, nothing is made and you're asked to look again."
            )
        if unmatched:
            notes.append(
                f"The ERP's check didn't give figures for {', '.join(unmatched)}; its rate is "
                "the ERP's to set (a pricing rule can change a stated one), so check it in the ERP."
            )
    currency = _currency(got.get("currency"))
    company_currency = _currency(got.get("company_currency"))
    if _number(got.get("grand_total")) is not None:
        shown.append({"label": "Grand total", "value": f"{_money(got['grand_total'])} {currency}".strip()})
        if company_currency and company_currency != currency and _number(got.get("base_grand_total")) is not None:
            shown.append({
                "label": f"In {company_currency}",
                "value": f"{_money(got['base_grand_total'])} {company_currency}",
            })


def _digest(person_id: int, doctype: str, fields: dict[str, Any], scope: str = "") -> str:
    if doctype in _PINS_POSTING_DATE:
        # One letter per invoice and type (one credit note or return per
        # dispute and rows): asking again on a later day is the same draft,
        # whose new fingerprint replaces the waiting card.
        fields = {k: v for k, v in fields.items() if k != "posting_date"}
    # A watch job's cards are their own (scope "watch:<id>"): never the card
    # a person asked for in chat, nor replaced by one.
    keyed: list[Any] = [person_id, doctype, fields, scope] if scope else [person_id, doctype, fields]
    return hashlib.sha256(json.dumps(keyed, sort_keys=True).encode()).hexdigest()[:32]


def _tool_for(operation: str, doctype: str) -> str:
    """The oe_connector tool a card's approval calls: a new draft's own,
    or the update's or comment's."""
    if operation == "create":
        return DRAFT_TOOLS[doctype]
    from openexecutive.integrations.erpnext_changes import OPERATION_TOOLS

    return OPERATION_TOOLS[operation]


def fingerprint_of(checked: dict[str, Any]) -> str | None:
    """draft_check's fingerprint of the draft it read, if it gave a sound one."""
    value = checked.get("fingerprint")
    return value if isinstance(value, str) and _FINGERPRINT_RE.fullmatch(value) else None


def propose(
    person: Any, doctype: str, fields: dict[str, Any], view: dict[str, Any], why: str,
    *, asked_by: str, session_id: str | None, waiting: list[Any] | None = None, asked_in: str = "",
    from_alert: int | None = None, fingerprint: str | None = None,
    operation: str = "create", name: str | None = None, extra: dict[str, Any] | None = None,
    scope: str = "",
) -> tuple[int, bool, dict[str, Any]]:
    """Store a card for ``person`` (``fields`` already checked); returns its
    decision id, whether it is new and the view it shows. The same draft
    still waiting is that card, not a new one, with the view it was left
    with, unless ERPNext now reads it differently (another ``fingerprint``):
    then that card is closed and a new one left. Never changed in place,
    since a screen still showing the old card would approve the new draft
    (security review); the old card's screen gets "already handled".
    ``waiting``: ``open_cards(person.id)``, if read. ``extra``: more of the
    payload (a credit raise's identities, erpnext_credit; a watch job's keys,
    ``leave_job_card``). ``scope``: what else keys the card (a job's id)."""
    from openexecutive.memory.decision_ledger import close_externally, create_decision_instance

    digest = _digest(person.id, doctype, _keyed(operation, name, fields), scope)
    for card in open_cards(person.id) if waiting is None else waiting:
        stored = _payload(card)
        if stored.get("digest") == digest:
            shown = stored.get("view")
            # A replacement only once the old card is closed: if another API
            # process claimed or closed it meanwhile, no second card for the
            # same draft; that one answers for it.
            if (
                fingerprint is not None and stored.get("fingerprint") != fingerprint
                and close_externally(card.id, reason="changed")
            ):
                break
            return int(card.id), False, shown if isinstance(shown, dict) else view
    card_key = f"oe:{DECISION_CLASS}:{uuid.uuid4().hex}"
    payload = {
        # A card is its person's alone (approver_only hides the class); this
        # keeps every reader that checks the payload in step.
        "private": True,
        "person_id": person.id,
        "why": _one_line(why, WHY_MAX),
        "digest": digest,
        "doctype": doctype,
        "tool": _tool_for(operation, doctype),
        "fields": fields,
        **({"operation": operation, "name": name} if operation != "create" else {}),
        "asked_by": asked_by,
        **({"asked_in": asked_in} if asked_in else {}),
        # The ERPNext alert whose suggestion this is (erpnext_alert_drafts),
        # so that alert offers no second card.
        **({"from_alert": from_alert} if from_alert is not None else {}),
        "card_key": card_key,
        "view": view,
        # What ERPNext read, sent back on approval so only this draft is made.
        **({"fingerprint": fingerprint} if fingerprint is not None else {}),
        **(extra or {}),
        "attempts": 0,
    }
    return create_decision_instance(
        decision_class=DECISION_CLASS,
        department="executive",
        originating_session_id=session_id,
        proposed_payload=payload,
        idempotency_key=card_key,
        gate_mode="propose",
        approver_person_id=person.id,
        confidence=None,
    ), True, view


# How many of a conversation's earlier cards a new card's result names.
EARLIER_CARDS_MAX = 10


def earlier_cards(person_id: int, session_id: Any, *, leaving: int) -> list[dict[str, Any]]:
    """``person_id``'s other draft cards left in this conversation, oldest
    first, each with what became of it (``action_chips.card_outcome``) and,
    once approved, the draft's name: so a reply speaks of each as it stands,
    never "still waiting" for one approved or closed.
    Cards from other conversations are left out."""
    from openexecutive.memory.decision_ledger import list_instances
    from openexecutive.orchestrator.action_chips import card_outcome

    if not isinstance(session_id, str) or not session_id:
        return []
    found = [
        c for c in list_instances(DECISION_CLASS, approver_person_id=person_id, limit=1000)
        if c.originating_session_id == session_id and c.id != leaving
    ]
    out: list[dict[str, Any]] = []
    for card in sorted(found, key=lambda c: c.id)[-EARLIER_CARDS_MAX:]:
        entry: dict[str, Any] = {
            "decision_id": card.id,
            "doctype": str(_payload(card).get("doctype") or ""),
            "status": card_outcome(card),
        }
        if entry["status"] == "approved":
            try:
                final = json.loads(card.final_payload_json or "{}")
            except (TypeError, ValueError):
                final = {}
            made = final.get("created") if isinstance(final, dict) else None
            name = made.get("name") if isinstance(made, dict) else None
            if isinstance(name, str) and _DOC_NAME_RE.fullmatch(name):
                entry["name"] = name
        out.append(entry)
    return out


# ---------------------------------------------------------------------------
# What became of this conversation's cards, for its later turns
# ---------------------------------------------------------------------------

# Why a card closed on approval, as stored in its final payload. Our own codes,
# never the ERP's words; the note below reads them through _CLOSED_SAYS only.
CLOSED_CHANGED = "changed_since_proposed"
CLOSED_NO_ANSWER = "no_answer"
# A job card's ToDo the ERP refused because one is already open for it
# (ALREADY_OPEN_CODE): nothing new was made, and the open one is the follow-up.
CLOSED_ALREADY_OPEN = "already_open"
# A reminder the ERP refused because its invoice has an open dispute
# (DISPUTED_CODE): nothing was made, and approving again would refuse again.
CLOSED_DISPUTED = "disputed"
# Refusals approving the same card again would only repeat (oe_connector's
# drafts.py and draft_changes.py), matched by a phrase of the ERP's text
# anywhere in it (the MCP layer may put its own words first). Closed for good
# in our own words; the ERP's are kept in the record only.
CLOSED_DAILY_LIMIT = "daily_limit"
CLOSED_OVER_CAP = "over_cap"
CLOSED_NOT_ENABLED = "not_enabled"
CLOSED_NOT_ALLOWED = "not_allowed"
CLOSED_SOMEONE_ELSE = "someone_else"
CLOSED_ERP_SETTINGS = "erp_settings"
_NOT_ENABLED_TEXT = (
    "The ERP isn't set up to take this kind of draft from here, so nothing was made and the card is closed."
)
_NOT_ALLOWED_TEXT = (
    "Your ERP access doesn't allow this, so nothing was made and the card is closed."
)
_REPEATING_REFUSALS: tuple[tuple[str, str, str], ...] = (
    ("today's limit of", CLOSED_DAILY_LIMIT,
     "Today's limit of drafts from here is reached in the ERP, so nothing was made and the card is closed. "
     "Ask for it again tomorrow."),
    # Every form of the site's cap, the per-raise one included.
    ("over the site's cap", CLOSED_OVER_CAP,
     "This draft is over the ERP's cap for drafts from here, so nothing was made and the card is closed."),
    ("are not enabled on this site", CLOSED_NOT_ENABLED, _NOT_ENABLED_TEXT),
    ("are off on this site", CLOSED_NOT_ENABLED, _NOT_ENABLED_TEXT),
    # The approver's own ERP access ("… in ERPNext" may become the product's
    # name, so only the start is matched).
    ("you cannot create ", CLOSED_NOT_ALLOWED, _NOT_ALLOWED_TEXT),
    ("you cannot change ", CLOSED_NOT_ALLOWED, _NOT_ALLOWED_TEXT),
    ("to check the stock free to move; you can't", CLOSED_NOT_ALLOWED, _NOT_ALLOWED_TEXT),
    # Separation of duties against this approver (they asked for it, or set
    # up the job): a card has one approver, so it closes saying someone else
    # must approve. Checked before the prefix alone, below.
    ("you asked for this", CLOSED_SOMEONE_ELSE,
     "The ERP needs someone other than you to approve this, so nothing was made and the card is closed."),
    ("you set up the job", CLOSED_SOMEONE_ELSE,
     "The ERP needs someone other than you to approve this, so nothing was made and the card is closed."),
    # Every other refusal under the same prefix is the site's own separation-
    # of-duties setting (off-but-needed, mistyped): nobody could approve it.
    (SOD_REFUSED, CLOSED_ERP_SETTINGS,
     "The ERP's settings don't let it make this draft from here, so nothing was made and the card is closed. "
     "Whoever runs the ERP can change them."),
)
# How far back, and how many, the turn's note looks: a card's own lifetime.
DECIDED_WINDOW = CARD_TTL
DECIDED_MAX = 5
# A draft's name as the note shows it: tighter than _DOC_NAME_RE (no spaces,
# shorter), and still the ERP's text, so it is wrapped as untrusted.
_SHOWN_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,59}")
_CLOSED_SAYS: dict[str, str] = {
    CLOSED_CHANGED: (
        "closed when they approved it: it changed in the ERP after the card was left "
        "(a price, a rate or a source document), so nothing was made"
    ),
    # Every other final failure: a refusal and a timeout can look alike
    # (both may come back as plain error text), so nothing here says that
    # nothing was made.
    CLOSED_NO_ANSWER: (
        "closed when they approved it: the approval didn't go through after several tries, "
        "and whether a draft was made isn't recorded: check in the ERP before asking again"
    ),
    CLOSED_ALREADY_OPEN: (
        "closed when they approved it: a task for this was already open in the ERP, so nothing new was made"
    ),
    CLOSED_DISPUTED: (
        "closed when they approved it: the invoice has an open dispute in the ERP, so no reminder was made"
    ),
    CLOSED_DAILY_LIMIT: (
        "closed when they approved it: the ERP's limit of drafts from here for the day was reached, "
        "so nothing was made; it can be asked for again tomorrow"
    ),
    CLOSED_OVER_CAP: (
        "closed when they approved it: it was over the ERP's cap for drafts from here, so nothing was made"
    ),
    CLOSED_NOT_ENABLED: (
        "closed when they approved it: the ERP isn't set up to take this kind of draft from here, "
        "so nothing was made"
    ),
    CLOSED_NOT_ALLOWED: (
        "closed when they approved it: their own ERP access doesn't allow it, so nothing was made"
    ),
    CLOSED_SOMEONE_ELSE: (
        "closed when they approved it: the ERP needs someone other than them to approve it, so nothing was made"
    ),
    CLOSED_ERP_SETTINGS: (
        "closed when they approved it: the ERP's settings don't let it make this draft from here, "
        "so nothing was made; whoever runs the ERP can change them"
    ),
}


def repeating_refusal(reason: str) -> tuple[str, str] | None:
    """``(closed_code, text)`` when the ERP refused a draft for a reason
    approving the same card again would only repeat (``_REPEATING_REFUSALS``),
    else None."""
    if not isinstance(reason, str):
        return None
    for phrase, code, text in _REPEATING_REFUSALS:
        if phrase in reason:
            return code, text
    return None


def kind_label(doctype: str) -> str:
    """What a card of ``doctype`` is called in a chip and the conversation's
    note, in its words (integrations.erpnext_words): "Purchase order draft",
    "Credit note draft", "Dispute record"."""
    from openexecutive.integrations import erpnext_words

    if doctype == DISPUTE:
        return "Dispute record"
    return f"{erpnext_words.capitalised(erpnext_words.kind_words(doctype))} draft"
_REPLACED_SAYS = "closed: replaced by a newer card because the ERP now reads the draft differently"
_UNKNOWN_CLOSE_SAYS = "closed; the reason wasn't recorded; don't guess one"
# A dismissed or expired card someone had already tried to approve: that try
# may have made the draft, so it never says nothing was made.
_TRIED_SAYS = "an approval of it was tried; check in the ERP whether a draft was made"
_OUTCOME_SAYS: dict[str, str] = {
    "approved": "approved: an unsubmitted draft was made",
    "dismissed": "dismissed: nothing was made",
    "expired": "expired before it was approved: nothing was made",
}
DECIDED_CARDS_NOTE = (
    "Draft cards left in this conversation that are no longer waiting, oldest first, "
    "as the records stand now. Mention one only when they ask about it or it bears on "
    "their question. Speak of each as it stands here, and give no reason a line doesn't "
    "give. When a card closed because the records changed in the ERP after it was left, "
    "that is not your error: say what changed and what it means now, never \"Earlier I …\", "
    "and offer to ask again for a card with the draft as it is now."
)


@dataclass(frozen=True)
class DecidedCard:
    """A card that is no longer waiting, as the turn's note shows it."""

    doctype: str
    # action_chips.card_outcome's word: approved, dismissed, closed or expired.
    outcome: str
    decided_at: datetime
    # Matched against _CLOSED_SAYS only, never shown.
    closed_code: str = ""
    # Closed by a later proposal that read the draft differently.
    replaced: bool = False
    # The draft's name in the ERP once approved, as the ERP gave it.
    name: str = ""
    # Dismissed or expired after an approval of it was tried (or while one
    # was under way), so a draft may exist.
    tried: bool = False


# The cards an eval scenario's turn is told about, in place of the ledger
# (evals.scenarios.scenario_decided_cards). Never set outside the eval runners.
decided_cards_override: ContextVar[tuple[DecidedCard, ...] | None] = ContextVar(
    "decided_cards_override", default=None,
)


def _decided(card: Any) -> DecidedCard | None:
    """``card`` as the note shows it, or None while it still waits or when
    its time can't be read. An expired card counts from when it expired, not
    from when it was tidied, so tidying it late never makes it news."""
    from openexecutive.memory.decision_ledger import STATUS_CLOSED_EXTERNALLY, STATUS_EXECUTING
    from openexecutive.orchestrator.action_chips import card_outcome

    outcome = card_outcome(card)
    if outcome == "waiting":
        return None
    if outcome == "expired":
        created = _created_at(card)
        decided_at = created + CARD_TTL if created is not None else None
    else:
        try:
            decided_at = datetime.fromisoformat(str(card.resolved_at))
        except (TypeError, ValueError):
            decided_at = None
        if decided_at is not None and decided_at.tzinfo is None:
            decided_at = decided_at.replace(tzinfo=UTC)
    if decided_at is None:
        return None
    try:
        final = json.loads(card.final_payload_json or "{}")
    except (TypeError, ValueError):
        final = {}
    final = final if isinstance(final, dict) else {}
    code = final.get("closed_code")
    name = ""
    if outcome == "approved":
        made = final.get("created")
        given = made.get("name") if isinstance(made, dict) else None
        name = given if isinstance(given, str) and _SHOWN_NAME_RE.fullmatch(given) else ""
    attempts = _payload(card).get("attempts")
    tried = outcome in ("dismissed", "expired") and (
        card.status == STATUS_EXECUTING
        or _payload(card).get("tried") is True
        or (isinstance(attempts, int) and not isinstance(attempts, bool) and attempts > 0)
    )
    return DecidedCard(
        doctype=str(_payload(card).get("doctype") or ""),
        outcome=outcome,
        decided_at=decided_at,
        closed_code=code if isinstance(code, str) else "",
        replaced=(
            outcome == "closed" and card.status == STATUS_CLOSED_EXTERNALLY
            and card.reversal_reason == "changed"
        ),
        name=name,
        tried=tried,
    )


def decided_cards(person_id: int, session_id: str, *, now: datetime | None = None) -> list[DecidedCard]:
    """``person_id``'s cards left in conversation ``session_id`` that were
    decided within ``DECIDED_WINDOW``: the newest ``DECIDED_MAX``, oldest
    first. Reads the ledger only; it never tidies (``open_cards``)."""
    from openexecutive.memory.decision_ledger import list_session_instances

    at = now or datetime.now(UTC)
    found = list_session_instances(DECISION_CLASS, session_id, approver_person_id=person_id, limit=1000)
    decided = [
        d for d in (_decided(c) for c in found)
        if d is not None and at - d.decided_at <= DECIDED_WINDOW
    ]
    return sorted(decided, key=lambda d: d.decided_at)[-DECIDED_MAX:]


def conversation_has_cards(session_id: str) -> bool:
    """Whether conversation ``session_id`` left any draft card: its turns
    read the ERP to leave one, and a later turn may be told what became of
    it (``decided_cards_note``). Raises if the ledger can't be read."""
    from openexecutive.memory.decision_ledger import list_session_instances

    return bool(list_session_instances(DECISION_CLASS, session_id, limit=1))


def decided_says(card: DecidedCard) -> str:
    """What the note says became of ``card``: our fixed words only."""
    if card.outcome == "closed":
        if card.replaced:
            return _REPLACED_SAYS
        return _CLOSED_SAYS.get(card.closed_code, _UNKNOWN_CLOSE_SAYS)
    if card.tried and card.outcome in ("dismissed", "expired"):
        return f"{card.outcome}: {_TRIED_SAYS}"
    return _OUTCOME_SAYS.get(card.outcome, _UNKNOWN_CLOSE_SAYS)


def render_decided_cards(found: list[DecidedCard] | tuple[DecidedCard, ...]) -> str:
    """The note's body: the instruction line, then a line per card in our
    own words, each approved draft's name after it in an untrusted block.
    "" for no cards."""
    from openexecutive.memory.workspace_settings import get_user_timezone
    from openexecutive.orchestrator.content_trust import wrap_untrusted
    from openexecutive.prompts.connected_systems import in_product_reply

    if not found:
        return ""
    try:
        zone: Any = get_user_timezone()
    except Exception:
        zone = UTC
    lines = [in_product_reply(DECIDED_CARDS_NOTE)]
    for card in found:
        label = kind_label(card.doctype) if card.doctype in DRAFT_TOOLS else "A draft"
        label = label[:1].upper() + label[1:]
        when = card.decided_at.astimezone(zone).strftime("%a %d %b %H:%M")
        says = decided_says(card)
        name = card.name if card.outcome == "approved" and _SHOWN_NAME_RE.fullmatch(card.name) else ""
        if name:
            says += "; its name in the ERP follows"
        lines.append(in_product_reply(f"- {label}, {when}: {says}."))
        if name:
            lines.append(wrap_untrusted(name, source="erpnext"))
    return "\n".join(lines)


def _note_person(session: Any, person_id: int | None) -> int | None:
    """Whose cards the turn's note may show, or None for no note. ERPNext's
    panel: the team member its signed email names (``erpnext_panel._person_for``),
    whose own conversation it is (never on a turn of the web chat). Anywhere
    else: the turn's ``person_id``, only in a conversation nobody else reads,
    and for a teammate only on a surface that verified them. Never an unattended run or an
    email turn."""
    from openexecutive.memory.history_chat import private_chat
    from openexecutive.orchestrator.schedule_tools import erpnext_panel_turn

    if session is None or getattr(session, "unattended", False) is True:
        return None
    if (
        str(getattr(session, "origin_channel", "") or "") == "email"
        or getattr(session, "email_from", None)
        or getattr(session, "private_to_principal", False) is True
    ):
        return None
    # A turn of this app's own web chat is never the panel's, whatever
    # email it carries.
    if erpnext_panel_turn(session) and getattr(session, "from_web_chat", False) is not True:
        from openexecutive.integrations.erpnext_panel import _person_for

        person = _person_for(str(session.erpnext_panel_email).strip().lower())
        return int(person.id) if person is not None else None
    from openexecutive.orchestrator.schedule_tools import host_turn

    if host_turn(session):
        # ERPNext's desk: whoever the ERP is asked as on such a turn
        # (erpnext_caller._host_caller: signed in, a team member, a private
        # conversation), and only them. The page names no one.
        from openexecutive.orchestrator import erpnext_caller

        try:
            erpnext_caller._host_caller(session)
        except erpnext_caller.CallerRefused:
            return None
        pid = getattr(session, "caller_person_id", None)
        return pid if isinstance(pid, int) and not isinstance(pid, bool) else None
    if getattr(session, "shared_chat", False) is not False or not private_chat(session):
        return None
    if not isinstance(person_id, int) or isinstance(person_id, bool):
        return None
    from openexecutive.people.store import get_person

    person = get_person(person_id)
    if person is None or not person.active:
        return None
    if person.is_principal:
        # The principal's cards only on a surface that proved it is them, as
        # leaving one needs (principal_speaking): a chat id alone isn't proof.
        from openexecutive.orchestrator.content_trust import principal_speaking

        return person_id if principal_speaking(session) else None
    # A teammate's cards hold what the ERP read as them: only when this
    # surface verified it is them, as GET /erpnext/drafts holds them.
    from openexecutive.orchestrator.people_tools import teammate_on_verified_surface

    teammate = teammate_on_verified_surface(session)
    if teammate is None or teammate.id != person_id:
        return None
    if getattr(session, "from_web_chat", False) is True:
        # The web chat counts its caller as verified even unsigned; the
        # drafts route shows a teammate's cards only under signed sign-ins.
        from openexecutive.api.caller import signing_on

        if not signing_on():
            return None
    return person_id


def decided_cards_note(session: Any, person_id: int | None) -> str:
    """The body of the turn's ``<decided_cards>`` block (user turn only):
    what became of the cards this conversation left for the turn's own
    person, so a reply can say why one closed rather than guess. "" when
    there are none, the turn may not see them, or anything fails: it never
    blocks a turn. A note marks the conversation as one that read the ERP."""
    try:
        override = decided_cards_override.get()
        if override is not None:
            found: list[DecidedCard] | tuple[DecidedCard, ...] = override
        else:
            session_id = getattr(session, "session_id", None)
            if not isinstance(session_id, str) or not session_id:
                return ""
            who = _note_person(session, person_id)
            if who is None:
                return ""
            found = decided_cards(who, session_id)
        note = render_decided_cards(found)
    except Exception:
        logger.warning("erpnext_drafts: couldn't read this conversation's decided cards", exc_info=True)
        return ""
    if note and session is not None:
        from openexecutive.audit.erpnext_reads import note_outside_read

        if not note_outside_read(session):
            # Not written down: the decided cards' ERP figures stay out.
            return ""
        session.read_erpnext = True
    return note


def cards(person: Any) -> list[DraftCard]:
    """``person``'s waiting draft cards, for ``GET /erpnext/drafts``. What the
    card says in words (its reason, notes and last error) is in the product's
    words on an install with a name (``in_product_reply``); ERPNext's own
    values in its fields and lines are shown as they are."""
    from openexecutive.prompts.connected_systems import in_product_reply as words

    out: list[DraftCard] = []
    for card in open_cards(person.id):
        payload = _payload(card)
        stored = payload.get("view")
        view: dict[str, Any] = stored if isinstance(stored, dict) else {}
        created = _created_at(card)
        out.append(DraftCard(
            decision_id=card.id,
            created_at=card.created_at,
            expires_at=(created + CARD_TTL).isoformat() if created else "",
            why=words(str(payload.get("why") or "")),
            doctype=str(payload.get("doctype") or ""),
            fields=[f for f in view.get("fields") or [] if isinstance(f, dict)],
            lines=[ln for ln in view.get("lines") or [] if isinstance(ln, dict)],
            notes=[words(str(n)) for n in view.get("notes") or []] + _not_shown_note(payload),
            evidence=_card_evidence(payload),
            erp_notes=_erp_notes(payload),
            last_error=words(str(payload.get("last_error") or "")),
            asked_in=str(payload.get("asked_in")) if payload.get("asked_in") in (ASKED_IN_PANEL, ASKED_IN_DESK) else "",
            operation=(
                str(payload.get("operation"))
                if payload.get("operation") in ("update", "comment", "credit", "block", "match", "fill")
                else "create"
            ),
            job_title=_job_title(payload),
            why_now=_one_line(payload.get("reason"), JOB_REASON_MAX) if payload.get("source") == JOB_SOURCE else "",
        ))
    return out


def _erp_notes(payload: dict[str, Any]) -> list[str]:
    """A dispute card's lines from ERPNext's check (its ``notes``), cleaned
    again on the way out. The ERP's text, shown on the card apart from its
    own notes and labelled as the ERP's: never in the summary, the
    fingerprint or the model's copy of the card."""
    raw = payload.get("erp_notes")
    out = [_one_line(n) for n in (raw if isinstance(raw, list) else [])[:ERP_NOTES_MAX] if isinstance(n, str)]
    return [n for n in out if n]


def _not_shown_note(payload: dict[str, Any]) -> list[str]:
    """The card's own line for the records ERPNext couldn't read as the
    person: only names from ``NOT_SHOWN_DOCTYPES``, the rest counted."""
    hidden = payload.get("not_shown")
    names = [n for n in (hidden if isinstance(hidden, list) else []) if isinstance(n, str)]
    if not names:
        return []
    known = sorted({n for n in names if n in NOT_SHOWN_DOCTYPES})
    others = len([n for n in names if n not in NOT_SHOWN_DOCTYPES])
    listed = [*known, *([f"{others} other kind{'' if others == 1 else 's'}"] if others else [])]
    return [f"Some records behind it can't be read as you in the ERP: {', '.join(listed)}."]


def _card_evidence(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """A dispute card's records, checked again as they are read back."""
    from openexecutive.integrations.erpnext_evidence import parse_evidence

    if "evidence" not in payload:
        return []
    return parse_evidence(payload.get("evidence")) or []


def dispute_check(doctype: str, fields: dict[str, Any], checked: dict[str, Any]) -> dict[str, Any] | str:
    """What a dispute kind's card keeps beside its view, or why no card can
    be left: ERPNext's fingerprint (its figures are the point), a summary
    that echoes the document, the dispute and the rows asked for, and its
    company (kept on the card for the nightly demo reset); and for a
    dispute, ``check_extras``."""
    noun = KIND_NOUNS[doctype]
    if fingerprint_of(checked) is None:
        return f"ERPNext didn't fingerprint this {noun}, so no card was left. Try again in a moment."
    summary = checked.get("summary")
    got: dict[str, Any] = summary if isinstance(summary, dict) else {}
    if doctype == DISPUTE:
        same = got.get("sales_invoice") == fields["sales_invoice"] and got.get("reason") == fields["reason"]
    else:
        against = fields["sales_invoice"] if doctype == CREDIT_NOTE else fields["delivery_note"]
        same = got.get("return_against") == against and got.get("dispute") == fields["dispute"]
    rows = {r["row"] for r in fields["lines"]}
    company = got.get("company")
    if (
        not same or set(_checked_rows(got)) != rows
        or not isinstance(company, str) or not company.strip() or len(company) > NAME_MAX
    ):
        return f"ERPNext's check doesn't match the {noun} asked for, so no card was left. Try again in a moment."
    kept: dict[str, Any] = {"company": company.strip()}
    if doctype == DISPUTE:
        kept.update(check_extras(checked))
    return kept


def check_extras(checked: dict[str, Any]) -> dict[str, Any]:
    """What a dispute's check returns beside its summary, as the card keeps
    it (none of it in the summary, the fingerprint or the model's copy):
    ``evidence`` when it passes ``parse_evidence`` unchanged (dropped whole
    otherwise), ``notes`` as plain lines, and ``not_shown`` as the DocTypes
    it couldn't read as the person."""
    from openexecutive.integrations.erpnext_evidence import parse_evidence

    out: dict[str, Any] = {}
    evidence = parse_evidence(checked.get("evidence")) if checked.get("evidence") is not None else None
    if evidence is not None:
        out["evidence"] = evidence
    notes = checked.get("notes")
    kept = [_one_line(n) for n in (notes if isinstance(notes, list) else [])[:ERP_NOTES_MAX] if isinstance(n, str)]
    if [n for n in kept if n]:
        out["erp_notes"] = [n for n in kept if n]
    hidden = checked.get("not_shown")
    names: list[str] = []
    for entry in (hidden if isinstance(hidden, list) else [])[:ERP_NOTES_MAX]:
        doctype = entry.get("doctype") if isinstance(entry, dict) else entry
        name = _one_line(doctype, 60) if isinstance(doctype, str) else ""
        if name and name not in names:
            names.append(name)
    if names:
        out["not_shown"] = names
    return out


# ---------------------------------------------------------------------------
# A watch job's cards
# ---------------------------------------------------------------------------

JOB_SOURCE = "watch"
# A reason line's length, as the job's reason step caps it.
JOB_REASON_MAX = 200
# The job's own cap on its open cards, across days and reviewers.
JOB_OPEN_MAX = 10
# Headroom jobs' cards leave in a reviewer's OPEN_CARDS_MAX for their own.
# When other jobs' cards fill the rest, a job with none of its own waiting
# for that reviewer may still leave one, so one job's cards can't take the
# room another job needs (job_room); no job leaves a card once
# OPEN_CARDS_MAX - JOB_RESERVE wait in all, so JOB_RESERVE places always
# stay free for the reviewer's own asks.
JOB_HEADROOM = 5
JOB_RESERVE = 2
SOD_JOB_TEXT = "You set up this job, so someone else approves its cards. Nothing was made."
# The job's configurer missing from People, inactive or with no email: no one
# is left whom separation of duties can tell apart from the approver. One line
# for all three, true of each, so it doesn't say which. "Changed": a job's
# card may make, match, fill or block.
SOD_CONFIGURER_GONE_TEXT = (
    "The person who set up this job is no longer an active team member with an email, so its "
    "cards can't be approved. Nothing was changed."
)
# ERPNext's own separation of duties, which may have refused for its data
# (who imported or made a record), not only the job's configurer.
SOD_ERP_TEXT = "The ERP's separation of duties needs someone else to approve this card. Nothing was changed."
# What a refusal says, by _sod_refused's reason; erp_data callers give their own.
_SOD_TEXTS = {
    "configurer_approves": SOD_JOB_TEXT,
    "configurer_missing": SOD_CONFIGURER_GONE_TEXT,
    "configurer_unavailable": SOD_CONFIGURER_GONE_TEXT,
}
# ERPNext checks a job card's signed configured_by against the configurer the
# site records for the job (oe_connector_watch_jobs[job].configured_by,
# ladislav-urban/oe_connector#552), and refuses a card naming someone else,
# or a job with no configurer recorded. Final: approving again would refuse
# again until an ERPNext operator records the job's configurer.
CONFIGURER_MARKERS = ("ERPNext records no one as having set up the job", "in oe_connector_watch_jobs. Nothing was made")
CONFIGURER_TEXT = (
    "The ERP doesn't record the person who set up this job as the one this card names, so nothing was made and "
    "the card is closed. An ERP operator records the job's configurer; a later "
    "run proposes it again while it's still due."
)
# oe_connector's duplicate-ToDo guard: a job card's ToDo is refused while an
# Open ToDo already references the same document, whoever it is allocated
# to, with a ToolError that starts with this stable code (chat and
# panel ToDos are never refused). Refused before its daily count and before
# any insert, so nothing was made: the card closes as handled
# (CLOSED_ALREADY_OPEN), never a retried failure. The code counts only at
# the start of the error, or right after one of the gateway's own error
# wrappers (mcp_gateway._ERROR_TEXT_PREFIXES; "... tool <name>: " for those
# that name the tool), never after other text.
ALREADY_OPEN_CODE = "todo_already_open:"
ALREADY_OPEN_TEXT = "A task for this is already open in the ERP, so nothing new was made."


@functools.lru_cache(maxsize=4)
def _coded_re(code: str) -> re.Pattern[str]:
    """``code`` at the start of an error, or right after one of the
    gateway's own error wrappers, never after other text."""
    from openexecutive.orchestrator.mcp_gateway import _ERROR_TEXT_PREFIXES

    wrappers = [
        re.escape(p) + (r"[A-Za-z0-9_-]{1,80}: " if p.endswith("tool ") else r"\s*") for p in _ERROR_TEXT_PREFIXES
    ]
    return re.compile(r"(?:" + "|".join(wrappers) + r")?" + re.escape(code))


def already_open(reason: str) -> bool:
    """Whether ERPNext refused a job card's ToDo as already open
    (``ALREADY_OPEN_CODE``). Matched by its code only; its text is never
    shown."""
    return isinstance(reason, str) and _coded_re(ALREADY_OPEN_CODE).match(reason) is not None


def disputed(reason: str) -> bool:
    """Whether ERPNext refused a reminder because its invoice has an open
    dispute (``DISPUTED_CODE``), matched as ``already_open`` matches its
    code: at the start, or after the gateway's own wrapper."""
    return isinstance(reason, str) and _coded_re(DISPUTED_CODE).match(reason) is not None


def flag_disputed_reminders(invoice: str, by_card: int | None = None) -> int:
    """Flag every reminder (Dunning) card still waiting for ``invoice``,
    whoever's it is and whether a job or a chat left it, now that its
    invoice has an open dispute: the card's notes say approving it will be
    refused (``DISPUTED_FLAG_NOTE``), in code's words only. Compare-and-set,
    so a card claimed or changed meanwhile is left as it is; each flagged
    card records the dispute card that flagged it (``by_card``). Returns how
    many were flagged."""
    from openexecutive.memory.decision_ledger import (
        STATUS_PROPOSED,
        list_instances,
        update_open_payload,
    )

    flagged = 0
    for card in list_instances(DECISION_CLASS, status=STATUS_PROPOSED, limit=5000):
        payload = _payload(card)
        fields = payload.get("fields")
        if (
            payload.get("doctype") != "Dunning" or payload.get("operation", "create") != "create"
            or payload.get("disputed") is True
            or not isinstance(fields, dict) or fields.get("sales_invoice") != invoice
        ):
            continue
        stored = payload.get("view")
        view: dict[str, Any] = stored if isinstance(stored, dict) else {}
        notes = [n for n in view.get("notes") or [] if isinstance(n, str)]
        marked = {
            **payload, "disputed": True, "disputed_by_card": by_card,
            "view": {**view, "notes": [*notes, DISPUTED_FLAG_NOTE]},
        }
        if update_open_payload(card.id, marked, expected_json=card.proposed_payload_json):
            flagged += 1
    return flagged


def _job_title(payload: dict[str, Any]) -> str:
    """The job's title, from the registry (code), for a watch card."""
    if payload.get("source") != JOB_SOURCE:
        return ""
    from openexecutive.watch import registry

    job = registry.get(payload.get("job"))
    return job.title if job is not None else ""


def job_cards(job_id: str, *, open_only: bool = True) -> list[Any]:
    """The draft cards a watch job left (waiting, or every one)."""
    from openexecutive.memory.decision_ledger import (
        STATUS_EXECUTING,
        STATUS_PROPOSED,
        list_instances,
    )

    statuses: tuple[str | None, ...] = (STATUS_PROPOSED, STATUS_EXECUTING) if open_only else (None,)
    out: list[Any] = []
    for status in statuses:
        for card in list_instances(DECISION_CLASS, status=status, limit=5000):
            payload = _payload(card)
            if payload.get("source") == JOB_SOURCE and payload.get("job") == job_id:
                out.append(card)
    return out


def job_card_waiting(dedup_key: str) -> bool:
    """Whether a job's card for this finding is still waiting."""
    from openexecutive.memory.decision_ledger import (
        STATUS_EXECUTING,
        STATUS_PROPOSED,
        list_instances,
    )

    for status in (STATUS_PROPOSED, STATUS_EXECUTING):
        for card in list_instances(DECISION_CLASS, status=status, limit=5000):
            payload = _payload(card)
            if payload.get("source") == JOB_SOURCE and payload.get("dedup_key") == dedup_key:
                return True
    return False


def _is_routed(card: Any) -> bool:
    """A card someone else's ask routed here (erpnext_sod_all); anything
    unreadable counts as the reviewer's own, so the room never grows."""
    try:
        return _payload(card).get("routed") is True
    except Exception:
        return False


def job_room(job_id: str, reviewer_id: int) -> str | None:
    """Why a job may leave no more cards now, or None. Cards an approval is
    carrying out count as waiting: a failed approval puts them back.

    - ``job_full``: ``JOB_OPEN_MAX`` of the job's own cards wait.
    - ``reviewer_full``: ``OPEN_CARDS_MAX - JOB_RESERVE`` cards wait in
      all, so at least ``JOB_RESERVE`` stay free for the reviewer's own
      asks; or ``OPEN_CARDS_MAX - JOB_HEADROOM`` of their own asks wait.
    - ``share_full``: ``OPEN_CARDS_MAX - JOB_HEADROOM`` wait and this job
      already has one of them. A job with none waiting for the reviewer
      still gets one, so another job's cards never starve it."""
    from openexecutive.memory.decision_ledger import STATUS_EXECUTING, list_instances

    if len(job_cards(job_id)) >= JOB_OPEN_MAX:
        return "job_full"
    # Cards others' asks routed to the reviewer (erpnext_sod_all) never use
    # up a job's room: they have their own cap.
    waiting = [
        c for c in list(open_cards(reviewer_id)) + list(
            list_instances(DECISION_CLASS, status=STATUS_EXECUTING, approver_person_id=reviewer_id, limit=1000)
        )
        if not _is_routed(c)
    ]
    room = OPEN_CARDS_MAX - JOB_HEADROOM
    jobs = [_payload(c).get("job") for c in waiting if _payload(c).get("source") == JOB_SOURCE]
    if len(waiting) >= OPEN_CARDS_MAX - JOB_RESERVE or len(waiting) - len(jobs) >= room:
        return "reviewer_full"
    if len(waiting) >= room and job_id in jobs:
        return "share_full"
    return None


def job_card_view(operation: str, doctype: str, name: str | None, fields: dict[str, Any], check: dict[str, Any]) -> dict[str, Any]:
    """A job's card's view, code's reading of ERPNext's check: a new draft's
    (``card_view``), a change's (``erpnext_changes.card_view``), a block's
    (``erpnext_block.card_view``) or a bank match's
    (``erpnext_match.card_view``)."""
    if operation == "block":
        from openexecutive.integrations.erpnext_block import card_view as block_view

        return block_view(check.get("summary"))
    if operation == "match":
        from openexecutive.integrations.erpnext_match import card_view as match_view
        from openexecutive.integrations.erpnext_users import table as users_of

        return match_view(check.get("summary"), users_of(check))
    if operation == "fill":
        from openexecutive.integrations.erpnext_fill import card_view as fill_view

        return fill_view(check.get("summary"))
    if operation in ("update", "comment"):
        from openexecutive.integrations.erpnext_changes import card_view as change_view

        summary = check.get("summary")
        return change_view(operation, doctype, str(name or ""), summary if isinstance(summary, dict) else {})
    return card_view(doctype, check.get("summary"), fields)


def leave_job_card(
    job: Any, run_day: str, operation: str, doctype: str, fields: dict[str, Any], check: dict[str, Any],
    *, reviewer: Any, configured_by_person_id: int, dedup_key: str, why: str, reason: str = "",
    name: str | None = None, kept: dict[str, Any] | None = None, also: tuple[tuple[str, str], ...] = (),
    company: str = "",
) -> tuple[int, bool]:
    """Leave ``reviewer`` the card ``job``'s run found, through ``propose``
    (so a waiting card for the same finding is that card, a changed
    fingerprint replaces it, and none changes in place). ``fields`` come from
    the job's ``check_fields`` with what ``check`` (ERPNext's ``draft_check``
    as the reviewer) settled pinned; the view is code's reading of ``check``.
    ``why`` is the code-built title; ``reason`` the reason step's line (a
    model's), shown as "Why now" and never in the title, key or fields.
    ``name``: the document a change or a block is on. ``kept``: a slice of
    the check's summary, built and cleaned by code, that approval re-checks
    (a bank match's, ``erpnext_match.slice_of``; a fill's,
    ``erpnext_fill.slice_of``), stored as ``slice``.
    ``also``: code's own (label, value) lines the card shows after ERPNext's
    reading (``DraftSpec.shown``), cleaned here. ``company``: the company the
    run's settings named, stored as the card's top-level ``company`` (the
    nightly demo reset closes only its own company's cards,
    ``cli.demo_reset.close_job_cards``). Returns the decision id and whether
    it is new."""
    from openexecutive.delegation.gmail import normalize_email

    email = normalize_email(reviewer.email or "")
    fingerprint = fingerprint_of(check)
    if fingerprint is None or "@" not in email:
        raise ValueError("a job's card needs ERPNext's fingerprint and its reviewer's email")
    if (operation == "create") != (name is None):
        raise ValueError("a new draft has no name; a change or a block names its document")
    view = job_card_view(operation, doctype, name, fields, check)
    if also:
        view = {**view, "fields": [
            *view.get("fields", []),
            *({"label": _one_line(label, 60), "value": _one_line(value)} for label, value in also[:10]),
        ]}
    decision_id, new, _view = propose(
        reviewer, doctype, fields, view, why, asked_by=email, session_id=None,
        fingerprint=fingerprint, operation=operation, name=name, scope=f"{JOB_SOURCE}:{job.id}",
        extra={
            "source": JOB_SOURCE,
            "job": job.id,
            "run_day": run_day,
            "asked_by_person_id": reviewer.id,
            "approver_person_id": reviewer.id,
            "configured_by_person_id": configured_by_person_id,
            "dedup_key": dedup_key,
            **({"reason": _one_line(reason, JOB_REASON_MAX)} if reason else {}),
            **({"company": _one_line(company, NAME_MAX)} if isinstance(company, str) and company.strip() else {}),
            **({"slice": kept} if kept is not None else {}),
        },
    )
    if new:
        audit("erpnext_draft_proposed", f"Watch job {job.id} left person {reviewer.id} an ERPNext {doctype} card", {
            "person_id": reviewer.id, "decision_id": decision_id, "doctype": doctype, "job": job.id,
            "configured_by_person_id": configured_by_person_id,
        })
    return decision_id, new


def _sod_refused(
    instance: Any, payload: dict[str, Any], person: Any, why: str, text: str | None = None,
) -> ApproveRefused:
    """Close a job's card its configurer tried to approve (or whose configurer
    is gone, or whom the ERP's data names), audit it, and the refusal to
    raise: ``text``, else the line for ``why`` (``_SOD_TEXTS``)."""
    from openexecutive.memory.decision_ledger import close_externally

    close_externally(instance.id, reason="sod_refused")
    audit("erpnext_draft_sod_refused", f"Person {person.id} may not approve watch job {payload.get('job')}'s card", {
        "person_id": person.id, "decision_id": instance.id, "doctype": payload.get("doctype"),
        "job": payload.get("job"), "configured_by_person_id": payload.get("configured_by_person_id"),
        "reason": why,
    })
    return ApproveRefused(409, "separation_of_duties", text or _SOD_TEXTS.get(why, SOD_JOB_TEXT))


def _job_approval(instance: Any, payload: dict[str, Any], person: Any) -> dict[str, str]:
    """A watch job's card, before anything is claimed: raises
    ``ApproveRefused`` unless ``person`` may approve it now, and returns the
    wire values the write tool gets (``asked_by: "job:<id>"`` and the
    configurer's current email). Separation of duties first, whatever
    ERPNEXT_DRAFT_SOD says."""
    from openexecutive.delegation.gmail import normalize_email
    from openexecutive.people.store import get_person
    from openexecutive.watch import registry
    from openexecutive.watch.settings import get_row, master_on

    job = registry.get(payload.get("job"))
    if job is None or job.check_fields is None:
        raise ApproveRefused(409, "malformed", "This card can't be carried out. Dismiss it.")
    row = get_row(job.id)
    stored = payload.get("configured_by_person_id")
    configurer = get_person(stored) if isinstance(stored, int) and not isinstance(stored, bool) else None
    if configurer is None or configurer.id is None:
        raise _sod_refused(instance, payload, person, "configurer_missing")
    if person.id in (configurer.id, row.configured_by_person_id):
        raise _sod_refused(instance, payload, person, "configurer_approves")
    configured_by = normalize_email(configurer.email or "")
    if not configurer.active or "@" not in configured_by:
        raise _sod_refused(instance, payload, person, "configurer_unavailable")
    if not master_on() or not row.enabled:
        raise ApproveRefused(409, "job_off", f"The {job.title} job is turned off, so its cards can't be approved. Nothing was made.")
    if person.is_principal:
        raise ApproveRefused(403, "principal", "A job's cards are approved by its reviewer, never the account owner.")
    if person.demo:
        raise ApproveRefused(403, "demo", "A demo account can't approve a job's card.")
    for key in ("approver_person_id", "asked_by_person_id"):
        if payload.get(key) != person.id:
            raise ApproveRefused(403, "not_yours", "Only the person this card is for can approve it.")
    if row.reviewer_person_id != person.id:
        raise ApproveRefused(
            409, "not_reviewer", f"You're no longer the {job.title} job's reviewer, so you can't approve its cards. "
            "Nothing was made.",
        )
    fields = payload.get("fields")
    target = payload.get("name")
    again = job.check_fields(
        str(payload.get("operation", "create")), str(payload.get("doctype")), fields,
        target if isinstance(target, str) else "",
    ) if isinstance(fields, dict) else "malformed"
    if isinstance(again, str) or again != fields or fingerprint_of(payload) is None:
        raise ApproveRefused(409, "malformed", "This card can't be carried out. Dismiss it.")
    if payload.get("doctype") == "Dunning" and not fields.get("posting_date"):
        raise ApproveRefused(409, "malformed", "This card can't be carried out. Dismiss it.")
    return {"asked_by": f"job:{job.id}", "configured_by": configured_by}


def audit(event: str, summary: str, details: dict[str, Any]) -> None:
    from openexecutive.audit import log_event

    person_id = details.get("person_id")
    try:
        log_event(
            event, summary, actor="executive", details=details, private=True,
            private_to_person=person_id if isinstance(person_id, int) else None,
        )
    except Exception:
        logger.warning("erpnext_drafts: couldn't write the audit row", exc_info=True)


def _result(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else None
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _refusal_text(raw: Any) -> str:
    """What ERPNext (or the gateway) said when it refused, as one plain line."""
    parsed = _result(raw)
    said = parsed.get("error") or parsed.get("message") if parsed else raw
    return _one_line(said or "no reason given", SHOWN_MAX)


async def _call(tool: str, arguments: dict[str, Any]) -> str:
    from openexecutive.orchestrator.mcp_gateway import get_active_gateway

    gateway = get_active_gateway()
    if gateway is None:
        return _error("The ERP isn't connected right now.")
    return await asyncio.wait_for(
        gateway.call_tool({"name": tool, "arguments": arguments}), timeout=CALL_TIMEOUT_S
    )


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------

# How each DocType's fields read in the tool's description.
_FIELD_HELP: dict[str, str] = {
    "Dunning": (
        "Dunning fields (a payment reminder for one overdue, submitted Sales Invoice): "
        "sales_invoice, optional dunning_type (the company's default otherwise). Give "
        "posting_date (YYYY-MM-DD) only when they name the letter's date; otherwise "
        "leave it out and ERPNext dates it today."
    ),
    "ToDo": (
        "ToDo fields: description, allocated_to (the assignee's ERPNext user email), "
        "optional priority (Low/Medium/High), date (YYYY-MM-DD), reference_type and "
        "reference_name (e.g. Sales Invoice, ACC-SINV-2026-00042)."
    ),
    "Material Request": (
        "Material Request fields: company, schedule_date (YYYY-MM-DD), items "
        "(item_code, qty, warehouse; at most 20), optional material_request_type "
        "(Purchase or Material Transfer)."
    ),
    "Stock Entry": (
        "Stock Entry fields (a transfer between two of the company's warehouses, valued "
        "when someone submits it): company, from_warehouse, to_warehouse, items "
        "(item_code and qty in the item's stock unit, one line per item; at most 20), "
        "optional remarks. Items tracked by batch or serial number are moved by hand."
    ),
    "Quotation": (
        "Quotation fields: company, customer, optional valid_till (YYYY-MM-DD), items "
        "(item_code, qty, optional rate and warehouse; at most 20)."
    ),
    "Purchase Order": (
        "Purchase Order fields: company and either supplier, schedule_date "
        "(YYYY-MM-DD) and items (item_code, qty, warehouse, optional rate; at most "
        "20), or a submitted material_request (a purchase request) with the "
        "supplier to order from, or a submitted supplier_quotation, with no items: "
        "ERPNext takes the lines from it (schedule_date optional)."
    ),
    DISPUTE: (
        "OE Dispute fields (a customer's dispute of one submitted Sales Invoice, recorded as they "
        "tell it; read the invoice first): sales_invoice, reason (Short shipped, Damaged, Wrong price, "
        "Not received, Wrong item or Other), lines (row: the invoice row's number from 1, qty: how "
        "many they dispute, and only for a price dispute rate: the rate they expected; at most 20), "
        "optional note (their words, plain text, at most 300 characters). Recording it stops reminders "
        "for that invoice and decides nothing about who is right."
    ),
    CREDIT_NOTE: (
        "Sales Invoice fields (only a credit note against a disputed invoice, never a new invoice; "
        "only when they ask for one): sales_invoice, dispute (its open dispute's name, from the "
        "invoice's history), lines (row and qty to credit, at most 20; rate only for a price credit: "
        "the difference per unit). Give posting_date (YYYY-MM-DD) only when they name one."
    ),
    RETURN_DELIVERY: (
        "Delivery Note fields (only a return of goods coming back, never a new delivery; only when "
        "they say goods come back): delivery_note, dispute (its open dispute's name), lines (row of "
        "the delivery note and qty coming back, at most 20). Give posting_date (YYYY-MM-DD) only when "
        "they name one."
    ),
}


def propose_tool(
    doctypes: tuple[str, ...], *, updates: tuple[str, ...] = (), comments: tuple[str, ...] = (),
) -> dict[str, Any]:
    """``propose_erpnext_draft`` for the DocTypes this install drafts, and
    the ones it may change (``updates``) or comment on (``comments``).
    Process-constant, so the turn's tool list stays cacheable."""
    priced = (
        "Give a Quotation's or Purchase Order's rate only when they state one; "
        "ERPNext's price list sets the rest. OpenExecutive sends nothing to the "
        "customer or supplier (only ERPNext's own notifications for a new document "
        "might, if the site has any). " if PRICED & set(doctypes) else ""
    )
    return {
        "name": PROPOSE,
        "description": (
            f"Prepare an ERPNext draft for the person you are speaking with to approve: "
            f"{', '.join(f'`{d}`' for d in doctypes)}. ERPNext checks it as them, and "
            "they get a card on Today in the OpenExecutive web app (and under this reply "
            "when they are in its chat, but not in Slack, Telegram or Discord), showing "
            "exactly what will be written; nothing is created until they tap Approve, and "
            "then only an unsubmitted draft they finish in ERPNext. Use it only when they "
            "ask for the draft in their own words. "
            + " ".join(_FIELD_HELP[d] for d in doctypes)
            + " "
            + priced
            + _change_help(updates, comments)
            + "Tell them the card is waiting; never say the draft exists."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "why": {
                    "type": "string",
                    "description": "One line on what this is for, e.g. 'Restock ITEM-1, below its reorder level'.",
                },
                "doctype": {"type": "string", "enum": sorted({*doctypes, *updates, *comments})},
                "fields": {"type": "object", "description": "The draft's fields, as listed above for its doctype."},
                **(
                    {
                        "operation": {
                            "type": "string",
                            "enum": ["create", *(["update"] if updates else []), *(["comment"] if comments else [])],
                            "description": "create (a new draft, the default), update or comment.",
                        },
                        "name": {"type": "string", "description": "The document to update or comment on."},
                    }
                    if updates or comments else {}
                ),
            },
            "required": ["why", "doctype", "fields"],
        },
    }


def _change_help(updates: tuple[str, ...], comments: tuple[str, ...]) -> str:
    help_ = ""
    if updates:
        help_ += (
            f"To change an unsubmitted {', '.join(updates)} they own or were assigned, use operation "
            "`update` with its `name` and fields {set: {field: value}, lines: {items: {row name: "
            "{field: value}}}, remove_lines: {items: [row name]}}; read the document first for its row "
            "names. A Purchase Invoice's header fields: bill_no, bill_date, due_date, posting_date, "
            "set_posting_time, remarks, cost_center, project, on_hold, release_date, hold_comment (never "
            "its supplier); its line fields: qty, rate, uom, expense_account, cost_center, "
            "project, description. Only the values they asked for; nothing is submitted. "
        )
    if comments:
        help_ += (
            f"To add their comment to a {', '.join(comments)}, use operation `comment` with its `name` "
            "and fields {text}: their words as they gave them, plain text, at most 2,000 characters. "
        )
    return help_


async def handle_propose(tool_input: dict[str, Any]) -> str:
    from openexecutive.delegation.lockdown import outside_reach_refusal
    from openexecutive.delegation.settings import turn_delegation
    from openexecutive.orchestrator.schedule_tools import current_session

    refused = outside_reach_refusal(PROPOSE)
    if refused is not None:
        return refused
    session = current_session.get()
    why_not = offer_refusal(session)
    if why_not is not None:
        return _error(f"{PROPOSE} is not available here: {why_not} Say so; do not retry.")
    pinned = turn_delegation(session)
    if pinned is None:
        return _error(f"{PROPOSE} is not available outside a chat turn.")
    if pinned.erpnext_drafts >= CARDS_PER_TURN:
        return _error(f"That's {CARDS_PER_TURN} draft cards this turn. Ask them to approve those first.")
    operation = tool_input.get("operation") or "create"
    target: str | None = None
    if operation == "create":
        if tool_input.get("name") not in (None, ""):
            return _error("A new draft has no `name`; use operation update or comment to change a document.")
        fields = check_fields(tool_input.get("doctype"), tool_input.get("fields"))
    else:
        from openexecutive.integrations import erpnext_changes

        checked_change = erpnext_changes.check_change(
            str(operation), tool_input.get("doctype"), tool_input.get("name"), tool_input.get("fields"),
        )
        fields = checked_change if isinstance(checked_change, str) else checked_change[1]
        if not isinstance(checked_change, str):
            target = checked_change[0]
    if isinstance(fields, str):
        return _error(fields)
    doctype = str(tool_input["doctype"])
    from openexecutive.integrations import erpnext_sod_all

    # Separation of duties `all`: a card only its asker could approve, which
    # the ERP refuses them, is never left (a change, a comment, a ToDo).
    own = erpnext_sod_all.own_card_refusal(doctype, str(operation))
    if own is not None:
        return _error(own)
    # The card is the person speaking's own: the principal's, or a verified
    # teammate's, approved by them alone and made as their ERPNext user.
    try:
        who = _proposer(session)
    except Exception:
        logger.warning("erpnext_drafts: couldn't tell who is asking", exc_info=True)
        who = "Who is asking could not be checked, so no draft can be proposed right now."
    if isinstance(who, str):
        return _error(f"{PROPOSE} is not available here: {who} Say so; do not retry.")
    person, email = who
    if operation == "create" and doctype in DISPUTE_KINDS and _demo(person):
        return _error(f"{PROPOSE} is not available here: {DEMO_REFUSAL} Say so; do not retry.")
    full = _cards_full(person.id, doctype, _keyed(str(operation), target, fields))
    if full is not None:
        return _error(full)
    # The turn's slot is taken before the check, which waits on ERPNext, so
    # calls made together in one round can't each pass CARDS_PER_TURN; it is
    # given back below unless a new card is left.
    pinned.erpnext_drafts += 1
    new = False
    try:
        result, new = await _check_and_leave(
            session, person, email, doctype, fields, str(tool_input.get("why") or ""),
            operation=str(operation), name=target,
        )
        return result
    finally:
        if not new:
            pinned.erpnext_drafts -= 1


def _demo(person: Any) -> bool:
    """Whether ``person`` is a demo account: their flag, or the roster's
    word, which fails closed."""
    from openexecutive.people.demo import is_demo_person

    return getattr(person, "demo", False) is not False or is_demo_person(getattr(person, "id", None))


def _noun(operation: str) -> str:
    return {
        "update": "change", "comment": "comment", "credit": "credit-limit raise", "block": "hold",
        "match": "bank match", "fill": "invoice fill",
    }.get(operation, "draft")


def _after_approval(operation: str, doctype: str = "") -> str:
    """What the tool's result tells the model approval will do."""
    where = (
        "The card is on Today in the OpenExecutive web app, and under this reply in its chat, "
        "for them to approve. "
    )
    if operation == "create" and doctype == DISPUTE:
        return ("Nothing is in ERPNext yet. " + where + "Approving records the dispute in ERPNext as them, "
                "which stops reminders for that invoice; it decides nothing about who is right. ")
    if operation == "update":
        return ("Nothing is changed in ERPNext yet. " + where + "Approving makes exactly the change "
                "it shows, as them, and the document stays unsubmitted. ")
    if operation == "comment":
        return "Nothing is in ERPNext yet. " + where + "Approving adds exactly that comment, as them. "
    return ("Nothing is in ERPNext yet. " + where + "It then becomes an unsubmitted draft they review "
            "and submit in ERPNext. ")


def _keyed(operation: str, name: str | None, fields: dict[str, Any]) -> dict[str, Any]:
    """What a card's dedupe digest covers: a new draft's fields as before;
    an update's or comment's operation and document with them."""
    if operation == "create":
        return fields
    return {"__operation": operation, "__name": name, **fields}


def _cards_full(person_id: int, doctype: str, fields: dict[str, Any]) -> str | None:
    """Why no card can be left for ``person_id`` now, or None: OPEN_CARDS_MAX
    waiting and none of them this same draft."""
    try:
        waiting = open_cards(person_id)
    except Exception:
        logger.warning("erpnext_drafts: couldn't count the open cards", exc_info=True)
        return "Couldn't leave the card just now. Try again in a moment."
    digest = _digest(person_id, doctype, fields)
    if len(waiting) >= OPEN_CARDS_MAX and not any(_payload(c).get("digest") == digest for c in waiting):
        return f"They already have {OPEN_CARDS_MAX} draft cards waiting. Ask them to clear some first."
    return None


async def _check_and_leave(
    session: Any, person: Any, email: str, doctype: str, fields: dict[str, Any], why: str,
    *, operation: str = "create", name: str | None = None,
) -> tuple[str, bool]:
    """``handle_propose`` once the turn's slot is taken: ERPNext's check as
    the turn's caller, then the card. The tool result, and whether a new
    card was left."""
    from openexecutive.orchestrator import erpnext_caller
    from openexecutive.orchestrator.content_trust import wrap_untrusted
    from openexecutive.orchestrator.schedule_tools import erpnext_panel_turn

    check_args: dict[str, Any] = {"doctype": doctype, "fields": fields}
    if operation != "create":
        check_args = {"doctype": doctype, "name": name, "operation": operation, "fields": fields}
    try:
        with erpnext_caller.draft_check_run(check_args):
            raw = await _call(erpnext_caller.DRAFT_CHECK_TOOL, check_args)
    except Exception:
        logger.warning("erpnext_drafts: draft_check failed", exc_info=True)
        return _error("ERPNext didn't answer the check, so no card was left. Try again in a moment."), False
    checked = _result(raw)
    if checked.get("ok") is not True:
        said = wrap_untrusted(_refusal_text(raw), source="erpnext", author="draft_check")
        return _error(
            "ERPNext did not accept this draft, so no card was left. Tell them why, in "
            f"your own words, and fix it only with what they tell you. ERPNext said:\n{said}"
        ), False
    if operation != "create":
        from openexecutive.integrations import erpnext_changes

        refusal = (
            "ERPNext didn't fingerprint this change, so no card was left. Try again in a moment."
            if fingerprint_of(checked) is None
            else erpnext_changes.summary_refusal(operation, doctype, str(name), fields, checked)
        )
        if refusal is not None:
            return _error(refusal), False
    if operation == "create" and doctype == "Dunning" and fingerprint_of(checked) is None:
        # Its figures are the point: never a card that approves blind.
        return _error("ERPNext didn't fingerprint this letter, so no card was left. Try again in a moment."), False
    extra: dict[str, Any] = {}
    if operation == "create" and doctype in DISPUTE_KINDS:
        found = dispute_check(doctype, fields, checked)
        if isinstance(found, str):
            return _error(found), False
        extra = found
    pinned = pin_from_check(doctype, fields, checked.get("summary")) if operation == "create" else fields
    if isinstance(pinned, str):
        return _error(pinned), False
    fields = pinned
    if operation == "create":
        view = card_view(doctype, checked.get("summary"), fields)
    else:
        from openexecutive.integrations import erpnext_changes

        view = erpnext_changes.card_view(operation, doctype, str(name), checked["summary"])
    from_panel = erpnext_panel_turn(session)
    from openexecutive.orchestrator.schedule_tools import host_turn

    # Where it was asked, said on the card, its payload and its audit row: a
    # panel's word or a desk page's turn, never this app's own chat.
    asked_in = ASKED_IN_PANEL if from_panel else ASKED_IN_DESK if host_turn(session) else ""
    if asked_in == ASKED_IN_PANEL:
        view["notes"] = [*view["notes"], PANEL_NOTE]
    elif asked_in == ASKED_IN_DESK:
        view["notes"] = [*view["notes"], DESK_NOTE]
    from openexecutive.integrations import erpnext_sod_all

    if erpnext_sod_all.routes(doctype, operation):
        return await _route_and_leave(session, person, email, doctype, fields, why, check_args, checked, asked_in)
    # Read again after the check, with no await before the card is stored,
    # so calls made together never pass OPEN_CARDS_MAX.
    full = _cards_full(person.id, doctype, _keyed(operation, name, fields))
    if full is not None:
        return _error(full), False
    from openexecutive.integrations.erpnext_card_authority import decide_facts

    # What the card's "who submits it" line needs, from ERPNext's own check
    # (integrations.erpnext_card_authority), for a new draft ERPNext priced.
    facts = decide_facts(doctype, fields, checked.get("summary")) if operation == "create" else None
    try:
        decision_id, new, view = propose(
            person, doctype, fields, view, why,
            asked_by=email, session_id=getattr(session, "session_id", None),
            asked_in=asked_in, fingerprint=fingerprint_of(checked),
            operation=operation, name=name, extra={**extra, **({"decide": facts} if facts else {})} or None,
        )
    except Exception:
        logger.warning("erpnext_drafts: couldn't store the card", exc_info=True)
        return _error("Couldn't leave the card just now. Try again in a moment."), False
    if from_panel:
        # The panel's reply names it, so ERPNext can offer to open it.
        from openexecutive.integrations.erpnext_panel import note_panel_card

        note_panel_card(decision_id)
    # Only a card actually left counts towards the turn's cards and the audit:
    # the same draft again is the card already waiting.
    if new:
        audit("erpnext_draft_proposed", f"Left person {person.id} an ERPNext {doctype} {_noun(operation)} card", {
            "person_id": person.id, "decision_id": decision_id, "doctype": doctype,
            **({"operation": operation, "name": name} if operation != "create" else {}),
            **({"asked_in": asked_in} if asked_in else {}),
        })
    try:
        earlier = earlier_cards(person.id, getattr(session, "session_id", None), leaving=decision_id)
    except Exception:
        logger.warning("erpnext_drafts: couldn't read this conversation's earlier cards", exc_info=True)
        earlier = []
    return json.dumps({
        "status": "waiting_for_approval",
        "decision_id": decision_id,
        "doctype": doctype,
        **({"operation": operation} if operation != "create" else {}),
        "card": wrap_untrusted(json.dumps(view, ensure_ascii=False), source="erpnext", author="draft_check"),
        # Only what this conversation left, as each stands now.
        "earlier_cards": earlier,
        "note": (
            ("" if new else f"This is the card already waiting for the same {_noun(operation)}. ")
            + _after_approval(operation, doctype)
            + "Outside the web app, say "
            "where to find it. Speak of this conversation's earlier cards only as "
            "`earlier_cards` gives them (approved, dismissed, closed with nothing made, "
            "expired, or waiting), or not at all; never call one waiting that isn't, "
            "and never count cards from other conversations."
        ),
    }), new


async def _route_and_leave(
    session: Any, asker: Any, email: str, doctype: str, fields: dict[str, Any], why: str,
    check_args: dict[str, Any], checked: dict[str, Any], asked_in: str,
) -> tuple[str, bool]:
    """Separation of duties ``all`` (``integrations.erpnext_sod_all``): the
    card goes to someone else ERPNext's rules let decide it, checked as them;
    the asker hears only whom it waits for, never that check."""
    from openexecutive.audit.context import get_active_turn_id
    from openexecutive.delegation.gmail import normalize_email
    from openexecutive.integrations import erpnext_sod_all as sod
    from openexecutive.integrations.erpnext_card_authority import decide_facts

    if asked_in:
        return _error(sod.ASKED_THERE), False
    # The turn, else the conversation: the failed-route cap's key.
    turn = get_active_turn_id() or (
        f"session:{session.session_id}" if getattr(session, "session_id", None) else None
    )
    if not sod.tries_left(turn):
        return _error(sod.NO_MORE_TRIES), False
    # The same draft waiting on anyone, whoever approves it: never a second.
    asked_digest = _digest(int(asker.id), doctype, fields, "routed")
    if sod.already_waiting(int(asker.id), asked_digest):
        return _error(sod.ALREADY), False
    # The approver is checked on exactly the fields the card will hold.
    routed = await sod.route(asker, doctype, fields, {"doctype": doctype, "fields": fields}, checked)
    if isinstance(routed, str):
        sod.note_failed(turn)
        return _error(routed), False
    approver, theirs, third = routed
    view = card_view(doctype, theirs.get("summary"), fields)
    notes = [*view["notes"], *([sod.THIRD_NOTE] if third else [])]
    words = _one_line(why, WHY_MAX)
    if words:
        notes.append(f"In the asker's own words: {words}")
    view = {**view, "notes": notes}
    facts = decide_facts(doctype, fields, theirs.get("summary"))

    def failed(message: str) -> tuple[str, bool]:
        # Every route that leaves no card counts towards the turn's tries.
        sod.note_failed(turn)
        return _error(message), False

    if facts is None:
        # A card its approver couldn't approve (no figures to re-check by).
        return failed(sod.NO_FIGURES)
    full = _cards_full(approver.id, doctype, fields)
    if full is not None:
        return failed(sod.APPROVER_FULL)
    if sod.waiting_on_others(int(asker.id)) >= sod.PER_ASKER_MAX:
        return failed(sod.TOO_MANY)
    if sod.waiting_routed(approver_id=int(approver.id)) >= sod.PER_APPROVER_MAX:
        return failed(sod.APPROVER_FULL)
    if sod.already_waiting(int(asker.id), asked_digest):
        return failed(sod.ALREADY)
    try:
        decision_id, new, _view = propose(
            approver, doctype, fields, view, sod.title(doctype, fields, facts, asker),
            asked_by=email, session_id=getattr(session, "session_id", None),
            fingerprint=fingerprint_of(theirs), scope=f"asked:{asker.id}",
            extra={
                "routed": True, "asked_by_person_id": asker.id, "approver_person_id": approver.id,
                "approver_email": normalize_email(approver.email or ""), "asked_digest": asked_digest,
                "decide": facts,
            },
        )
    except Exception:
        logger.warning("erpnext_drafts: couldn't store the routed card", exc_info=True)
        return failed("Couldn't leave the card just now. Try again in a moment.")
    if not new:
        sod.note_failed(turn)
    if new:
        audit("erpnext_draft_proposed", f"Left person {approver.id} an ERPNext {doctype} card asked for by {asker.id}", {
            "person_id": asker.id, "approver_person_id": approver.id, "decision_id": decision_id,
            "doctype": doctype, "routed": True,
        })
    approver_name = _one_line(getattr(approver, "full_name", "") or "", NAME_MAX) or "a teammate"
    return json.dumps({
        "status": "waiting_for_someone",
        "doctype": doctype,
        # The name as data; the note is code's words only, and the approver's
        # own check stays on their card.
        "waits_for": approver_name,
        "note": (
            "With separation of duties on, this draft waits for the approval of the person in `waits_for`. Nothing "
            "is in the ERP until they approve it. Say so, in a sentence."
        ),
    }), new


def draft_tools() -> list[dict[str, Any]]:
    """The turn tools a turn ``offered`` drafts gets."""
    from openexecutive.integrations import erpnext_changes

    return [propose_tool(
        enabled_doctypes(),
        updates=erpnext_changes.update_doctypes(),
        comments=erpnext_changes.comment_doctypes(),
    )]


def chip(tool_input: dict[str, Any], parsed: dict[str, Any] | None) -> dict[str, Any] | None:
    """The chat chip for a proposal: only a stored card earns one, and it says
    nothing is in ERPNext yet. The chat shows the card itself under its
    message, by ``decision_id``."""
    if (parsed or {}).get("status") != "waiting_for_approval":
        return None
    doctype = (parsed or {}).get("doctype")
    from openexecutive.prompts.connected_systems import in_product_reply

    operation = (parsed or {}).get("operation")
    if operation in ("update", "comment") and isinstance(doctype, str):
        from openexecutive.integrations import erpnext_words

        kind = erpnext_words.with_article(erpnext_words.kind_words(doctype, operation))
        noun = f"{'change to' if operation == 'update' else 'comment on'} {kind}"
    else:
        noun = kind_label(doctype) if doctype in DRAFT_TOOLS else "ERPNext draft"
    return {
        "summary": in_product_reply(f"Waiting for your approval: {noun}").replace(": the ERP draft", ": a draft"),
        "link": "/",
        "decision_id": (parsed or {}).get("decision_id"),
    }


ERPNEXT_DRAFT_TOOL_HANDLERS: dict[str, Any] = {PROPOSE: handle_propose}


# ---------------------------------------------------------------------------
# The executor
# ---------------------------------------------------------------------------

def _desk_link(value: Any) -> str:
    """ERPNext's desk link for the draft, when it is one (``/desk/…`` from
    Frappe 16 on, ``/app/…`` before, over http or https); else "" and the
    card names the draft only."""
    from urllib.parse import urlsplit

    if not isinstance(value, str) or len(value) > 500 or any(c.isspace() for c in value):
        return ""
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc or not parts.path.startswith(("/desk/", "/app/")):
        return ""
    return value


def own_signed_caller(caller: Any, email: str) -> bool:
    """Whether the request is ``email``'s own signed sign-in on this app's
    own page: signed callers on, a ``user`` caller with that very address,
    not from a host origin's page. Not the operator under local login, a
    chat tap or an unsigned caller."""
    from openexecutive.api.caller import HOST_SURFACE, signing_on

    try:
        return (
            signing_on() and getattr(caller, "kind", None) == "user"
            and getattr(caller, "surface", "") != HOST_SURFACE
            and isinstance(getattr(caller, "email", None), str)
            and caller.email.strip().lower() == email and "@" in email
        )
    except Exception:
        return False


async def approve(instance: Any, *, caller: Any, resolver: int | None) -> dict[str, Any]:
    """Make ``instance``'s draft in ERPNext for its person, once, exactly as
    stored. Returns what was made. Raises ``ApproveRefused``."""
    from openexecutive.delegation.gmail import normalize_email
    from openexecutive.delegation.verified import NOT_YOURS, caller_refusal
    from openexecutive.memory.decision_ledger import (
        claim_for_execution,
        release_claim,
        update_open_payload,
    )
    from openexecutive.people.store import get_person

    payload = _payload(instance)
    person_id = payload.get("person_id")
    person = get_person(person_id) if isinstance(person_id, int) and not isinstance(person_id, bool) else None
    if person is None or person.id is None or not person.active or person.id != instance.approver_person_id:
        raise ApproveRefused(404, "gone", "This card is no longer there.")
    email = normalize_email(person.email or "")
    refused = caller_refusal(caller, email)
    if refused == NOT_YOURS:
        raise ApproveRefused(403, "not_yours", "Only the person this card is for can approve it.")
    if refused is not None:
        raise ApproveRefused(
            409, "caller_signing_required",
            "Approving needs signed sign-ins on this server, so that nobody else can approve it for you.",
        )
    # A teammate's card waits on teammates still being let in: turned off,
    # their cards stay but can't be carried out.
    if not person.is_principal and not (teammates_on() and person.kind == "team"):
        raise ApproveRefused(409, "principal_only", "Only the account owner can approve ERP drafts.")
    if payload.get("doctype") in DISPUTE_KINDS and payload.get("operation", "create") == "create":
        # Never a demo account, and a teammate's only as their own signed
        # caller: never the operator under local login, whom caller_refusal
        # lets approve for any address.
        if _demo(person):
            raise ApproveRefused(409, "demo", DEMO_REFUSAL)
        from openexecutive.api.caller import HOST_SURFACE

        if getattr(caller, "surface", "") == HOST_SURFACE:
            # Approved only in this app's own page or frame, whoever's it is.
            raise ApproveRefused(
                409, "own_page_only", "A dispute, credit note or return card is approved only in this app's own page.",
            )
        if not person.is_principal and not own_signed_caller(caller, email):
            raise ApproveRefused(409, "own_sign_in_required", OWN_SIGN_IN_TEXT)
    if not drafts_on():
        raise ApproveRefused(409, "drafts_off", "ERP drafts are turned off here, or the ERP isn't connected.")
    # A watch job's card: its job, its reviewer and separation of duties.
    wire = _job_approval(instance, payload, person) if payload.get("source") == JOB_SOURCE else None
    from openexecutive.integrations import erpnext_changes

    operation = payload.get("operation", "create")
    if operation not in erpnext_changes.OPERATIONS:
        raise ApproveRefused(409, "malformed", "This card can't be carried out. Dismiss it and ask again.")
    if operation == "credit":
        # A credit-limit raise (erpnext_credit): its own switches, authority
        # and both identities, checked before anything is claimed.
        from openexecutive.integrations import erpnext_credit

        erpnext_credit.approval_refusal(instance, payload, person)
    elif operation == "block":
        # A hold on a submitted invoice (erpnext_block): only the
        # payment-checks job's card, and only while the job's setting, this
        # server's switch and the pin all hold, checked again now.
        from openexecutive.integrations import erpnext_block

        if wire is None:
            raise ApproveRefused(409, "malformed", "This card can't be carried out. Dismiss it.")
        await erpnext_block.approval_refusal(payload)
    elif operation == "match":
        # A bank line matched with its vouchers (erpnext_match): only the
        # bank-matching job's card, only while ERPNEXT_BANK_MATCH and the pin
        # hold, and only as its stored slice still reads, checked again now.
        from openexecutive.integrations import erpnext_match

        if wire is None:
            raise ApproveRefused(409, "malformed", "This card can't be carried out. Dismiss it.")
        await erpnext_match.approval_refusal(instance, payload, person)
    elif operation == "fill":
        # A mailed invoice filled from its order or receipt (erpnext_fill):
        # only the invoice-capture job's card, only while
        # ERPNEXT_INVOICE_FILL and the pin hold, and only as its stored slice
        # still passes the owner's sender gate, checked again now.
        from openexecutive.integrations import erpnext_fill

        if wire is None:
            raise ApproveRefused(409, "malformed", "This card can't be carried out. Dismiss it.")
        await erpnext_fill.approval_refusal(instance, payload, person)
    elif operation == "create" and payload.get("doctype") in DRAFT_TOOLS and payload.get("doctype") not in enabled_doctypes():
        raise ApproveRefused(409, "drafts_off", drafts_off_text(payload.get("doctype")))
    elif operation != "create" and payload.get("doctype") not in erpnext_changes.enabled(operation):
        raise ApproveRefused(409, "drafts_off", erpnext_changes.changes_off_text(operation, payload.get("doctype")))
    if not _live(instance, datetime.now(UTC)):
        raise ApproveRefused(409, "expired", "This card is more than three days old. Ask again if it's still needed.")
    doctype, fields, key = payload.get("doctype"), payload.get("fields"), payload.get("card_key")
    target = payload.get("name")
    rechecked: Any
    if operation == "create":
        tool = DRAFT_TOOLS.get(doctype) if isinstance(doctype, str) else None
        rechecked = "a new draft has no name" if target is not None else check_fields(doctype, fields)
        if doctype in DISPUTE_KINDS and (
            fingerprint_of(payload) is None
            or (doctype in _PINS_POSTING_DATE and not (isinstance(fields, dict) and fields.get("posting_date")))
        ):
            # Left only with ERPNext's fingerprint and, for a credit note or
            # a return, the date its check settled: anything else was changed.
            rechecked = "malformed"
    elif operation == "credit":
        from openexecutive.integrations import erpnext_credit

        tool = erpnext_changes.OPERATION_TOOLS[operation]
        again_credit = erpnext_credit.credit_fields(fields)
        rechecked = (
            "malformed" if again_credit is None or doctype != erpnext_credit.DOCTYPE
            or erpnext_credit._doc_name(target) is None else again_credit
        )
        if not (isinstance(payload.get("fingerprint"), str) and _FINGERPRINT_RE.fullmatch(payload["fingerprint"])):
            rechecked = "no fingerprint"
    elif operation == "block":
        from openexecutive.integrations import erpnext_block

        tool = erpnext_changes.OPERATION_TOOLS[operation]
        rechecked = erpnext_block.block_fields(fields, target) if doctype == erpnext_block.DOCTYPE else "malformed"
        if fingerprint_of(payload) is None:
            rechecked = "no fingerprint"
    elif operation == "match":
        from openexecutive.integrations import erpnext_match

        tool = erpnext_changes.OPERATION_TOOLS[operation]
        rechecked = erpnext_match.match_fields(fields, target) if doctype == erpnext_match.DOCTYPE else "malformed"
        if fingerprint_of(payload) is None:
            rechecked = "no fingerprint"
    elif operation == "fill":
        from openexecutive.integrations import erpnext_fill

        tool = erpnext_changes.OPERATION_TOOLS[operation]
        rechecked = erpnext_fill.fill_fields(fields, target) if doctype == erpnext_fill.DOCTYPE else "malformed"
        if fingerprint_of(payload) is None:
            rechecked = "no fingerprint"
    else:
        tool = erpnext_changes.OPERATION_TOOLS[operation]
        again = erpnext_changes.check_change(operation, doctype, target, fields)
        rechecked = again if isinstance(again, str) else (again[1] if again[0] == target else "name changed")
        if not isinstance(payload.get("fingerprint"), str):
            rechecked = "no fingerprint"
    if (
        tool is None or payload.get("tool") != tool or isinstance(rechecked, str) or rechecked != fields
        or not isinstance(key, str) or not _KEY_RE.fullmatch(key) or key != instance.idempotency_key
        or not isinstance(doctype, str)
    ):
        raise ApproveRefused(409, "malformed", "This card can't be carried out. Dismiss it and ask again.")
    if "@" not in email:
        raise ApproveRefused(409, "no_email", "Your People entry has no email, so the ERP can't tell who you are.")
    # The card was checked as the person who asked: if their People email
    # changed since, it may now name someone else, so it isn't theirs to make.
    asked_by = payload.get("asked_by")
    routed = payload.get("routed") is True and operation == "create"
    from openexecutive.integrations import erpnext_sod_all

    if routed:
        # Separation of duties `all` (erpnext_sod_all): approved by someone
        # else than who asked, both held to the card; ERPNext refuses an
        # approver whose emails include the signed asked_by.
        why_not = await erpnext_sod_all.approval_refusal(instance, payload, person)
        if why_not is not None:
            raise ApproveRefused(409, "routed_refused", why_not)
    elif (
        erpnext_sod_all.routes(str(payload.get("doctype")), operation) and payload.get("source") != JOB_SOURCE
        and operation != "credit"
    ):
        # With `all` on, a person's own create card is approved only when it
        # was routed: one left before, or by another path, isn't, here too.
        raise ApproveRefused(409, "not_routed", erpnext_sod_all.NOT_ROUTED)
    # A credit raise may be approved by someone other than who prepared it:
    # erpnext_credit.approval_refusal held both to the card instead.
    elif operation != "credit" and (not isinstance(asked_by, str) or normalize_email(asked_by) != email):
        raise ApproveRefused(409, "changed", "Your email changed since this card was left. Dismiss it and ask again.")
    if not claim_for_execution(instance.id, resolver_person_id=resolver):
        raise ApproveRefused(409, "already_handled", "This card was already handled.")
    if operation == "match":
        # The day's cap on what this approver matches, counted at the claim
        # (a timeout still counts) in one transaction; over it, the card
        # waits again.
        from openexecutive.integrations import erpnext_match
        from openexecutive.memory.decision_ledger import release_claim

        if not erpnext_match.take_approved(payload, int(instance.id), int(person.id)):
            release_claim(instance.id)
            raise ApproveRefused(409, "match_limit", erpnext_match.LIMIT_TEXT)
    if operation == "fill":
        # Likewise the day's cap on what this approver has filled.
        from openexecutive.integrations import erpnext_fill
        from openexecutive.memory.decision_ledger import release_claim

        if not erpnext_fill.take_approved(payload, int(instance.id), int(person.id)):
            release_claim(instance.id)
            raise ApproveRefused(409, "fill_limit", erpnext_fill.LIMIT_TEXT)
    _APPROVING.add(instance.id)
    try:
        # Marked before the call, while the claim is held: if the call never
        # comes back (a restart releases the claim), the card still says an
        # approval was tried, so the note never says nothing was made. No
        # mark, no call: the card waits again and the person approves anew.
        stored = instance.proposed_payload_json
        if payload.get("tried") is not True:
            marked = {**payload, "tried": True}
            try:
                ok = update_open_payload(instance.id, marked, expected_json=stored, while_executing=True)
            except Exception:
                logger.warning("erpnext_drafts: marking card %d as tried failed", instance.id, exc_info=True)
                ok = False
            if not ok:
                release_claim(instance.id)
                raise ApproveRefused(409, "busy", "This card changed a moment ago. Approve it again.")
            payload, stored = marked, json.dumps(marked)
        return await _carry_out(instance, payload, person, email, tool, rechecked, key, stored, wire=wire)
    finally:
        _APPROVING.discard(instance.id)


async def _carry_out(
    instance: Any, payload: dict[str, Any], person: Any, email: str,
    tool: str, fields: dict[str, Any], key: str, stored: str, *, wire: dict[str, str] | None = None,
) -> dict[str, Any]:
    """``approve`` once it holds the claim: the one ERPNext call, then the
    card finished, or back to waiting with why. Raises ``ApproveRefused``.
    ``wire``: a watch job's card's ``asked_by`` and ``configured_by``
    (``_job_approval``), from its stored keys, never a model's."""
    from openexecutive.memory.decision_ledger import (
        STATUS_APPROVED_UNCHANGED,
        STATUS_FAILED,
        finish_execution,
        release_claim,
        update_open_payload,
    )
    from openexecutive.orchestrator import erpnext_caller

    doctype = payload["doctype"]
    operation = payload.get("operation", "create")
    if operation == "block" and (
        wire is None or payload.get("source") != JOB_SOURCE or payload.get("job") != "payment-checks"
    ):
        # A block is only ever the payment-checks job's card (approve checked
        # it before the claim; this keeps the executor to it on its own).
        release_claim(instance.id)
        raise ApproveRefused(409, "malformed", "This card can't be carried out. Dismiss it.")
    if operation == "match" and (
        wire is None or payload.get("source") != JOB_SOURCE or payload.get("job") != "bank-matching"
    ):
        # Likewise a match is only ever the bank-matching job's card.
        release_claim(instance.id)
        raise ApproveRefused(409, "malformed", "This card can't be carried out. Dismiss it.")
    if operation == "fill" and (
        wire is None or payload.get("source") != JOB_SOURCE or payload.get("job") != "invoice-capture"
    ):
        # And a fill only ever the invoice-capture job's card.
        release_claim(instance.id)
        raise ApproveRefused(409, "malformed", "This card can't be carried out. Dismiss it.")
    asked_by = payload.get("asked_by") if isinstance(payload.get("asked_by"), str) else email
    arguments = {**fields, "idempotency_key": key, "asked_by": asked_by}
    if wire is not None:
        # Only the write tool gets these: draft_check takes neither.
        arguments = {**arguments, "asked_by": wire["asked_by"], "configured_by": wire["configured_by"]}
    if operation == "block":
        # draft_block_invoice takes the invoice's name, never a doctype.
        arguments = {"name": payload["name"], **arguments}
    elif operation == "match":
        # draft_match_bank_line's own fixed set: the line, its vouchers, the
        # card's key and the job's identities; never a doctype.
        assert wire is not None
        arguments = {
            "name": payload["name"], "vouchers": fields["vouchers"], "idempotency_key": key,
            "asked_by": wire["asked_by"], "configured_by": wire["configured_by"],
        }
    elif operation == "fill":
        # draft_fill_purchase_invoice's own fixed set: the draft, the card's
        # source and lowerings (or, from a supplier's history, the bills
        # followed and the amount before tax), bill number and date, its key
        # and the job's identities; never a doctype.
        from openexecutive.integrations import erpnext_fill

        assert wire is not None
        shape = (
            {"history": fields["history"], "amount": fields["amount"]} if erpnext_fill.is_history(fields)
            else {"source": fields["source"], "lower": fields["lower"]}
        )
        arguments = {
            "name": payload["name"], **shape,
            "bill_no": fields["bill_no"], "bill_date": fields["bill_date"], "idempotency_key": key,
            "asked_by": wire["asked_by"], "configured_by": wire["configured_by"],
        }
    elif operation != "create":
        # The document it changes or comments on, as the card named it.
        arguments = {"doctype": doctype, "name": payload["name"], **arguments}
    # Made only if ERPNext still builds the draft the card showed. A card
    # left before fingerprints has none, and is made as before.
    expected = payload.get("fingerprint")
    if isinstance(expected, str) and _FINGERPRINT_RE.fullmatch(expected):
        arguments["expected_fingerprint"] = expected
    raw: Any = None
    try:
        with erpnext_caller.draft_executor_run(tool, arguments, email):
            raw = await _call(tool, arguments)
    except Exception as exc:
        logger.warning("erpnext_drafts: the draft call for card %d failed (%s)", instance.id, type(exc).__name__)
        raw = _error("The ERP didn't answer in time; it may or may not have made the draft.")
    except BaseException:
        # Cancelled mid-call (the request went away, the API is stopping):
        # the card waits again rather than staying claimed. Approving again
        # sends the same key, so ERPNext returns the draft if it was made.
        release_claim(instance.id)
        raise
    result = _result(raw)
    name = result.get("name")
    changed: dict[str, Any] | None = None
    if operation == "block":
        from openexecutive.integrations.erpnext_block import made as block_made

        changed = block_made(payload["name"], result)
    elif operation == "match":
        from openexecutive.integrations.erpnext_match import made as match_made

        changed = match_made(payload["name"], result)
    elif operation == "fill":
        from openexecutive.integrations.erpnext_fill import made as fill_made

        changed = fill_made(payload["name"], result)
    elif operation != "create":
        from openexecutive.integrations.erpnext_changes import made

        # A credit raise is draft_update's: its success is an update's.
        changed = made("update" if operation == "credit" else operation, doctype, payload["name"], result)
        if changed is not None and operation == "credit":
            from openexecutive.integrations.erpnext_credit import made_extra

            changed = {**changed, "operation": operation, **made_extra(payload)}
    if changed is not None or (
        operation == "create" and result.get("ok") is True and result.get("docstatus") == 0
        and isinstance(name, str) and _DOC_NAME_RE.fullmatch(name)
    ):
        created = changed if changed is not None else {
            "doctype": doctype, "name": name, "url": _desk_link(result.get("url")),
            "already_created": result.get("already_created") is True,
        }
        name = created["name"]
        # The "OE Draft" row's seal in oe_connector's hash chain: kept here too,
        # so the log in ERPNext and this record check each other.
        seal, place = result.get("row_hash"), result.get("chain_index")
        if isinstance(seal, str) and _FINGERPRINT_RE.fullmatch(seal):
            created["row_hash"] = seal
            # Its place too, so a check can tell the newest rows are gone.
            if isinstance(place, int) and not isinstance(place, bool) and place > 0:
                created["chain_index"] = place
        if not finish_execution(
            instance.id, STATUS_APPROVED_UNCHANGED,
            final_payload={**payload, "created": created}, external_event_id=name,
        ):
            # The claim was lost meanwhile; the card waits again, and approving
            # it once more returns this same draft (already_created).
            logger.warning("erpnext_drafts: card %d's draft was made but the card wasn't closed", instance.id)
        audit("erpnext_draft_created", f"Person {person.id} approved an ERPNext {doctype} {_noun(operation)}", {
            "person_id": person.id, "decision_id": instance.id, "doctype": doctype, "name": name,
            **({"operation": operation} if operation != "create" else {}),
            **_identities(payload),
            "already_created": created["already_created"],
            **{k: created[k] for k in ("row_hash", "chain_index") if k in created},
        })
        if operation == "create" and doctype == DISPUTE and isinstance(fields.get("sales_invoice"), str):
            # Its invoice gets no reminder from now on: the cards waiting
            # for one say so now, before anyone approves one to be refused.
            try:
                flagged = flag_disputed_reminders(fields["sales_invoice"], int(instance.id))
                if flagged:
                    logger.info("erpnext_drafts: flagged %d waiting reminder card(s) after a dispute", flagged)
            except Exception:
                logger.warning("erpnext_drafts: couldn't flag the waiting reminder cards", exc_info=True)
        return created
    reason = _refusal_text(raw)
    if operation == "credit":
        from openexecutive.integrations import erpnext_credit

        # Final either way: approving again would refuse again.
        final_text = (
            erpnext_credit.CHANGED_TEXT if CHANGED_SINCE_PROPOSED in reason
            else erpnext_credit.SOD_TEXT if erpnext_credit.SOD_REFUSED in reason else None
        )
        if final_text is not None:
            # Our own code for why it closed (decided_cards_note): a change
            # since the card was left is changed_since_proposed; a refusal
            # for separation of duties has no code of its own, so the note
            # gives no reason rather than a wrong one.
            closed = {"closed_code": CLOSED_CHANGED} if final_text == erpnext_credit.CHANGED_TEXT else {}
            finish_execution(instance.id, STATUS_FAILED, final_payload={**payload, "last_error": reason, **closed})
            audit("erpnext_draft_changed", f"Person {person.id}'s credit-limit raise wasn't made and its card closed", {
                "person_id": person.id, "decision_id": instance.id, "doctype": doctype, "operation": operation,
                **_identities(payload),
            })
            code = "changed_since_proposed" if final_text == erpnext_credit.CHANGED_TEXT else "separation_of_duties"
            raise ApproveRefused(409, code, final_text)
    if operation == "block":
        from openexecutive.integrations import erpnext_block

        # A block's own final refusals (a limit, a person's unblock, not from
        # the job's card): approving again would refuse again.
        final = erpnext_block.final_refusal(reason)
        if final is None and CHANGED_SINCE_PROPOSED in reason:
            final = ("changed_since_proposed", erpnext_block.CHANGED_TEXT)
        if final is not None:
            finish_execution(instance.id, STATUS_FAILED, final_payload={**payload, "last_error": reason})
            audit("erpnext_draft_changed", f"Person {person.id}'s ERPNext hold wasn't made and its card closed", {
                "person_id": person.id, "decision_id": instance.id, "doctype": doctype, "operation": operation,
                "reason": final[0], **_identities(payload),
            })
            raise ApproveRefused(409, final[0], final[1])
    if operation == "match":
        from openexecutive.integrations import erpnext_match

        # A match's own final refusals (ERPNext's limit, a line already
        # reconciled, not from the job's card), and a changed line or voucher.
        found = erpnext_match.final_refusal(reason)
        if found is None and CHANGED_SINCE_PROPOSED in reason:
            found = ("changed_since_proposed", erpnext_match.CHANGED_TEXT)
        if found is not None:
            finish_execution(instance.id, STATUS_FAILED, final_payload={**payload, "last_error": reason})
            audit("erpnext_draft_changed", f"Person {person.id}'s ERPNext bank match wasn't made and its card closed", {
                "person_id": person.id, "decision_id": instance.id, "doctype": doctype, "operation": operation,
                "reason": found[0], **_identities(payload),
            })
            raise ApproveRefused(409, found[0], found[1])
    if operation == "fill":
        from openexecutive.integrations import erpnext_fill

        # A fill's own final refusals (a bill number in use, not the
        # assignee, the sender gate, not from the job's card), and a changed
        # draft, mail, supplier or source.
        filled = erpnext_fill.final_refusal(reason)
        if filled is None and CHANGED_SINCE_PROPOSED in reason:
            filled = ("changed_since_proposed", erpnext_fill.CHANGED_TEXT)
        if filled is not None:
            finish_execution(instance.id, STATUS_FAILED, final_payload={**payload, "last_error": reason})
            audit("erpnext_draft_changed", f"Person {person.id}'s ERPNext invoice fill wasn't made and its card closed", {
                "person_id": person.id, "decision_id": instance.id, "doctype": doctype, "operation": operation,
                "reason": filled[0], **_identities(payload),
            })
            raise ApproveRefused(409, filled[0], filled[1])
    if doctype == "Dunning" and operation == "create" and disputed(reason):
        # The invoice has an open dispute: no reminder is made for it from
        # any card, so approving again would refuse again. Closed in fixed
        # words; ERPNext's are kept in the record only.
        finish_execution(
            instance.id, STATUS_FAILED,
            final_payload={**payload, "last_error": reason, "closed_code": CLOSED_DISPUTED},
        )
        audit("erpnext_draft_changed", f"Person {person.id}'s ERPNext reminder wasn't made: its invoice is disputed", {
            "person_id": person.id, "decision_id": instance.id, "doctype": doctype, "reason": CLOSED_DISPUTED,
            **_identities(payload),
        })
        raise ApproveRefused(409, CLOSED_DISPUTED, DISPUTED_TEXT)
    if wire is not None and doctype == "ToDo" and operation == "create" and already_open(reason):
        # A ToDo for this is already open in the ERP: handled, not failed.
        # No attempt is counted and nothing is retried; ERPNext's words are
        # kept in the record only, never shown.
        finish_execution(
            instance.id, STATUS_FAILED,
            final_payload={**payload, "last_error": reason, "closed_code": CLOSED_ALREADY_OPEN},
        )
        audit("erpnext_draft_already_open", f"Person {person.id}'s ERPNext ToDo was already open; its card closed", {
            "person_id": person.id, "decision_id": instance.id, "doctype": doctype, **_identities(payload),
        })
        raise ApproveRefused(409, CLOSED_ALREADY_OPEN, ALREADY_OPEN_TEXT)
    if wire is not None and any(marker in reason for marker in CONFIGURER_MARKERS):
        # The site records another configurer for the job, or none: final.
        finish_execution(instance.id, STATUS_FAILED, final_payload={**payload, "last_error": reason})
        audit("erpnext_draft_configurer_refused", f"ERPNext refused watch job {payload.get('job')}'s card over its configurer", {
            "person_id": person.id, "decision_id": instance.id, "doctype": doctype, "job": payload.get("job"),
            "configured_by_person_id": payload.get("configured_by_person_id"),
        })
        raise ApproveRefused(409, "configurer_not_recorded", CONFIGURER_TEXT)
    if wire is not None and SOD_REFUSED in reason:
        # oe_connector's own separation of duties: final, as ours is.
        finish_execution(instance.id, STATUS_FAILED, final_payload={**payload, "last_error": reason})
        audit("erpnext_draft_sod_refused", f"ERPNext refused person {person.id} watch job {payload.get('job')}'s card", {
            "person_id": person.id, "decision_id": instance.id, "doctype": doctype, "job": payload.get("job"),
            "configured_by_person_id": payload.get("configured_by_person_id"), "reason": "erpnext",
        })
        raise ApproveRefused(409, "separation_of_duties", SOD_ERP_TEXT)
    repeating = repeating_refusal(reason)
    if repeating is not None:
        # The day's limit, the site's cap or a kind of draft the site doesn't
        # take: approving again would only refuse again (and use up a try), so
        # the card is closed for good, saying why in our own words.
        finish_execution(
            instance.id, STATUS_FAILED,
            final_payload={**payload, "last_error": reason, "closed_code": repeating[0]},
        )
        audit("erpnext_draft_refused", f"Person {person.id}'s ERPNext {doctype} draft was refused; its card closed", {
            "person_id": person.id, "decision_id": instance.id, "doctype": doctype, "reason": repeating[0],
            **({"operation": operation} if operation != "create" else {}),
            **_identities(payload),
        })
        raise ApproveRefused(409, repeating[0], repeating[1])
    # Anywhere in it: the MCP layer may put its own words before a tool's error.
    if CHANGED_SINCE_PROPOSED in reason or (doctype == "Dunning" and _DUNNING_STALE in reason):
        # Nothing was made, and approving again would refuse again: the card
        # is closed, and asking again leaves one with the draft as it is now.
        finish_execution(
            instance.id, STATUS_FAILED,
            final_payload={**payload, "last_error": reason, "closed_code": CLOSED_CHANGED},
        )
        audit("erpnext_draft_changed", f"Person {person.id}'s ERPNext {doctype} draft changed since its card", {
            "person_id": person.id, "decision_id": instance.id, "doctype": doctype,
        })
        raise ApproveRefused(
            409, "changed_since_proposed",
            "This draft changed in the ERP since the card was left (a source document, a price or a "
            "rate), so nothing was made and the card is closed. Ask for it again to see it as it is now.",
        )
    attempts = int(payload.get("attempts") or 0) + 1
    audit("erpnext_draft_failed", f"Person {person.id}'s ERPNext {doctype} draft wasn't made", {
        "person_id": person.id, "decision_id": instance.id, "doctype": doctype, "attempts": attempts,
        **_identities(payload),
    })
    if attempts >= ATTEMPTS_MAX:
        # Our own code for why it closed, for the conversation's later turns
        # (decided_cards_note). A refusal and a timeout can't be told apart
        # by the answer's shape, so every such close is no_answer.
        finish_execution(
            instance.id, STATUS_FAILED,
            final_payload={**payload, "attempts": attempts, "last_error": reason, "closed_code": CLOSED_NO_ANSWER},
        )
        raise ApproveRefused(502, "draft_failed", f"The ERP didn't make the draft: {reason} This card has been tried {attempts} times, so it is closed.")
    # Back to waiting, with the reason: approving again sends the same card
    # key, so ERPNext returns the draft if it was made after all. The reason
    # and count are written while the claim is still held, then released, so
    # a second tap can't claim it in between and the count is never lost.
    if not update_open_payload(
        instance.id, {**payload, "attempts": attempts, "last_error": reason},
        expected_json=stored, while_executing=True,
    ):
        logger.warning("erpnext_drafts: couldn't note card %d's failed attempt", instance.id)
    release_claim(instance.id)
    raise ApproveRefused(
        502, "draft_failed",
        f"The ERP didn't make the draft: {reason} You can approve it again; it won't make a second one.",
    )


def _identities(payload: dict[str, Any]) -> dict[str, Any]:
    """A credit raise's audit rows name who prepared it and who approves; a
    watch job's card's, the job and who set it up."""
    if payload.get("source") == JOB_SOURCE:
        return {k: payload.get(k) for k in ("job", "configured_by_person_id", "approver_person_id")}
    if payload.get("operation") != "credit":
        return {}
    return {k: payload.get(k) for k in ("asked_by_person_id", "approver_person_id")}


async def dismissed(instance: Any) -> None:
    """After a card was dismissed: the audit row (nothing was written)."""
    payload = _payload(instance)
    person_id = payload.get("person_id")
    # Who tapped Dismiss: the principal, for a card passed to them when its
    # person left (people.leaver_cards).
    by = getattr(instance, "resolver_person_id", None) or person_id
    audit("erpnext_draft_dismissed", f"Person {by} dismissed an ERPNext draft card", {
        "person_id": person_id, "dismissed_by": by, "passed": bool(getattr(instance, "passed_at", None)),
        "decision_id": instance.id, "doctype": payload.get("doctype"),
    })


# A watch job's proposed rule as oe_connector keys its "OE Draft" row
# (rule_proposals.py: "rule:<name>:<step>"; draft_chain.LOCAL_ONLY_KEY takes
# the name as [^:]+). An "OE Proposed Rule" is named by Frappe's hash, so a
# name of anything else is not one.
_PROPOSED_RULE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,139}")
# The audit rows one page reads; the loop stops on an empty page, so a
# smaller cap in the logger only means more pages.
_PROPOSAL_PAGE = 1000


def _proposal_seals() -> dict[str, dict[str, Any]]:
    """Every rule a watch job proposed in ERPNext that oe_connector sealed,
    as its "OE Draft" log should hold it: {"rule:<name>:propose":
    {"row_hash", "chain_index"}}, from the job's ``watch_proposal`` audit rows
    (watch.runner._audit_proposal keeps each seal there, as a card keeps its
    own). Only a proposal that answered (outcome "proposed") with a name and
    a seal; one that timed out may or may not be in the log, and says so in
    its own row (if it was written, --expect flags it until an operator
    looks: it fails closed).

    The first seal recorded for a name is the one exported: an
    "OE Proposed Rule" is never renamed or proposed twice, so a later row
    with the same name and another seal is never honest (an answer from
    ERPNext re-anchoring a row rewritten since), and is logged, never
    taken."""
    from openexecutive.audit.logger import get_audit_logger

    seals: dict[str, dict[str, Any]] = {}
    audit = get_audit_logger()
    offset = 0
    while True:
        rows = audit.query(
            event_type="watch_proposal", limit=_PROPOSAL_PAGE, offset=offset, include_private=True, all_owners=True,
        )
        if not rows:
            return seals
        for row in rows:
            details = row.details if isinstance(row.details, dict) else {}
            name, seal, place = details.get("name"), details.get("row_hash"), details.get("chain_index")
            if (
                details.get("outcome") == "proposed"
                and isinstance(name, str) and _PROPOSED_RULE_NAME_RE.fullmatch(name)
                and isinstance(seal, str) and _FINGERPRINT_RE.fullmatch(seal)
            ):
                key = f"rule:{name}:propose"
                sealed = {
                    "row_hash": seal,
                    "chain_index": place if isinstance(place, int) and not isinstance(place, bool) else 0,
                }
                before = seals.get(key)
                if before is not None and before != sealed:
                    logger.warning(
                        "draft seals: proposal %s was recorded with two seals; the first is kept", name,
                    )
                # Rows come newest first, so the last one read is the first recorded.
                seals[key] = sealed
        offset += len(rows)


def recorded_seals() -> dict[str, dict[str, Any]]:
    """Every row this install had oe_connector seal in its "OE Draft" log, as
    the log should hold it: {key: {"row_hash", "chain_index"}}. A draft made
    from a card is keyed by the card's key; a rule a person's approval-limit
    card or a watch job (bank rules) proposed, by oe_connector's own
    "rule:<name>:propose", which is also what lets
    ``oe-connector-verify-drafts --expect`` excuse the rule's decision rows
    made in the desk (enable, dismiss, stale, withdraw). The JSON it compares
    with the log, so rows removed or rewritten there show
    (``scripts/erpnext-draft-seals.py``)."""
    from openexecutive.memory.decision_ledger import list_instances

    seals: dict[str, dict[str, Any]] = {}
    for card in list_instances(DECISION_CLASS, limit=100000):
        try:
            created = json.loads(card.final_payload_json or "{}").get("created") or {}
        except (TypeError, ValueError):
            continue
        seal, place = created.get("row_hash"), created.get("chain_index")
        if isinstance(seal, str) and _FINGERPRINT_RE.fullmatch(seal) and isinstance(card.idempotency_key, str):
            seals[card.idempotency_key] = {"row_hash": seal, "chain_index": place if isinstance(place, int) else 0}
    # The rules proposed, under the proposal's own key, rule:<name>:propose:
    # first a person's approval-limit cards (integrations.erpnext_rules), then
    # the watch jobs' audit rows. No name is proposed twice.
    from openexecutive.integrations.erpnext_rules import recorded_seals as rule_seals

    for key, sealed in (*rule_seals().items(), *_proposal_seals().items()):
        seals.setdefault(key, sealed)
    return seals
