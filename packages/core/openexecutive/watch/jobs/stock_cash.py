"""The stock-cash job: cash tied up in stock, excess, slow, dead and
misplaced, with a transfer card where one warehouse is short of what another
has spare, and a ToDo on open purchase lines that still bring stock already
over cover.

Mondays at 06:45 company time, as its own ERP user, it reads:

1. **oe_connector's Stock Cover report** (``run_report``) for the company,
   as of today, with the job's cover, slow and dead days, findings only,
   every column it reads named (the shared tests/fixtures/erpnext/
   stock_cash_vector.json holds the report's rows and summary). The
   arithmetic is the report's: monthly use, months of cover, days since the
   last movement out, value beyond cover, short and spare, and each row's
   class (dead, then slow, then excess);
2. **the open Purchase Orders still to receive** (``list_records``, two
   reads of one fixed status each, as late deliveries reads them), with each
   line's item, quantity, received quantity, conversion factor and
   warehouse;
3. **the company's draft Material Transfer Stock Entries** with their lines,
   so no second transfer is proposed while one waits.

Its rules are code, unit-tested on fixed data, and no model is called:

- **The notice:** the summary's totals by fieldname (stock value, beyond
  cover, nothing out in the dead and slow days, short where another
  warehouse has spare), up to ``NOTICE_MAX`` rows with a class, largest
  value beyond cover first, and the assumptions.
- **Dead stock's options,** on a card of their own for the principal alone
  (they name the last supplier, its purchase rate and the list price, which
  the job's reviewer may not read): each dead row's options in figures
  (return it, a clearance price, keep it) and who decides, none
  recommended.
- **Misplaced** (``pairs``): a short row and a row of the same item with
  spare in another warehouse, never one tracked by batch or serial. A line's
  quantity is what ERPNext's reorder asks for the target,
  max(reorder_qty, reorder_level - projected), at most the source's spare,
  rounded down. One transfer card per pair of warehouses, up to 20 lines,
  never for an item a draft transfer to that warehouse already holds.
- **Open purchase lines** (``po_lines``): received less than ordered, of an
  item over cover in the line's own warehouse. One ToDo per order, naming
  up to three lines, its text code's template only; Update Items stays the
  person's.

A card goes only to the job's reviewer; transfers first, then ToDos, at most
``card_cap_day`` a day. Each finding is raised once a week (its key carries
the ISO week). Nothing reads Contact, bank or employee fields.
"""
from __future__ import annotations

import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, time
from typing import Any

from openexecutive.watch.registry import (
    CardSpec,
    DraftSpec,
    Prior,
    ReadArguments,
    Settings,
    WatchJob,
    WatchRead,
)

JOB_ID = "stock-cash"
REPORT = "Stock Cover"
TRANSFER = "Stock Entry"
TASK = "ToDo"
ORDER = "Purchase Order"
# Every column the job reads, named in the call: run_report leaves out a
# column no row has a value in unless it is named.
COLUMNS = [
    "item_code", "item_name", "warehouse", "on_hand", "reserved", "projected", "reorder_level", "reorder_qty",
    "valuation_rate", "stock_value", "months_history", "monthly_use", "months_cover", "days_since_out",
    "value_beyond_cover", "short", "spare", "tracked", "class", "last_supplier", "last_purchase_rate",
    "selling_price",
]
COVER_SHAPE: Mapping[str, Any] = {
    "report_name": REPORT,
    "filters": {"company": "$company", "as_of": "$date", "cover_months": "$int", "slow_days": "$int",
                "dead_days": "$int", "findings_only": 1},
    "columns": COLUMNS,
    "limit": "$int",
}
ORDER_FIELDS = [
    "name", "supplier", "status", "items.item_code", "items.qty", "items.received_qty", "items.conversion_factor",
    "items.warehouse",
]
TO_RECEIVE_AND_BILL, TO_RECEIVE = "To Receive and Bill", "To Receive"


def _orders_shape(status: str) -> Mapping[str, Any]:
    return {
        "doctype": ORDER, "fields": ORDER_FIELDS,
        "filters": {"company": "$company", "docstatus": 1, "status": status, "per_received": ["<", 100]},
        "limit": "$int",
    }


