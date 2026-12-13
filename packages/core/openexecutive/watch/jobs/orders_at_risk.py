"""The orders-at-risk job: customer orders whose promised date the stock
and supply on hand won't meet, Work Orders short of a late component, and
customers already waiting on a back order, before they call.

Each weekday at 07:45 company time (after collections, late deliveries and
quote follow-up, so the buyer's chase card for a late purchase order is in
place before the sales desk's card for the customer it hits) it reads:

1. **oe_connector's Orders at Risk report** (``run_report``, view "Needs
   action", up to ``horizon_days`` ahead): one row per sales line at risk,
   per Work Order short of a component, and per back order, in that order.
   oe_connector does the allocation in code, as the job's own ERP user: by
   promised date, reservations and linked orders first, then stock on hand,
   then open supply by its date. It never works out a date: a line's likely
   date is the supplier's new date where one is set, else unknown. Every
   value in a row is a code, a number, a date or an ERPNext name; the
   columns it reads are named in the call (``COLUMNS``), as oe_connector's
   shape vectors list them. Its summary is read by fieldname;
2. **the suppliers' delivery record** over the last 12 months, the same
   read as late deliveries' read 2 (``run_report`` Supplier Delivery
   Record), only when read 1 names a purchase order.

Its rules are code (``found``, ``build``), unit-tested on fixed rows:

- **An order at risk** is a Sales Order with an ``at_risk`` row (covered
  late or not covered), never one of a customer in ``skip_customers``.
  Order: the soonest promise first, then the larger value at risk, then the
  order's name.
- **A Work Order short** is a ``work_order`` row: an open Work Order whose
  components aren't covered by its planned start.
- **A back order** is a sales line promised before today and still open.

What it leaves:

- **One notice, "Customer orders at risk",** kept current through the day
  (``updates_notice``): up to ``NOTICE_MAX`` orders, each with its customer,
  promised and likely dates, what's short, what it waits on, the supplier's
  record and the value at risk. Its notes, in code's own words, always say
  the rules it allocated by, and say when the list was cut, when lines were
  listed apart, and when the job's user couldn't read everything.
- **A ToDo card per order at risk,** on the Sales Order, for the job's
  ``assign_to`` (the sales desk), else its reviewer: "Tell <customer> about
  <order>: ... Check the date with the buyer before you give the customer
  one." The system never gives a customer a date; a person does.
- **A ToDo card per Work Order short,** on the Work Order, for
  ``assign_to_planner``, else the reviewer.
- **On Mondays, "Customers waiting on back orders":** up to ``BACKLOG_MAX``
  lines, by customer. No card per back order: they are late already.

Each order and Work Order is carded once a week (``WatchJob.once``, the
finding keys ``so:<order>:<ISO week>`` and ``wo:<work order>:<ISO week>``),
and never while an earlier week's card for it still waits. No card for any
row when read 1 was cut (an order's lines may be short); the principal hears
once a week that tasks were held back. No model is called: every line is
code's.
"""
from __future__ import annotations

import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, time, timedelta
from typing import Any

from openexecutive.watch.jobs import late_deliveries as _ld
from openexecutive.watch.registry import (
    CardSpec,
    DraftSpec,
    Prior,
    ReadArguments,
    Settings,
    WatchJob,
    WatchRead,
)

JOB_ID = "orders-at-risk"
DOCTYPE = "ToDo"
SALES_ORDER = "Sales Order"
WORK_ORDER = "Work Order"
PURCHASE_ORDER = "Purchase Order"
REPORT = "Orders at Risk"
VIEW = "Needs action"
# The columns read 1 names, as oe_connector's watch_shape_vectors.json lists
# them for this job: exactly these, in this order (run_report leaves out a
# column with no value in any row unless it is named).
COLUMNS = [
    "row_kind", "sales_order", "customer", "customer_name", "item_code", "item_name", "warehouse", "promised",
    "open_qty", "stock_uom", "short", "status", "likely_date", "cause_doctype", "cause", "supplier", "days_late",
    "value", "free_elsewhere_qty", "free_elsewhere_warehouse", "material_request", "work_order", "planned_start",
    "component",
]
RISK_SHAPE: Mapping[str, Any] = {
    "report_name": REPORT,
    "filters": {"company": "$company", "to_date": "$date", "view": VIEW},
    "columns": COLUMNS,
    "limit": "$int",
}
# Read 2 is late deliveries' own.
RECORD_SHAPE = _ld.RECORD_SHAPE
READ_LIMIT = 500
NOTICE_MAX = 10
BACKLOG_MAX = 20
# Promised (or planned to start) this many days ahead or fewer: High.
HIGH_WITHIN_DAYS = 3
DRAFTS_MAX = 50
LINES_SHOWN = 3
DESCRIPTION_MAX = 1000
TEXT_MAX = 140
COUNT_MAX = 9_999_999
# The report's own words for its rules (orders_at_risk_vector.json, "rules"):
# said on every notice.
RULES = (
    "Allocated by promised date: reservations and linked orders first, then stock on hand, then open supply "
    "by its date. The supplier's new date where one is set, otherwise unknown. Stock in other warehouses isn't "
    "moved."
)
STATUSES = frozenset({"covered_late", "not_covered"})
BACK_ORDER_STATUSES = STATUSES | {"covered"}
KINDS = frozenset({"at_risk", "work_order", "back_order"})
SUMMARY_COUNTS = frozenset({
    "orders_at_risk", "lines_covered_late", "lines_not_covered", "back_orders", "work_orders_short", "lines_apart",
    "reach_narrowed", "not_counted",
})