ORDERS_SHAPE = _orders_shape(TO_RECEIVE_AND_BILL)
TO_RECEIVE_SHAPE = _orders_shape(TO_RECEIVE)
TRANSFER_FIELDS = ["name", "from_warehouse", "to_warehouse", "items.item_code", "items.t_warehouse"]
TRANSFERS_SHAPE: Mapping[str, Any] = {
    "doctype": TRANSFER, "fields": TRANSFER_FIELDS,
    "filters": {"company": "$company", "docstatus": 0, "purpose": "Material Transfer"},
    "limit": "$int",
}
REPORT_LIMIT = 500
READ_LIMIT = 500
NOTICE_MAX = 10
LINES_MAX = 20
TODO_LINES = 3
DESCRIPTION_MAX = 1000
TEXT_MAX = 140
CLASSES = ("excess", "slow", "dead")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
REMARKS = "Transfer proposed by the stock-cash job: {target} is short of {what}."
TEMPLATE = "Review {order} from {supplier}: it still brings {what}, already over cover. To change it, use Update Items on the order."
_TEMPLATE_RE = re.compile(
    r"Review (?P<order>\S{1,140}) from (?P<supplier>.{1,140}?): it still brings (?P<what>.{1,900}?), "
    r"already over cover\. To change it, use Update Items on the order\."
)
_MORE_RE = re.compile(r"(?P<lines>.+) and (?:1 more line|[1-9]\d{0,3} more lines)")
_PIECE_RE = re.compile(
    r"(?P<qty>\d{1,10}(?:\.\d{1,3})?) (?P<item>.{1,140}?) to (?P<warehouse>.{1,140}?) "
    r"\((?:\d{1,6}\.\d months' cover now, \d{1,6}\.\d with this order|no use in its history)\)"
)
_REMARKS_RE = re.compile(r"Transfer proposed by the stock-cash job: (?P<target>.{1,140}) is short of (?P<what>.{1,140})\.")
NOTES = (
    "Use is what went out to customers, through stock entries and to the company's other warehouses over the "
    "last 12 complete months, a month counted at no more than three typical months, so one large order "
    "doesn't read as steady use. Stock counts, cancellations and returns to suppliers aren't use.",
    "Stock with under 3 months of history isn't judged.",
    "Stock is valued at the ERP's valuation rate.",
    "Items tracked by batch or serial number get no transfer card: move them by hand.",
)
DEAD_LINE = (
    "Each option is in figures, from the ERP's own records, beside the others. Who decides is named on each."
)
CUT_LINE = "Not every row could be read this run, so some stock may be missing; no card comes from a cut read."
ORDERS_CUT_LINE = "Not every open order line could be read this run, so no order tasks were prepared from them."
TRANSFERS_CUT_LINE = "Not every draft transfer could be read this run, so no transfer cards were prepared."
NO_ASSIGNEE = "nobody set (the job's assign_to, else its reviewer)"


# --------------------------------------------------------------------------- #
# Reading the results
# --------------------------------------------------------------------------- #


def _amount(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _name(value: object) -> str:
    return value.strip() if isinstance(value, str) and value.strip() and len(value) <= TEXT_MAX else ""


def _text(value: object) -> str:
    """ERPNext's name as a card, a task or a notice may say it: folded as a
    model reads it (``plain``), then cleaned as a notice cleans it until
    cleaning changes nothing (``late_deliveries.settled``: one line, no links
    or markdown, at most 140); "" when it never settles."""
    from openexecutive.utils.prompt_blocks import plain
    from openexecutive.watch.jobs.late_deliveries import settled

    return settled(plain(value)) if isinstance(value, str) else ""


def _own_clean(text: str) -> bool:
    """Whether ``text`` is already its own clean (``_text``)."""
    return bool(text) and _text(text) == text


def _number(value: float, places: int = 2) -> str:
    text = f"{value:,.{places}f}".rstrip("0").rstrip(".") if places else f"{value:,.0f}"
    return text or "0"


def _qty(value: float) -> str:
    """A quantity as a task names it: no grouping, at most 3 decimals."""
    text = f"{round(value, 3):.3f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _money(value: float, currency: str) -> str:
    return f"{value:,.2f}{f' {currency}' if currency else ''}"


@dataclass(frozen=True)
class Row:
    """One item in one warehouse, as Stock Cover gives it."""

    item: str
    item_name: str
    warehouse: str
    on_hand: float
    reserved: float
    projected: float
    reorder_level: float
    reorder_qty: float
    rate: float
    value: float
    months_history: int
    monthly_use: float
    months_cover: float | None
    days_since_out: int | None
    beyond: float
    short: bool
    spare: float
    tracked: str | None
    klass: str | None
    last_supplier: str
    last_purchase_rate: float | None
    selling_price: float | None


def rows(result: Mapping[str, Any]) -> list[Row]:
    """Read 1's rows; a row not in the report's shape is left out."""
    got = result.get("rows") if isinstance(result, Mapping) else None
    if not isinstance(got, list):
        raise ValueError("no rows")
    out: list[Row] = []
    for raw in got:
        if not isinstance(raw, Mapping):
            continue
        item, warehouse = _name(raw.get("item_code")), _name(raw.get("warehouse"))
        figures = {k: _amount(raw.get(k)) for k in (
            "on_hand", "reserved", "projected", "reorder_level", "reorder_qty", "valuation_rate", "stock_value",
            "monthly_use", "value_beyond_cover", "spare",
        )}
        history = raw.get("months_history")
        klass, tracked, short = raw.get("class"), raw.get("tracked"), raw.get("short")
        days = raw.get("days_since_out")
        if (
            not item or not warehouse or any(v is None for v in figures.values())
            or isinstance(history, bool) or not isinstance(history, int)
            or klass not in (*CLASSES, None) or tracked not in ("batch", "serial", None) or short not in (0, 1)
            or isinstance(short, bool) or (days is not None and (isinstance(days, bool) or not isinstance(days, int)))
        ):
            continue
        cover = _amount(raw.get("months_cover"))
        out.append(Row(
            item=item, item_name=_text(raw.get("item_name")) or item, warehouse=warehouse,
            on_hand=figures["on_hand"] or 0.0, reserved=figures["reserved"] or 0.0,
            projected=figures["projected"] or 0.0, reorder_level=figures["reorder_level"] or 0.0,
            reorder_qty=figures["reorder_qty"] or 0.0, rate=figures["valuation_rate"] or 0.0,
            value=figures["stock_value"] or 0.0, months_history=history, monthly_use=figures["monthly_use"] or 0.0,
            months_cover=cover, days_since_out=days, beyond=figures["value_beyond_cover"] or 0.0,
            short=short == 1, spare=max(figures["spare"] or 0.0, 0.0), tracked=tracked, klass=klass,
            last_supplier=_text(raw.get("last_supplier")), last_purchase_rate=_amount(raw.get("last_purchase_rate")),
            selling_price=_amount(raw.get("selling_price")),
        ))
    return out


def summary(result: Mapping[str, Any]) -> dict[str, float]:
    """The report's totals by fieldname (never a label, which a site may
    translate)."""
    out: dict[str, float] = {}
    for item in result.get("summary") or [] if isinstance(result, Mapping) else []:
        if isinstance(item, Mapping) and isinstance(item.get("fieldname"), str):
            value = _amount(item.get("value"))
            if value is not None:
                out[item["fieldname"]] = value
    return out


def _cut(result: Mapping[str, Any]) -> bool:
    return isinstance(result, Mapping) and result.get("truncated") is True


def _line(row: Mapping[str, Any], field: str) -> Any:
    dotted = f"items.{field}"
    return row[dotted] if dotted in row else row.get(field)


@dataclass(frozen=True)
class OrderLine:
    order: str
    supplier: str
    item: str
    warehouse: str
    # Still to come, in the item's stock unit.
    remaining: float


def po_lines(*results: Mapping[str, Any]) -> list[OrderLine]:
    """Reads 2a and 2b's open lines, received less than ordered, converted
    to the stock unit by each line's own factor."""
    out: list[OrderLine] = []
    for result in results:
        if not result:
            continue
        got = result.get("rows")
        if not isinstance(got, list):
            raise ValueError("no rows")
        for raw in got:
            if not isinstance(raw, Mapping) or raw.get("status") in ("Closed", "On Hold", "Completed"):
                continue
            order, supplier = _name(raw.get("name")), _name(raw.get("supplier"))
            item, warehouse = _name(_line(raw, "item_code")), _name(_line(raw, "warehouse"))
            qty, received = _amount(_line(raw, "qty")), _amount(_line(raw, "received_qty"))
            factor = _amount(_line(raw, "conversion_factor"))
            if not order or not supplier or not item or not warehouse or qty is None or received is None:
                continue
            remaining = round((qty - received) * (factor if factor and factor > 0 else 1.0), 3)
            if remaining > 0:
                out.append(OrderLine(order, supplier, item, warehouse, remaining))
    return out


def waiting_transfers(result: Mapping[str, Any]) -> set[tuple[str, str]]:
    """Read 3: each (item, target warehouse) a draft transfer already holds."""
    if not result:
        return set()
    got = result.get("rows")
    if not isinstance(got, list):
        raise ValueError("no rows")
    out: set[tuple[str, str]] = set()
    for raw in got:
        if not isinstance(raw, Mapping):
            continue
        item = _name(_line(raw, "item_code"))
        target = _name(_line(raw, "t_warehouse")) or _name(raw.get("to_warehouse"))
        if item and target:
            out.add((item, target))
    return out


# --------------------------------------------------------------------------- #
# The rules
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Move:
    item: str
    item_name: str
    qty: float
    source: Row
    target: Row


def transfer_qty(source: Row, target: Row) -> float:
    """What ERPNext's reorder asks for the target, at most the source's
    spare, rounded down to a whole unit."""
    asked = max(target.reorder_qty, target.reorder_level - target.projected)
    return float(math.floor(min(asked, source.spare)))


def pairs(found: Sequence[Row], waiting: Collection[tuple[str, str]] = ()) -> dict[tuple[str, str], list[Move]]:
    """The transfers, by (source, target) warehouse: each short row paired
    with the row of the same item with the most spare in another warehouse;
    never a tracked row, nor an item a draft transfer to that warehouse
    already holds."""
    out: dict[tuple[str, str], list[Move]] = {}
    for target in sorted(found, key=lambda r: (r.item, r.warehouse)):
        if not target.short or target.tracked or (target.item, target.warehouse) in waiting:
            continue
        sources = [
            r for r in found
            if r.item == target.item and r.warehouse != target.warehouse and r.spare > 0 and not r.tracked
        ]
        if not sources:
            continue
        source = max(sources, key=lambda r: (r.spare, [-ord(c) for c in r.warehouse]))
        qty = transfer_qty(source, target)
        if qty < 1:
            continue
        moves = out.setdefault((source.warehouse, target.warehouse), [])
        if len(moves) < LINES_MAX:
            moves.append(Move(target.item, target.item_name, qty, source, target))
    return out


def _cover_after(row: Row | None, remaining: float) -> str:
    if row is None or row.monthly_use <= 0 or row.months_cover is None or row.on_hand < 0:
        return "no use in its history"
    now = row.on_hand / row.monthly_use
    after = (row.on_hand + remaining) / row.monthly_use
    return f"{now:.1f} months' cover now, {after:.1f} with this order"


def todo_text(order: str, supplier: str, lines: Sequence[OrderLine], by: Mapping[tuple[str, str], Row]) -> str:
    """A ToDo's description: code's template around the order's own figures
    and ERPNext's cleaned names."""
    shown = [
        f"{_qty(line.remaining)} {by[(line.item, line.warehouse)].item_name} to {_text(line.warehouse)} "
        f"({_cover_after(by.get((line.item, line.warehouse)), line.remaining)})"
        for line in lines[:TODO_LINES]
    ]
    more = len(lines) - TODO_LINES
    what = "; ".join(shown) + (f" and {more} more line{'s' if more != 1 else ''}" if more > 0 else "")
    text = TEMPLATE.format(order=order, supplier=supplier, what=what)
    return " ".join(_CONTROL.sub(" ", text).split())[:DESCRIPTION_MAX]


def fits_template(text: object, reference: str) -> bool:
    """Whether ``text`` is the job's ToDo template naming the order
    ``reference``: one line, no control characters, at most 1,000, the
    order's name as it is, and the supplier, each item and each warehouse
    their own clean (``_text``: no link or markdown can ride in a name)."""
    from openexecutive.watch.jobs.late_deliveries import nameable

    if not isinstance(text, str) or len(text) > DESCRIPTION_MAX or _CONTROL.search(text):
        return False
    found = _TEMPLATE_RE.fullmatch(text)
    if found is None or found.group("order") != reference or not nameable(reference):
        return False
    if text != " ".join(text.split()) or not _own_clean(found.group("supplier")):
        return False
    what = found.group("what")
    more = _MORE_RE.fullmatch(what)
    pieces = (more.group("lines") if more else what).split("; ")
    if not 1 <= len(pieces) <= TODO_LINES:
        return False
    for piece in pieces:
        line = _PIECE_RE.fullmatch(piece)
        if line is None or not _own_clean(line.group("item")) or not _own_clean(line.group("warehouse")):
            return False
    return True


def options(row: Row, currency: str, who: str) -> tuple[tuple[str, str], ...]:
    """A dead row's options in figures, and who decides, as the row's values
    (cleaned and shown as ERPNext's, since they name the supplier and the
    assignee): no recommendation."""
    out: list[tuple[str, str]] = []
    qty = _number(row.on_hand, 3)
    if row.last_supplier and row.last_purchase_rate is not None:
        out.append((
            "Return it",
            f"up to {_money(row.on_hand * row.last_purchase_rate, currency)} back for {qty}, if "
            f"{row.last_supplier} takes them back; any fee isn't known here",
        ))
    clearance = f"at cost, {_number(row.rate)}: {_money(row.on_hand * row.rate, currency)}"
    if row.selling_price is not None:
        clearance += (
            f"; at the list price, {_number(row.selling_price)}: {_money(row.on_hand * row.selling_price, currency)}"
        )
    out.append(("A clearance price", clearance + ", if it sells"))
    out.append(("Keep it", f"{_money(row.value, currency)} stays in stock value"))
    out.append(("Who decides", who))
    return tuple(out)


def _week(today: date) -> str:
    year, week, _ = today.isocalendar()
    return f"{year}-W{week:02d}"


def _row_card(row: Row, currency: str, dead_days: int, extra: tuple[tuple[str, str], ...] = ()) -> CardSpec:
    days = f"none in {dead_days} days" if row.days_since_out is None else f"{row.days_since_out}"
    cover = "no use" if row.months_cover is None else f"{row.months_cover:.1f}"
    return CardSpec(
        key=f"row:{row.item}@{row.warehouse}",
        summary=f"{row.item_name} in {row.warehouse}",
        values=(
            ("On hand", _number(row.on_hand, 3)),
            ("Value", _money(row.value, currency)),
            ("Beyond cover", _money(row.beyond, currency)),
            ("Months of cover", cover),
            ("Days since it last went out", days),
            ("Class", row.klass or ""),
            *extra,
        ),
    )


def build(
    reads: Sequence[Mapping[str, Any]], settings: Settings, today: date, *,
    assignee: str = "", who: str = NO_ASSIGNEE, on_card: Collection[str] = frozenset(),
) -> list[CardSpec | DraftSpec]:
    """The notice, a transfer card per pair of warehouses and a ToDo per
    order still bringing stock already over cover, figures from the reads
    only. ``assignee``: who the ToDos are for; ``who``: who decides, by name;
    ``on_card``: the finding keys an earlier card still waits for."""
    cover_result, first, second, transfers_result = reads
    company = str(settings["company"])
    currency = str(cover_result.get("currency") or "") if isinstance(cover_result, Mapping) else ""
    if not re.fullmatch(r"[A-Z]{3}", currency):
        currency = ""
    found = rows(cover_result)
    totals = summary(cover_result)
    skip_w = set(settings.get("skip_warehouses") or [])
    skip_i = set(settings.get("skip_items") or [])
    found = [r for r in found if r.warehouse not in skip_w and r.item not in skip_i]
    min_value = float(settings.get("min_value") or 0)
    cover_cut, orders_cut, transfers_cut = _cut(cover_result), _cut(first) or _cut(second), _cut(transfers_result)
    week = _week(today)
    out: list[CardSpec | DraftSpec] = []
    drafts: list[DraftSpec] = []
    by = {(r.item, r.warehouse): r for r in found}
    # Transfers first: a transfer can stand in for a purchase.
    if not cover_cut and not transfers_cut:
        for (source, target), moves in sorted(pairs(found, waiting_transfers(transfers_result)).items()):
            key = f"transfer:{source}>{target}:{week}"
            if key in on_card or not _own_clean(target):
                continue
            what = moves[0].item_name if len(moves) == 1 else f"{len(moves)} items"
            if not _own_clean(what):
                what = "1 item"
            fields = {
                "company": company, "from_warehouse": source, "to_warehouse": target,
                "items": [{"item_code": m.item, "qty": m.qty} for m in moves],
                "remarks": REMARKS.format(target=target, what=what),
            }
            drafts.append(DraftSpec(
                key=key, operation="create", doctype=TRANSFER, fields=fields,
                expect={"company": company, "from_warehouse": source, "to_warehouse": target,
                        "purpose": "Material Transfer"},
                title=f"Move stock from {source} to {target}",
                group=target,
                shown=tuple(
                    (f"{target}: {m.item_name}",
                     f"projected {_number(m.target.projected, 3)} against a reorder level of "
                     f"{_number(m.target.reorder_level, 3)}; {source} has "
                     f"{'no use' if m.source.months_cover is None else f'{m.source.months_cover:.1f} months'} of cover")
                    for m in moves[:LINES_MAX]
                ),
            ))
    if not cover_cut and not orders_cut and assignee:
        lines_by_order: dict[str, list[OrderLine]] = {}
        supplier_of: dict[str, str] = {}
        for line in po_lines(first, second):
            row = by.get((line.item, line.warehouse))
            if row is None or row.beyond < max(min_value, 0.01) or row.klass is None:
                continue
            lines_by_order.setdefault(line.order, []).append(line)
            supplier_of[line.order] = line.supplier
        ranked = sorted(lines_by_order, key=lambda o: (-sum(by[(x.item, x.warehouse)].beyond for x in lines_by_order[o]), o))
        for order in ranked:
            key = f"po:{order}:{week}"
            if key in on_card:
                continue
            lines = sorted(lines_by_order[order], key=lambda x: (-by[(x.item, x.warehouse)].beyond, x.item))
            text = todo_text(order, _text(supplier_of[order]) or "the supplier", lines, by)
            if not fits_template(text, order):
                continue
            drafts.append(DraftSpec(
                key=key, operation="create", doctype=TASK,
                fields={"description": text, "allocated_to": assignee, "priority": "Medium",
                        "date": today.isoformat(), "reference_type": ORDER, "reference_name": order},
                expect={"reference": f"{ORDER} {order}", "description": text},
                title=f"Review {order}: still bringing stock over cover",
                group=supplier_of[order],
            ))
    classed = [r for r in found if r.klass and r.beyond >= min_value]
    classed.sort(key=lambda r: (-r.beyond, r.item, r.warehouse))
    dead_days, slow_days = _int(settings, "dead_days", 365), _int(settings, "slow_days", 90)
    if classed or totals:
        values = [
            (label, _money(totals[key], currency)) for key, label in (
                ("stock_value", "Stock in all"), ("value_beyond_cover", "Beyond cover"),
                ("value_dead", f"Nothing out in {dead_days} days"), ("value_slow", f"Nothing out in {slow_days} days"),
            ) if key in totals
        ]
        if "short_with_spare" in totals:
            values.append(("Short where another warehouse has spare", _number(totals["short_with_spare"], 0)))
        if "rows_too_new" in totals:
            values.append(("Too new to judge", _number(totals["rows_too_new"], 0)))
        notes = [*NOTES]
        if cover_cut:
            notes.append(CUT_LINE)
        if orders_cut:
            notes.append(ORDERS_CUT_LINE)
        if transfers_cut:
            notes.append(TRANSFERS_CUT_LINE)
        out.append(CardSpec(
            key=f"stock:{company}:{week}",
            summary=f"Cash tied up in stock, as of {today.isoformat()}",
            values=tuple(values),
            items=tuple(_row_card(r, currency, dead_days) for r in classed[:NOTICE_MAX]),
            notes=tuple(notes),
            count=len(classed),
        ))
    # Dead stock's options name its last supplier, last purchase rate and
    # list price, read as the job's user: the reviewer may not read those, so
    # they go to the principal alone.
    dead = [r for r in classed if r.klass == "dead"][:NOTICE_MAX]
    if dead:
        out.append(CardSpec(
            key=f"dead:{company}:{week}",
            summary=f"Dead stock: the options in figures, as of {today.isoformat()}",
            items=tuple(_row_card(r, currency, dead_days, options(r, currency, who)) for r in dead),
            notes=(DEAD_LINE,),
            count=len(dead),
            to_principal=True,
        ))
    return [*out, *drafts]


# --------------------------------------------------------------------------- #
# The reads' arguments
# --------------------------------------------------------------------------- #


def _int(settings: Settings, key: str, default: int) -> int:
    value = settings.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _cover_args(settings: Settings, today: date, prior: Prior = ()) -> ReadArguments:
    if not settings["company"]:
        return None
    return {
        "report_name": REPORT,
        "filters": {"company": settings["company"], "as_of": today.isoformat(),
                    "cover_months": _int(settings, "cover_months", 6), "slow_days": _int(settings, "slow_days", 90),
                    "dead_days": _int(settings, "dead_days", 365), "findings_only": 1},
        "columns": list(COLUMNS),
        "limit": REPORT_LIMIT,
    }


def _orders_args(status: str) -> Any:
    def build_args(settings: Settings, today: date, prior: Prior = ()) -> ReadArguments:
        if not settings["company"]:
            return None
        return {
            "doctype": ORDER, "fields": list(ORDER_FIELDS),
            "filters": {"company": settings["company"], "docstatus": 1, "status": status, "per_received": ["<", 100]},
            "limit": READ_LIMIT,
        }

    return build_args


def _transfers_args(settings: Settings, today: date, prior: Prior = ()) -> ReadArguments:
    if not settings["company"]:
        return None
    return {
        "doctype": TRANSFER, "fields": list(TRANSFER_FIELDS),
        "filters": {"company": settings["company"], "docstatus": 0, "purpose": "Material Transfer"},
        "limit": READ_LIMIT,
    }


# --------------------------------------------------------------------------- #
# Who, and the job
# --------------------------------------------------------------------------- #


def assignee(settings: Settings | None = None) -> tuple[str, str]:
    """Who the job's ToDos are for and decides on dead stock: its
    ``assign_to`` (an ERPNext user), else its reviewer; their email and how
    the notice names them. ("", NO_ASSIGNEE) when neither can."""
    from openexecutive.delegation.gmail import normalize_email
    from openexecutive.people.store import get_person
    from openexecutive.watch import registry
    from openexecutive.watch.settings import assign_to_problem, effective_settings, get_row

    job = registry.get(JOB_ID)
    if job is None:
        return "", NO_ASSIGNEE
    row = get_row(JOB_ID)
    given = str((settings if settings is not None else effective_settings(job, row)).get("assign_to") or "")
    if given:
        return ("", NO_ASSIGNEE) if assign_to_problem(given, row.configured_by_person_id) else (given, given)
    reviewer_id = getattr(row, "reviewer_person_id", None)
    if not isinstance(reviewer_id, int) or isinstance(reviewer_id, bool):
        return "", NO_ASSIGNEE
    person = get_person(reviewer_id)
    email = normalize_email(person.email or "") if person is not None else ""
    if "@" not in email:
        return "", NO_ASSIGNEE
    return email, (person.full_name or email) if person is not None else email


def waiting_cards() -> set[str]:
    """The finding keys (without the week) of the job's cards still waiting,
    as this week's keys: no second card beside one from an earlier week."""
    from openexecutive.integrations import erpnext_drafts as drafts
    from openexecutive.memory.decision_ledger import STATUS_EXECUTING, STATUS_PROPOSED

    out: set[str] = set()
    for card in drafts.job_cards(JOB_ID, open_only=False):
        if not (card.status == STATUS_EXECUTING or (card.status == STATUS_PROPOSED and drafts.card_live(card))):
            continue
        fields = drafts._payload(card).get("fields")
        if not isinstance(fields, Mapping):
            continue
        if fields.get("reference_type") == ORDER and isinstance(fields.get("reference_name"), str):
            out.add(f"po:{fields['reference_name']}")
        elif isinstance(fields.get("from_warehouse"), str) and isinstance(fields.get("to_warehouse"), str):
            out.add(f"transfer:{fields['from_warehouse']}>{fields['to_warehouse']}")
    return out


def _job_settings() -> Settings | None:
    """The job's settings as they are now, or None."""
    from openexecutive.watch import registry
    from openexecutive.watch.settings import effective_settings, get_row

    job = registry.get(JOB_ID)
    return effective_settings(job, get_row(JOB_ID)) if job is not None else None


def transfer_refusal(fields: Mapping[str, Any], settings: Settings | None = None) -> str | None:
    """Why a stored transfer isn't one the job would leave now, or None:
    the job's company, no warehouse or item it skips, and its own remarks,
    naming the target and the item (or how many)."""
    if settings is None:
        settings = _job_settings()
    if settings is None:
        return "The stock-cash job isn't listed here."
    if not settings.get("company") or fields.get("company") != settings["company"]:
        return "A stock-cash transfer is for the job's company."
    skipped_w, skipped_i = set(settings.get("skip_warehouses") or []), set(settings.get("skip_items") or [])
    raw_items = fields.get("items")
    items: list[Any] = raw_items if isinstance(raw_items, list) else []
    if {fields.get("from_warehouse"), fields.get("to_warehouse")} & skipped_w or any(
        isinstance(i, Mapping) and i.get("item_code") in skipped_i for i in items
    ):
        return "A stock-cash transfer never moves what the job skips."
    found = _REMARKS_RE.fullmatch(str(fields.get("remarks") or ""))
    if found is None or found.group("target") != fields.get("to_warehouse") or not _own_clean(found.group("target")):
        return "A stock-cash transfer's remarks are the job's own."
    what = found.group("what")
    if len(items) > 1 and what != f"{len(items)} items":
        return "A stock-cash transfer's remarks are the job's own."
    if len(items) == 1 and not _own_clean(what):
        return "A stock-cash transfer's remarks are the job's own."
    return None


def _build(reads: Sequence[Mapping[str, Any]], settings: Settings, today: date) -> list[CardSpec | DraftSpec]:
    from openexecutive.watch.settings import assign_to_notice

    email, who = assignee(settings)
    week = _week(today)
    on_card = {f"{k}:{week}" for k in waiting_cards()}
    out = build(reads, settings, today, assignee=email, who=who, on_card=on_card)
    notice = assign_to_notice(JOB, settings, today)
    return [notice, *out] if notice is not None else out


def check_fields(operation: str, doctype: str, fields: Mapping[str, Any], name: str = "") -> dict[str, Any] | str:
    """A stock-cash card's fields, as they are checked, stored and sent: a
    transfer exactly ``erpnext_drafts._stock_transfer``'s output with the
    job's remarks, or a ToDo on a Purchase Order in the job's template, for
    its assignee now. Run before each check and again at approval."""
    from openexecutive.integrations.erpnext_changes import _DOC_RE
    from openexecutive.integrations.erpnext_drafts import _TODO_FIELDS, _stock_transfer, _todo

    if operation != "create" or name:
        return "The stock-cash job leaves new drafts only."
    if not isinstance(fields, Mapping):
        return "fields must be an object."
    if doctype == TRANSFER:
        try:
            out = _stock_transfer(dict(fields))
        except ValueError as exc:
            return str(exc)
        if out != dict(fields):
            return "A stock-cash transfer's fields must be as the job built them."
        return transfer_refusal(out) or out
    if doctype != TASK:
        return "The stock-cash job leaves transfers and ToDos only."
    if set(fields) != _TODO_FIELDS:
        return "A stock-cash card's fields are a ToDo's six, all of them."
    reference = fields.get("reference_name")
    if fields.get("reference_type") != ORDER or not isinstance(reference, str) or not _DOC_RE.fullmatch(reference):
        return "A stock-cash ToDo is on a Purchase Order."
    if fields.get("priority") != "Medium" or not fits_template(fields.get("description"), reference):
        return "A stock-cash ToDo is the job's own: Review <order> from <supplier>: ..."
    expected, _who = assignee()
    if not expected or fields.get("allocated_to") != expected:
        return "A stock-cash ToDo is for the job's assignee: its assign_to, else its reviewer."
    try:
        todo = _todo(dict(fields))
    except ValueError as exc:
        return str(exc)
    return todo if todo == dict(fields) else "A stock-cash card's fields must be as the job built them."


JOB: WatchJob = WatchJob(
    id=JOB_ID,
    title="Cash tied up in stock",
    reads=(
        WatchRead("run_report", COVER_SHAPE, _cover_args, "the stock cover report"),
        WatchRead("list_records", ORDERS_SHAPE, _orders_args(TO_RECEIVE_AND_BILL),
                  "the open purchase orders to receive and bill"),
        WatchRead("list_records", TO_RECEIVE_SHAPE, _orders_args(TO_RECEIVE), "the open purchase orders to receive"),
        WatchRead("list_records", TRANSFERS_SHAPE, _transfers_args, "the draft stock transfers"),
    ),
    build=_build,
    # Mondays, before collections at 07:00.
    schedule=time(6, 45),
    weekdays=frozenset({0}),
    card_cap_day=6,
    default_settings={
        "company": "", "cover_months": 6, "slow_days": 90, "dead_days": 365, "min_value": 100, "assign_to": "",
        "skip_warehouses": [], "skip_items": [],
    },
    check_fields=check_fields,
    setting_bounds={"cover_months": (1, 24), "slow_days": (30, 365), "dead_days": (90, 400),
                    "min_value": (0, 10_000_000)},
    card_noun="stock cards",
    once=True,
    periodic_keys=True,
)


def listing() -> dict[str, Any]:
    """The job's entry in ``oe_connector_watch_jobs`` as an operator writes
    it: run as its own user, each read exactly as its shape."""
    import json

    return {"as_job_user": True, "reads": [
        {"tool": r.tool, **json.loads(json.dumps(r.shape))} for r in JOB.reads
    ]}