# A ToDo's description, code's templates only (never a model's).
CLOSING = "Check the date with the buyer before you give the customer one."
SO_TEMPLATE = "Tell {customer} about {order}: {short} promised {promised}, {likely}. {cause} " + CLOSING
WO_TEMPLATE = "Plan around {order}: {short} short for its start on {start}, {likely}. {cause}"
LIKELY = "likely {day}"
LIKELY_UNKNOWN = "likely date unknown"
LIKELY_NO_NEW_DATE = "likely date unknown: the supplier has given no new date"
WAITS_ON = "It waits on {cause}"
WAITS_FROM = " from {supplier}"
WAITS_LATE = ", {days} late"
NOTHING_ON_ORDER = "Nothing is on order for {qty} of them."

_QTY = r"\d{1,10}(?:\.\d{1,3})?"
_DAY = r"\d{4}-\d{2}-\d{2}"
_DAYS = r"(?:1 day|[1-9]\d{0,4} days)"
_SHORT = _QTY + r" of (?P<item>.{1,140})(?: and (?:1 more line|[1-9]\d{0,3} more lines))?"
_LIKELY = r"(?:likely " + _DAY + r"|likely date unknown(?:: the supplier has given no new date)?)"
_CAUSE = (
    r"(?:It waits on (?P<cause>\S{1,140})(?: from (?P<supplier>.{1,140}?))?(?:, " + _DAYS + r" late)?\."
    r"|Nothing is on order for " + _QTY + r" of them\.)"
)
_SO_RE = re.compile(
    r"Tell (?P<customer>.{1,140}) about (?P<order>\S{1,140}): " + _SHORT + r" promised " + _DAY + r", "
    + _LIKELY + r"\. " + _CAUSE + r" " + re.escape(CLOSING)
)
_WO_RE = re.compile(
    r"Plan around (?P<order>\S{1,140}): " + _SHORT.replace("more line", "more component")
    + r" short for its start on " + _DAY + r", " + _LIKELY + r"\. " + _CAUSE
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")

NOTICE_TITLE = "Customer orders at risk"
BACKLOG_TITLE = "Customers waiting on back orders"
SUBJECTS = (
    r"(?:1 customer order|[1-9]\d{0,6} customer orders) at risk"
    r"|Customers waiting on back orders: (?:1 line|[1-9]\d{0,6} lines)"
)
MORE_LINE = "{n} more orders at risk; the first {shown} are shown."
BACKLOG_MORE_LINE = "{n} more back order lines; the first {shown} are shown."
APART_LINE = (
    "{n} sales lines are listed apart (no promised date, a drop-ship line not linked to its purchase order, or "
    "one the report couldn't work out); they are in the Orders at Risk report."
)
NARROWED_LINE = "Worked out over the orders the job's user can see."
NOT_COUNTED_LINE = (
    "The job's user can't read {n} of Work Order, Material Request and Stock Reservation Entry, so supply or "
    "Work Orders may be missing: run oe-connector-setup-reader again."
)
CUT_LINE = (
    "Not every line could be read this run (the report counts {n} orders at risk in all), so some orders may "
    "be missing or shown short; no tasks were prepared this run."
)
CUT_LINE_UNCOUNTED = (
    "Not every line could be read this run, so some orders may be missing or shown short; no tasks were "
    "prepared this run."
)
RECORD_CUT_LINE = _ld.RECORD_CUT_LINE
HELD_LINE = (
    "Orders at Risk couldn't all be read this run (more lines than one read takes), so tasks for {n} orders "
    "and Work Orders were held back. Lower horizon_days, or list customers told another way in "
    "skip_customers, to narrow the job."
)
UNTASKED_LINE = (
    "Some orders shown couldn't get a task: their name or an item's doesn't fit the task's text. Tell the "
    "customer through the ERP."
)
KEPT_LINE = (
    "The ERP didn't let the job's reviewer prepare its task, so it is told here: tell the customer through the "
    "ERP, or give the reviewer access to the sales order."
)
KEPT_WO_LINE = (
    "The ERP didn't let the job's reviewer prepare its task, so it is told here: plan around it in the ERP, or "
    "give the reviewer access to the work order."
)
PLANNER_LINE = (
    "The job's assign_to_planner can't take Work Order tasks (it names the person who set up the job, a demo "
    "account, or isn't a plain email address), so none were prepared. Name someone else in the job's "
    "settings (whoever runs the app changes them)."
)
# The reviewer can't take a kind's tasks and no setting names someone else:
# the principal hears it once a run, with the count (code's words only).
NO_ASSIGNEE_LINE = (
    "{n} {what} got no task: {setting} is empty and the job's reviewer can't take them ({why}). Name someone "
    "in {setting} (whoever runs the app changes it), or another reviewer in Settings → Watch jobs."
)
REVIEWER_WHY = {
    "no_reviewer": "the job has no reviewer",
    "no_email": "their People entry has no email address",
    "configurer": "they set the job up, and never take its tasks",
    "demo": "it is a demo account",
    "not_ascii": "their address isn't a plain email address",
}
BACKLOG_CUT_LINE = "Not every line could be read this run, so some back orders may be missing."


# --------------------------------------------------------------------------- #
# Reading the results
# --------------------------------------------------------------------------- #


def _amount(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def _count(value: object) -> int | None:
    found = _amount(value)
    if found is None or found < 0 or found != int(found) or found > COUNT_MAX:
        return None
    return int(found)


def _day(value: object) -> date | None:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _name(value: object) -> str:
    return value.strip() if isinstance(value, str) and value.strip() and len(value) <= TEXT_MAX else ""


@dataclass(frozen=True)
class Row:
    """One row of read 1, held to the contract: a row that doesn't fit is
    dropped, never guessed at."""

    kind: str
    sales_order: str
    customer: str
    customer_name: str
    item: str
    item_name: str
    promised: date | None
    open_qty: float | None
    short: float
    status: str
    likely: date | None
    cause_doctype: str
    cause: str
    supplier: str
    days_late: int | None
    value: float
    work_order: str
    start: date | None
    component: str

    @property
    def who(self) -> str:
        """The customer as a person reads it: its name, else its id."""
        return self.customer_name or self.customer

    @property
    def what(self) -> str:
        """The item as a person reads it: its name, else its code."""
        return self.item_name or self.item


def _row(raw: Mapping[str, Any]) -> Row | None:
    kind = raw.get("row_kind")
    status = raw.get("status")
    # A back order is late whatever its status; an order at risk or a Work
    # Order short is covered late or not covered ("Needs action" never holds
    # a covered one).
    if kind not in KINDS or status not in (BACK_ORDER_STATUSES if kind == "back_order" else STATUSES):
        return None
    short = _amount(raw.get("short"))
    value = _amount(raw.get("value"))
    days_late = raw.get("days_late")
    if days_late is not None and _count(days_late) is None:
        return None
    cause_doctype = raw.get("cause_doctype")
    if cause_doctype not in (None, PURCHASE_ORDER, WORK_ORDER):
        return None
    row = Row(
        kind=str(kind), sales_order=_name(raw.get("sales_order")), customer=_name(raw.get("customer")),
        customer_name=_name(raw.get("customer_name")), item=_name(raw.get("item_code")),
        item_name=_name(raw.get("item_name")), promised=_day(raw.get("promised")),
        open_qty=_amount(raw.get("open_qty")), short=short if short is not None else -1.0, status=str(status),
        likely=_day(raw.get("likely_date")), cause_doctype=cause_doctype or "", cause=_name(raw.get("cause")),
        supplier=_name(raw.get("supplier")), days_late=_count(days_late) if days_late is not None else None,
        value=value if value is not None and value >= 0 else 0.0, work_order=_name(raw.get("work_order")),
        start=_day(raw.get("planned_start")), component=_name(raw.get("component")),
    )
    if row.short < 0 or bool(row.cause_doctype) != bool(row.cause):
        return None
    if row.kind == "work_order":
        if not row.work_order or not row.component or row.start is None or row.short <= 0:
            return None
    elif (
        not row.sales_order or not row.customer or not row.item or row.promised is None
        or row.open_qty is None or row.open_qty <= 0
    ):
        return None
    return row


def rows(result: Mapping[str, Any]) -> list[Row]:
    """Read 1's rows that fit the contract, in the report's order."""
    raw = result.get("rows")
    if not isinstance(raw, list):
        raise ValueError("no rows")
    return [row for r in raw if isinstance(r, Mapping) and (row := _row(r)) is not None]


def summary(result: Mapping[str, Any]) -> dict[str, int]:
    """Read 1's summary counts by fieldname (labels may be translated): only
    whole counts of the contract's own fieldnames; an older report's summary
    without fieldnames gives none."""
    out: dict[str, int] = {}
    items = result.get("summary")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, Mapping):
            continue
        field = item.get("fieldname")
        count = _count(item.get("value"))
        if field in SUMMARY_COUNTS and count is not None:
            out[str(field)] = count
    return out


@dataclass(frozen=True)
class Risk:
    """An order at risk (``doctype`` Sales Order, its at_risk rows) or a Work
    Order short (its work_order rows), as the job raises it."""

    doctype: str
    name: str
    lines: tuple[Row, ...]
    week: str

    @property
    def first(self) -> Row:
        """The row a card names: the soonest promise (or start), then the
        most short, then the item."""
        return sorted(self.lines, key=lambda r: (_when(r), -r.short, r.item, r.component))[0]

    @property
    def when(self) -> date:
        return min(_when(r) for r in self.lines)

    @property
    def value(self) -> float:
        return round(sum(r.value for r in self.lines), 2)

    @property
    def key(self) -> str:
        return f"{'so' if self.doctype == SALES_ORDER else 'wo'}:{self.name}:{self.week}"


def _when(row: Row) -> date:
    when = row.start if row.kind == "work_order" else row.promised
    assert when is not None  # _row holds every kept row to it
    return when


def week_of(day: date) -> str:
    return _ld.week_of(day)


def _skipped(row: Row, settings: Settings) -> bool:
    skipped = set(settings.get("skip_customers") or [])
    return bool(skipped) and bool({row.customer, row.customer_name} & skipped)


def _grouped(found: Sequence[Row], doctype: str, today: date) -> list[Risk]:
    by: dict[str, list[Row]] = {}
    for row in found:
        by.setdefault(row.sales_order if doctype == SALES_ORDER else row.work_order, []).append(row)
    week = week_of(today)
    risks = [Risk(doctype, name, tuple(lines), week) for name, lines in by.items()]
    return sorted(risks, key=lambda r: (r.when, -r.value, r.name))


def at_risk(result: Mapping[str, Any], settings: Settings, today: date) -> list[Risk]:
    """The orders at risk, in the job's order."""
    return _grouped(
        [r for r in rows(result) if r.kind == "at_risk" and not _skipped(r, settings)], SALES_ORDER, today
    )


def short_work_orders(result: Mapping[str, Any], settings: Settings, today: date) -> list[Risk]:
    """The Work Orders short of a component, in the job's order. A Work Order
    for a skipped customer's order is skipped too."""
    return _grouped(
        [r for r in rows(result) if r.kind == "work_order" and not (r.sales_order and _skipped(r, settings))],
        WORK_ORDER, today,
    )


def back_orders(result: Mapping[str, Any], settings: Settings) -> list[Row]:
    """The back order lines, by customer, then the oldest promise."""
    found = [r for r in rows(result) if r.kind == "back_order" and not _skipped(r, settings)]
    return sorted(found, key=lambda r: (r.who.casefold(), r.promised or date.min, r.sales_order, r.item))


def found(result: Mapping[str, Any], settings: Settings, today: date) -> list[Risk]:
    """Everything a card may be left for: orders at risk, then Work Orders."""
    return [*at_risk(result, settings, today), *short_work_orders(result, settings, today)]


# --------------------------------------------------------------------------- #
# The reads' arguments
# --------------------------------------------------------------------------- #


def _risk(settings: Settings, today: date, prior: Prior = ()) -> ReadArguments:
    return {
        "report_name": REPORT,
        "filters": {
            "company": settings["company"],
            "to_date": (today + timedelta(days=int(settings["horizon_days"]))).isoformat(),
            "view": VIEW,
        },
        "columns": list(COLUMNS),
        "limit": READ_LIMIT,
    }


def _suppliers(result: Mapping[str, Any]) -> set[str]:
    try:
        return {r.supplier for r in rows(result) if r.cause_doctype == PURCHASE_ORDER and r.supplier}
    except ValueError:
        return set()


def _record(settings: Settings, today: date, prior: Prior = ()) -> ReadArguments:
    if not prior or not _suppliers(prior[0]):
        return None
    return {
        "report_name": _ld.REPORT,
        "filters": {
            "company": settings["company"],
            "from_date": (today - timedelta(days=_ld.RECORD_DAYS)).isoformat(),
            "to_date": today.isoformat(),
        },
    }


# --------------------------------------------------------------------------- #
# The words
# --------------------------------------------------------------------------- #


def settled(text: str) -> str:
    return _ld.settled(text)


def nameable(name: str) -> bool:
    return _ld.nameable(name)


def _number(value: float) -> str:
    return _ld._number(value, 3)


def _days(n: int) -> str:
    return f"{n} day{'s' if n != 1 else ''}"


def _likely(row: Row) -> str:
    if row.likely is not None:
        return LIKELY.format(day=row.likely.isoformat())
    return LIKELY_NO_NEW_DATE if row.cause_doctype == PURCHASE_ORDER else LIKELY_UNKNOWN


def _cause(row: Row) -> str:
    """What the row waits on, in code's words around ERPNext's names."""
    if not row.cause:
        return NOTHING_ON_ORDER.format(qty=_number(row.short or row.open_qty or 0.0))
    text = WAITS_ON.format(cause=row.cause)
    if row.cause_doctype == PURCHASE_ORDER and row.supplier:
        text += WAITS_FROM.format(supplier=settled(row.supplier) or "its supplier")
    if row.days_late:
        text += WAITS_LATE.format(days=_days(row.days_late))
    return text + "."


def _short(risk: Risk) -> str:
    first = risk.first
    if risk.doctype == SALES_ORDER:
        qty, what, noun = first.short or first.open_qty or 0.0, settled(first.what) or "an item", "line"
    else:
        qty, what, noun = first.short, settled(first.component) or "a component", "component"
    text = f"{_number(qty)} of {what}"
    more = len(risk.lines) - 1
    if more:
        text += f" and {more} more {noun}{'s' if more != 1 else ''}"
    return text


def description(risk: Risk) -> str:
    """The ToDo's description: code's template around the row's own figures
    and ERPNext's cleaned names, at most 1,000 characters."""
    first = risk.first
    if risk.doctype == SALES_ORDER:
        assert first.promised is not None
        text = SO_TEMPLATE.format(
            customer=settled(first.who) or "the customer", order=risk.name, short=_short(risk),
            promised=first.promised.isoformat(), likely=_likely(first), cause=_cause(first),
        )
    else:
        assert first.start is not None
        text = WO_TEMPLATE.format(
            order=risk.name, short=_short(risk), start=first.start.isoformat(), likely=_likely(first),
            cause=_cause(first),
        )
    return " ".join(_CONTROL.sub(" ", text).split())[:DESCRIPTION_MAX]


def fits_template(text: object, reference_type: str, reference: str) -> bool:
    """Whether ``text`` is the job's template for a card on ``reference``
    (a Sales Order or a Work Order), as check_fields holds a stored card to
    it: the document's own name in its place, every other name its own
    clean, one line, no control characters, at most 1,000."""
    if not isinstance(text, str) or reference_type not in (SALES_ORDER, WORK_ORDER):
        return False
    found = (_SO_RE if reference_type == SALES_ORDER else _WO_RE).fullmatch(text)
    if (
        found is None or found.group("order") != reference or len(text) > DESCRIPTION_MAX
        or _CONTROL.search(text) or text != " ".join(text.split()) or not nameable(reference)
    ):
        return False
    names = [found.group("item"), found.group("supplier")]
    if reference_type == SALES_ORDER:
        names.append(found.group("customer"))
    if any(n is not None and n != settled(n) for n in names):
        return False
    cause = found.group("cause")
    return cause is None or nameable(cause)


def _priority(risk: Risk, today: date) -> str:
    return "High" if (risk.when - today).days <= HIGH_WITHIN_DAYS else "Medium"


def _money(amount: float, currency: str) -> str:
    return _ld._money(amount, currency)


def _lines_shown(risk: Risk) -> str:
    ordered = sorted(risk.lines, key=lambda r: (_when(r), -r.short, r.item, r.component))
    shown = []
    for r in ordered[:LINES_SHOWN]:
        if risk.doctype == SALES_ORDER:
            state = "covered late" if r.status == "covered_late" else f"{_number(r.short)} not covered"
            shown.append(f"{_number(r.open_qty or 0.0)} of {r.what}, {state}")
        else:
            shown.append(f"{_number(r.short)} of {r.component}")
    rest = len(ordered) - LINES_SHOWN
    return "; ".join(shown) + (f"; and {rest} more" if rest > 0 else "")


def _waits(row: Row) -> str:
    if not row.cause:
        return "nothing on order"
    text = row.cause
    if row.cause_doctype == PURCHASE_ORDER and row.supplier:
        text += f" from {row.supplier}"
    if row.days_late:
        text += f", {_days(row.days_late)} late"
    return text


def _notice_row(risk: Risk, currency: str, record: str, notes: tuple[str, ...] = ()) -> CardSpec:
    """An order (or Work Order) as the notice shows it: one of its rows, or
    a notice of its own (``notes``)."""
    first = risk.first
    likely = first.likely.isoformat() if first.likely is not None else "unknown"
    if risk.doctype == SALES_ORDER:
        values: tuple[tuple[str, str], ...] = (
            ("Order", risk.name),
            ("Promised", risk.when.isoformat()),
            ("Likely", likely),
            ("Lines", _lines_shown(risk)),
            ("Waits on", _waits(first)),
            *((("Supplier's record", record),) if first.cause_doctype == PURCHASE_ORDER and first.supplier else ()),
            ("Value at risk", _money(risk.value, currency)),
        )
        summary_text = first.who
    else:
        values = (
            ("Work Order", risk.name),
            ("Starts", risk.when.isoformat()),
            ("Likely", likely),
            ("Short", _lines_shown(risk)),
            ("Waits on", _waits(first)),
            *((("Supplier's record", record),) if first.cause_doctype == PURCHASE_ORDER and first.supplier else ()),
            *((("For order", first.sales_order),) if first.sales_order else ()),
        )
        summary_text = first.item_name or first.item or risk.name
    return CardSpec(key=risk.key, summary=summary_text, values=values, notes=notes)


def _backlog_row(row: Row, today: date, week: str) -> CardSpec:
    assert row.promised is not None
    ago = (today - row.promised).days
    if row.likely is not None:
        likely = row.likely.isoformat()
    elif not row.cause:
        likely = "nothing on order"
    else:
        likely = "unknown"
    return CardSpec(
        key=f"bo:{row.sales_order}:{row.item}:{week}",
        summary=row.who,
        values=(
            ("Order", row.sales_order),
            ("Waits for", f"{_number(row.open_qty or 0.0)} of {row.what}"),
            ("Promised", f"{row.promised.isoformat()}, {_days(ago)} ago"),
            ("Likely", likely),
        ),
    )


# --------------------------------------------------------------------------- #
# The findings
# --------------------------------------------------------------------------- #


def build(
    reads: Sequence[Mapping[str, Any]], settings: Settings, today: date, *,
    assignee: str = "", planner: str = "", on_card: Collection[str] = frozenset(),
) -> list[CardSpec | DraftSpec]:
    """The notices and ToDo cards, figures from the reads only.
    ``assignee``: who an order's ToDo is for (``assign_to``, else the
    reviewer's ERPNext user); ``planner``: who a Work Order's is for
    (``assign_to_planner``, else the reviewer's); ``on_card``: the finding
    refs (``"<doctype>:<name>"``) an earlier week's card still waits for (no
    second card)."""
    risk_result, record_result = reads
    risks = at_risk(risk_result, settings, today)
    works = short_work_orders(risk_result, settings, today)
    backlog = back_orders(risk_result, settings) if today.weekday() == 0 else []
    if not risks and not works and not backlog:
        return []
    counts = summary(risk_result)
    currency = _name(risk_result.get("currency"))
    cut = risk_result.get("truncated") is True
    known = _ld.records(record_result)
    record_cut = record_result.get("truncated") is True

    def record(risk: Risk) -> str:
        supplier = risk.first.supplier
        said = known.get(supplier)
        if said is not None:
            return said
        return _ld.RECORD_UNREAD if record_cut else _ld.RECORD_NONE

    drafts: list[DraftSpec] = []
    untasked: set[str] = set()
    if not cut:
        for risk in [*risks, *works]:
            ref = f"{risk.doctype}:{risk.name}"
            who = assignee if risk.doctype == SALES_ORDER else planner
            if ref in on_card or not who:
                continue
            text = description(risk)
            if not fits_template(text, risk.doctype, risk.name):
                # A name the template can't hold as is: on the notice only.
                untasked.add(risk.key)
                continue
            sales = risk.doctype == SALES_ORDER
            drafts.append(DraftSpec(
                key=risk.key,
                operation="create",
                doctype=DOCTYPE,
                fields={
                    "description": text,
                    "allocated_to": who,
                    "priority": _priority(risk, today),
                    "date": today.isoformat(),
                    "reference_type": risk.doctype,
                    "reference_name": risk.name,
                },
                expect={"reference": f"{risk.doctype} {risk.name}", "description": text},
                title=(
                    f"Tell {settled(risk.first.who) or 'the customer'} about {risk.name}" if sales
                    else f"Plan around {risk.name}"
                ),
                group=risk.first.who if sales else (risk.first.item_name or risk.first.item),
                # Told on its own only when ERPNext keeps the document from
                # the reviewer (the runner sends it to the principal).
                notice=_notice_row(risk, currency, record(risk), notes=(KEPT_LINE if sales else KEPT_WO_LINE,)),
            ))

    out: list[CardSpec | DraftSpec] = []
    held = len(risks) + len(works)
    if cut and held:
        # Never silent: the principal hears once a week that tasks were held back.
        out.append(CardSpec(
            key=f"orders-cut:{settings['company']}:{week_of(today)}",
            summary="Orders at risk held back tasks",
            notes=(HELD_LINE.format(n=held),),
            to_principal=True,
        ))
    listed = [*risks, *works]
    if listed:
        shown = listed[:NOTICE_MAX]
        notes: list[str] = [RULES]
        if len(listed) > NOTICE_MAX:
            notes.append(MORE_LINE.format(n=len(listed) - NOTICE_MAX, shown=NOTICE_MAX))
        if cut:
            total = counts.get("orders_at_risk")
            notes.append(CUT_LINE.format(n=total) if total is not None else CUT_LINE_UNCOUNTED)
        if counts.get("lines_apart"):
            notes.append(APART_LINE.format(n=counts["lines_apart"]))
        if counts.get("reach_narrowed"):
            notes.append(NARROWED_LINE)
        if counts.get("not_counted"):
            notes.append(NOT_COUNTED_LINE.format(n=counts["not_counted"]))
        if record_cut and any(record(r) == _ld.RECORD_UNREAD for r in shown):
            notes.append(RECORD_CUT_LINE)
        if untasked & {r.key for r in shown}:
            notes.append(UNTASKED_LINE)
        n = len(risks)
        out.append(CardSpec(
            key=f"risk:{settings['company']}:{today.isoformat()}",
            summary=NOTICE_TITLE,
            items=tuple(_notice_row(r, currency, record(r)) for r in shown),
            notes=tuple(notes),
            count=len(listed),
            subject=f"{n} customer order{'s' if n != 1 else ''} at risk" if n else "",
        ))
    if backlog:
        week = week_of(today)
        notes = [RULES]
        if len(backlog) > BACKLOG_MAX:
            notes.append(BACKLOG_MORE_LINE.format(n=len(backlog) - BACKLOG_MAX, shown=BACKLOG_MAX))
        if cut:
            notes.append(BACKLOG_CUT_LINE)
        out.append(CardSpec(
            key=f"backlog:{settings['company']}:{week}",
            summary=BACKLOG_TITLE,
            items=tuple(_backlog_row(r, today, week) for r in backlog[:BACKLOG_MAX]),
            notes=tuple(notes),
            count=len(backlog),
            subject=f"{BACKLOG_TITLE}: {len(backlog)} line{'s' if len(backlog) != 1 else ''}",
        ))
    return [*out, *drafts[:DRAFTS_MAX]]


def assignee(settings: Settings | None = None, key: str = "assign_to") -> str:
    """Who the job's ToDos of one kind are for: its ``key`` setting
    (``assign_to`` for orders, ``assign_to_planner`` for Work Orders), else
    its reviewer's email (their ERPNext user), else "" (no card)."""
    from openexecutive.delegation.gmail import normalize_email
    from openexecutive.people.store import get_person
    from openexecutive.watch import registry
    from openexecutive.watch.settings import assign_to_problem, effective_settings, get_row

    job = registry.get(JOB_ID)
    if job is None:
        return ""
    row = get_row(JOB_ID)
    given = str((settings if settings is not None else effective_settings(job, row)).get(key) or "")
    if given:
        # Never the job's configurer nor a demo account, read fresh: no card.
        return "" if assign_to_problem(given, row.configured_by_person_id) else given
    reviewer_id = getattr(row, "reviewer_person_id", None)
    if not isinstance(reviewer_id, int) or isinstance(reviewer_id, bool):
        return ""
    person = get_person(reviewer_id)
    email = normalize_email(person.email or "") if person is not None else ""
    # The reviewer's address is held to assign_to's rules too: never the
    # job's configurer nor a demo account (ERPNext's separation of duties
    # would refuse the first at approval anyway; this stops it earlier).
    if "@" not in email or assign_to_problem(email, row.configured_by_person_id):
        return ""
    return email


def reviewer_problem() -> str:
    """Why the job's reviewer can't take its tasks, as a ``REVIEWER_WHY``
    code, or "" when they can."""
    from openexecutive.delegation.gmail import normalize_email
    from openexecutive.people.store import get_person
    from openexecutive.watch.settings import assign_to_problem, get_row

    row = get_row(JOB_ID)
    reviewer_id = getattr(row, "reviewer_person_id", None)
    if not isinstance(reviewer_id, int) or isinstance(reviewer_id, bool):
        return "no_reviewer"
    person = get_person(reviewer_id)
    email = normalize_email(person.email or "") if person is not None else ""
    if "@" not in email:
        return "no_email"
    return assign_to_problem(email, row.configured_by_person_id)


def no_assignee_notice(dropped: dict[str, int], why: str, today: date) -> CardSpec:
    """The principal's notice that tasks weren't prepared because nobody can
    take them, by kind (``dropped``: ``assign_to`` or ``assign_to_planner``
    to a count): once a run (keyed by the day)."""
    what = {"assign_to": ("order at risk", "orders at risk"), "assign_to_planner": ("Work Order", "Work Orders")}
    notes = tuple(
        NO_ASSIGNEE_LINE.format(
            n=n, what=what[setting][0] if n == 1 else what[setting][1], setting=setting,
            why=REVIEWER_WHY.get(why, why),
        )
        for setting, n in dropped.items() if n
    )
    return CardSpec(
        key=f"no-assignee:{JOB_ID}:{today.isoformat()}",
        summary="Orders at risk prepared no tasks",
        notes=notes,
        to_principal=True,
    )


def on_earlier_card(risks: Sequence[Risk]) -> set[str]:
    """The refs (``"<doctype>:<name>"``) among ``risks`` an earlier week's
    card still waits for (live, or being approved): this week's finding gets
    no second card beside it. This week's own card is the card store's."""
    from openexecutive.integrations import erpnext_drafts as drafts
    from openexecutive.memory.decision_ledger import STATUS_EXECUTING, STATUS_PROPOSED
    from openexecutive.watch.runner import dedup_key

    this_week = {f"{r.doctype}:{r.name}": dedup_key(JOB_ID, r.key) for r in risks}
    waiting: set[str] = set()
    for card in drafts.job_cards(JOB_ID, open_only=True):
        payload = drafts._payload(card)
        fields = payload.get("fields")
        if not isinstance(fields, Mapping):
            continue
        ref = f"{fields.get('reference_type')}:{fields.get('reference_name')}"
        if ref not in this_week or payload.get("dedup_key") == this_week[ref]:
            continue
        if card.status == STATUS_EXECUTING or (card.status == STATUS_PROPOSED and drafts.card_live(card)):
            waiting.add(ref)
    return waiting


def _build(reads: Sequence[Mapping[str, Any]], settings: Settings, today: date) -> list[CardSpec | DraftSpec]:
    """``build`` with what this install knows: who the ToDos are for, and the
    findings an earlier week's card still waits for."""
    from openexecutive.watch.settings import assign_to_notice, assign_to_problem, get_row

    risks = found(reads[0], settings, today)
    if not risks and today.weekday() != 0:
        return []
    planner_problem = assign_to_problem(settings.get("assign_to_planner"), get_row(JOB_ID).configured_by_person_id)
    who, planner = assignee(settings), assignee(settings, "assign_to_planner")
    waiting = on_earlier_card(risks) if risks else set()
    out = build(reads, settings, today, assignee=who, planner=planner, on_card=waiting)
    notices: list[CardSpec | DraftSpec] = []
    # The reviewer can't take a kind's tasks that no setting names a taker
    # for: never silent. The count is what a taker would have got.
    refused = [k for k, got in (("assign_to", who), ("assign_to_planner", planner)) if not got and not settings.get(k)]
    why = reviewer_problem() if refused else ""
    if why:
        probe = build(reads, settings, today, assignee="-", planner="-", on_card=waiting)
        kinds = {"assign_to": SALES_ORDER, "assign_to_planner": WORK_ORDER}
        dropped = {
            k: sum(isinstance(s, DraftSpec) and s.fields.get("reference_type") == kinds[k] for s in probe)
            for k in refused
        }
        if any(dropped.values()):
            notices.append(no_assignee_notice(dropped, why, today))
    # An assignee that can't take the tasks: none of that kind are prepared,
    # and the principal hears why.
    notice = assign_to_notice(JOB, settings, today)
    if notice is not None:
        notices.append(notice)
    if planner_problem and any(r.doctype == WORK_ORDER for r in risks):
        notices.append(CardSpec(
            key=f"assign-to-planner:{JOB_ID}:{week_of(today)}",
            summary="A setting of this job needs a change",
            notes=(PLANNER_LINE,),
            to_principal=True,
        ))
    return [*notices, *out]


def check_fields(operation: str, doctype: str, fields: Mapping[str, Any], name: str = "") -> dict[str, Any] | str:
    """An orders-at-risk card's fields, as they are checked, stored and sent:
    a new ToDo on a Sales Order (for ``assign_to``, else the reviewer) or a
    Work Order (for ``assign_to_planner``, else the reviewer), High or
    Medium, its description exactly the job's template naming that document,
    and exactly ``erpnext_drafts._todo``'s output. Run before each check and
    again at approval."""
    from openexecutive.integrations.erpnext_changes import _DOC_RE
    from openexecutive.integrations.erpnext_drafts import _TODO_FIELDS, _todo

    if operation != "create" or doctype != DOCTYPE or name:
        return "The orders-at-risk job leaves ToDo drafts only."
    if not isinstance(fields, Mapping) or set(fields) != _TODO_FIELDS:
        return "An orders-at-risk card's fields are a ToDo's six, all of them."
    reference_type, reference = fields.get("reference_type"), fields.get("reference_name")
    if (
        reference_type not in (SALES_ORDER, WORK_ORDER) or not isinstance(reference, str)
        or not _DOC_RE.fullmatch(reference)
    ):
        return "An orders-at-risk card's ToDo is on a Sales Order or a Work Order."
    if fields.get("priority") not in ("High", "Medium"):
        return "An orders-at-risk card's priority is High or Medium."
    if not fits_template(fields.get("description"), str(reference_type), reference):
        return "An orders-at-risk card's description is the job's own: Tell <customer> about <order> ..."
    expected = assignee(key="assign_to" if reference_type == SALES_ORDER else "assign_to_planner")
    if not expected or fields.get("allocated_to") != expected:
        return "An orders-at-risk card's ToDo is for the job's assignee for its kind, else its reviewer."
    try:
        out = _todo(dict(fields))
    except ValueError as exc:
        return str(exc)
    if out != dict(fields):
        return "An orders-at-risk card's fields must be as the job built them."
    return out


JOB: WatchJob = WatchJob(
    id=JOB_ID,
    title="Orders at risk",
    # A purchase order's dates changed (Update Items) or its status moved:
    # oe_connector sends Purchase Order status notices, so either wakes the job
    # between its slots. Sales Order, Purchase Receipt and Delivery Note
    # notices join when change notices accept those DocTypes.
    wakes=frozenset({(PURCHASE_ORDER, "status"), (PURCHASE_ORDER, "update_after_submit")}),
    reads=(
        WatchRead("run_report", RISK_SHAPE, _risk, "the orders at risk report"),
        WatchRead("run_report", RECORD_SHAPE, _record, "the suppliers' delivery record"),
    ),
    build=_build,
    # Each weekday, after collections, late deliveries and quote follow-up.
    schedule=time(7, 45),
    weekdays=frozenset(range(5)),
    card_cap_day=5,
    default_settings={
        "company": "", "horizon_days": 21, "assign_to": "", "assign_to_planner": "", "skip_customers": [],
    },
    check_fields=check_fields,
    setting_bounds={"horizon_days": (7, 60)},
    card_noun="tasks",
    value_chars=300,
    once=True,
    # The week in each finding's key ends a refused check's hold.
    periodic_keys=True,
    updates_notice=True,
    subject_pattern=SUBJECTS,
)
