# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""A mailed bill with no order or receipt, filled from the supplier's last
bills: the job's rule held to
oe_connector's by the shared vector (watch/jobs/invoice_capture.py), the
history read, the card's fields, slice and view, and its approval
(integrations/erpnext_fill.py, integrations/erpnext_drafts.py)."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.integrations import erpnext_drafts as drafts
from openexecutive.integrations import erpnext_fill
from openexecutive.memory.decision_ledger import STATUS_FAILED, get_decision_instance
from openexecutive.watch.jobs import invoice_capture
from openexecutive.watch.registry import WatchJob

from .test_delegation_tools import OWNER, TEAM, db, fresh_turn_state  # noqa: F401
from .test_erpnext_drafts import FakeErpnext, erp, roster  # noqa: F401
from .test_watch_collections import REVIEWER, approvals, signing, team  # noqa: F401
from .test_watch_invoice_capture import (  # noqa: F401
    ACTING,
    COMPANY,
    FINGERPRINT,
    MAKER,
    PI,
    PR,
    RECEIPTS,
    _alerts,
    _approve,
    _draft,
    _job_cards,
    _list,
    _mail,
    _plain,
    _refusal,
    _run,
    alerts_db,
    job_on,
    model,
    pin,
    team_person,
    triage,
)

VECTORS = json.loads(
    (Path(__file__).parent.parent / "fixtures" / "erpnext" / "fill_history_vectors.json").read_text(encoding="utf-8")
)
SUPPLIER = "Kestrel"
NAMES = [f"PINV-{i}" for i in range(1, 7)]
CODING = {"item_code": "UTIL-FIBER", "uom": "Nos", "expense_account": "Utilities - A", "cost_center": "Main - A"}


def _month_back(day: str, months: int) -> str:
    d = date.fromisoformat(day)
    total = d.year * 12 + d.month - 1 - months
    return date(total // 12, total % 12 + 1, min(d.day, 28)).isoformat()


# --------------------------------------------------------------------------- #
# The rule, held to oe_connector's by the shared vector
# --------------------------------------------------------------------------- #


def test_the_constants_are_oe_connectors() -> None:
    assert VECTORS["constants"] == {
        "counted": invoice_capture.HISTORY_BILLS, "at_least": invoice_capture.HISTORY_MIN,
        "max_named": invoice_capture.HISTORY_MAX_NAMED, "named_from": invoice_capture.NAMED_FROM,
        "refused_from": invoice_capture.REFUSED_FROM, "months": invoice_capture.HISTORY_MONTHS,
    }
    assert (erpnext_fill.HISTORY_MIN, erpnext_fill.HISTORY_MAX) == (
        invoice_capture.HISTORY_MIN, invoice_capture.HISTORY_MAX_NAMED)


@pytest.mark.parametrize("case", [c for c in VECTORS["cases"] if not c.get("oe_connector_only")],
                         ids=lambda c: c["case"])
def test_the_rule_decides_each_vector_as_oe_connector_does(case: dict[str, Any]) -> None:
    bills = []
    for i, amount in enumerate(case["amounts"]):
        bill = {
            "name": f"PI-{i}", "posting_date": _month_back("2026-11-15", i), "currency": VECTORS["company_currency"],
            "base_net_total": amount, "taxes_and_charges": None, "total_taxes": 0, "update_stock": False,
            "lines": [dict(VECTORS["line"])], **case.get("bill", {}),
        }
        if i == 0:
            bill.update(case.get("newest_bill", {}))
            bill["lines"][0].update(case.get("newest_line", {}))
        bills.append(bill)
    got = invoice_capture.history_rule(bills, case["pdf"], VECTORS["company_currency"])
    want = case["expect"]
    assert got["ok"] is want["ok"], got
    if not want["ok"]:
        assert got["code"] == want["code"]
        if "field" in want:
            assert got["field"] == want["field"]
        assert got["code"] in invoice_capture.WHY
        return
    assert (got["amount"], got["amount_from"]) == (want["amount"], want["amount_from"])
    against = got["against_usual"]
    assert (against["average"], against["difference_pct"], against["named"]) == (
        want["average"], want["difference_pct"], want["named"])
    assert len(got["counted"]) == want["counted"]


def test_the_cases_only_oe_connector_judges_are_marked() -> None:
    marked = [c["case"] for c in VECTORS["cases"] if c.get("oe_connector_only")]
    assert marked and all("item" in c for c in marked)


# --------------------------------------------------------------------------- #
# The history read
# --------------------------------------------------------------------------- #


def _row(name: str, day: str, net: float = 100.0, *, supplier: str = SUPPLIER, **line: Any) -> dict[str, Any]:
    coding = {**CODING, **{k: v for k, v in line.items() if k in CODING}}
    rest = {k: v for k, v in line.items() if k not in CODING}
    return {
        "name": name, "supplier": supplier, "posting_date": day, "currency": "EUR", "base_net_total": net,
        "taxes_and_charges": rest.pop("taxes_and_charges", None),
        "base_total_taxes_and_charges": rest.pop("taxes", 0.0), "update_stock": rest.pop("update_stock", 0),
        "modified": f"{day} 09:00:00",
        **{f"items.{k}": v for k, v in coding.items()},
        "items.purchase_order": None, "items.po_detail": None, "items.purchase_receipt": None,
        "items.pr_detail": None, "items.is_fixed_asset": 0, **rest,
    }


def _history(rows: list[dict[str, Any]], *, truncated: bool = False) -> dict[str, Any]:
    return {"doctype": PI, "rows": rows, "truncated": truncated, "acting": ACTING}


def _bills(n: int = 6, net: float = 100.0) -> list[dict[str, Any]]:
    return [_row(NAMES[i] if i < 6 else f"PINV-{i + 1}", _month_back("2026-10-20", i), net) for i in range(n)]


def _pdf(**figures: Any) -> invoice_capture.Pdf:
    return invoice_capture.Pdf("R-2611", "2026-11-02", "", figures.get("bill_total"), (), (), "",
                               subtotal=figures.get("subtotal"), tax=figures.get("tax"),
                               bill_total=figures.get("bill_total"))


def test_the_history_read_is_listed_exactly_and_reaches_13_months_back() -> None:
    listing = invoice_capture.listing()
    assert listing["reads"][-1] == {"tool": "list_records", **invoice_capture.HISTORY_SHAPE}
    shape = invoice_capture.HISTORY_SHAPE
    assert shape["filters"]["supplier"] == "$party" and shape["order_by"] == "posting_date desc, name desc"
    # Never a remark, description, term, payment, contact or bank field.
    assert not {f for f in shape["fields"] if any(w in f for w in ("remark", "description", "term", "bank",
                                                                     "contact", "payment"))}
    assert invoice_capture.history_since(date(2026, 12, 1)) == "2025-11-01"
    assert invoice_capture.history_since(date(2026, 3, 31)) == "2025-02-28"
    assert invoice_capture.history_since(date(2028, 3, 31)) == "2027-02-28"


def test_a_bill_comes_as_one_row_a_line_and_is_grouped() -> None:
    rows = [_row("PINV-1", "2026-10-20"), _row("PINV-1", "2026-10-20"), _row("PINV-2", "2026-09-20")]
    read = invoice_capture.history_bills(_history(rows), SUPPLIER)
    assert read is not None
    bills, cut = read
    assert [len(b["lines"]) for b in bills] == [2, 1] and cut is False
    # Bare field names read the same as dotted ones.
    bare = [{k.removeprefix("items."): v for k, v in r.items()} for r in rows]
    again = invoice_capture.history_bills(_history(bare), SUPPLIER)
    assert again is not None and again[0] == bills


@pytest.mark.parametrize("rows", [
    [_row("PINV-1", "2026-10-20", supplier="Other")],                                   # another supplier's
    [_row("PINV-1", "2026-10-20"), _row("PINV-2", "2026-09-20"), _row("PINV-1", "2026-10-20")],  # rows apart
    [_row("PINV-1", "2026-10-20"), _row("PINV-1", "2026-10-21")],                       # one bill, two heads
    [_row("PINV-1", "2026-10-20", net="100")],                                          # a figure as text
    [_row("PINV-1", "2026-10-20", expense_account=["Utilities - A"])],                  # a coding not a name
    [_row("PINV-1", "2026-10-20", update_stock=True)],                                  # a flag not 0 or 1
])
def test_a_history_that_cant_be_read_whole_needs_a_person(rows: list[dict[str, Any]]) -> None:
    assert invoice_capture.history_bills(_history(rows), SUPPLIER) is None
    got = invoice_capture.choose_history(_pdf(bill_total=100.0), _history(rows), SUPPLIER, "EUR")
    assert got[:2] == (None, "history_unread")


def test_a_cut_read_follows_only_a_whole_newest_six() -> None:
    pdf = _pdf(bill_total=100.0)
    # Seven bills listed and cut: the last may have lost lines; six whole remain.
    history, why, _ = invoice_capture.choose_history(pdf, _history(_bills(7), truncated=True), SUPPLIER, "EUR")
    assert history is not None and why == ""
    assert [b["name"] for b in history.bills] == NAMES
    # Six listed and cut: only five are whole, and older ones may be missing.
    assert invoice_capture.choose_history(pdf, _history(_bills(6), truncated=True), SUPPLIER, "EUR")[1] == "history_cut"
    assert invoice_capture.choose_history(pdf, {"unread": True}, SUPPLIER, "EUR")[1] == "history_unread"


def test_a_line_billing_goods_by_its_detail_or_an_asset_is_goods() -> None:
    for extra in ({"items.po_detail": "x"}, {"items.pr_detail": "y"}, {"items.is_fixed_asset": 1}):
        rows = _bills(3)
        rows[0] = {**rows[0], **extra}
        got = invoice_capture.choose_history(_pdf(bill_total=100.0), _history(rows), SUPPLIER, "EUR")
        assert got[:2] == (None, "bills_goods"), extra


def test_the_reasons_say_what_disagrees() -> None:
    rows = _bills(3)
    rows[0] = _row("PINV-1", "2026-10-20", cost_center="Stores - A")
    history, why, field = invoice_capture.choose_history(_pdf(bill_total=100.0), _history(rows), SUPPLIER, "EUR")
    assert (history, why, field) == (None, "bills_disagree", "cost_center")
    assert invoice_capture.why_line(why, field).endswith("disagree on the cost center")


def test_the_pdfs_figures_are_oe_connectors_entries() -> None:
    fields = {
        "invoice_number": {"value": "R-2611", "page": 1, "source": "document"},
        "invoice_date": {"value": "2026-11-02", "page": 1, "source": "document"},
        "totals": [{"label": "total", "value": "130.38", "page": 1}],
        "subtotal": {"value": 123.0, "page": 1, "source": "document"},
        "tax": {"value": 7.38, "page": 1, "source": "document"},
        "bill_total": {"value": 130.38, "page": 1, "source": "document"},
    }
    pdf = invoice_capture.read_pdf({"fields": fields})
    assert (pdf.subtotal, pdf.tax, pdf.bill_total) == (123.0, 7.38, 130.38)
    odd = invoice_capture.read_pdf({"fields": {**fields, "tax": {"value": "7.38"}, "subtotal": 5}})
    assert (odd.subtotal, odd.tax) == (None, None)
    # A negative tax is kept, so the rule refuses it rather than read it as none.
    negative = invoice_capture.read_pdf({"fields": {**fields, "subtotal": {"value": 550.0}, "tax": {"value": -50.0},
                                                    "bill_total": {"value": 500.0}}})
    assert negative.tax == -50.0
    got = invoice_capture.choose_history(negative, _history(_bills(3, net=500.0)), SUPPLIER, "EUR")
    assert got[:2] == (None, "amount_unclear")


# --------------------------------------------------------------------------- #
# The card's fields, slice and view
# --------------------------------------------------------------------------- #

FIELDS = {"history": NAMES, "amount": 123.0, "bill_no": "R-2611", "bill_date": "2026-11-02"}


@pytest.mark.parametrize(("change", "ok"), [
    ({}, True),
    ({"history": NAMES[:2]}, False),
    ({"history": [*NAMES, *(f"X-{i}" for i in range(7))]}, False),
    ({"history": [NAMES[0], NAMES[0], NAMES[1]]}, False),
    ({"amount": 0}, False),
    ({"amount": 12.345}, False),
    ({"amount": True}, False),
    ({"amount": 2_000_000_000}, False),
    ({"amount": float("nan")}, False),
    ({"bill_no": "<b>"}, False),
    ({"bill_date": "2026-11-2"}, False),
    ({"source": {"doctype": PR, "name": "PR-1"}}, False),   # one shape or the other
])
def test_check_fields_takes_only_a_whole_history_fill(change: dict[str, Any], ok: bool) -> None:
    got = invoice_capture.check_fields("fill", PI, {**FIELDS, **change}, "ACC-PINV-1")
    assert isinstance(got, dict) is ok, got


def _summary(name: str = "ACC-PINV-1", **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "operation": "fill", "shape": "history", "doctype": PI, "name": name, "company": "Acme",
        "history": [{"name": n, "posting_date": _month_back("2026-10-20", i), "amount_before_tax": 100.0,
                     "modified": "2026-10-20 09:00:00"} for i, n in enumerate(NAMES)],
        "history_filled_here": 2,
        "supplier": {"name": SUPPLIER, "supplier_name": "Kestrel Fiber & Phone", "tax_id": ""},
        "sender": "billing@kestrel.example", "sender_from": "billing@kestrel.example", "sender_from_reason": "",
        "authserv_id": None, "sender_checked": "dmarc-enforced", "sender_policy": "reject",
        "sender_policy_domain": "kestrel.example", "contacts": [], "attachment": None,
        "currency": "EUR", "credit_to": "Creditors - A",
        "line": {**CODING, "item_name": "Fiber", "qty": 1, "rate": 123.0},
        "amount": {"value": 123.0, "from": "subtotal", "page": 1},
        "bill_tax": 7.38, "bill_total": 130.38, "usual_tax_template": "Sales Tax 6% - A",
        "tax": "not filled: you set it",
        "against_usual": {"average": 100.0, "bills": 6, "from": "2026-05-20", "to": "2026-10-20",
                          "difference_pct": 23, "named": True},
        "totals": {"net_total": 123.0, "grand_total": 123.0},
        "bill_no": "R-2611", "bill_date": "2026-11-02", "bill_no_collides": None, "creators": [MAKER],
        "assigned_to": [REVIEWER], "can_write": True, "draft_modified": "2026-11-02 08:00",
    }
    out.update(extra)
    return out


EXPECT = {"company": "Acme", "supplier": SUPPLIER, "sender_from": "billing@kestrel.example",
          "company_currency": "EUR", "pdf_total": 130.38, "history": NAMES, "coding": CODING,
          "amount_from": "subtotal", "usual_tax_template": "Sales Tax 6% - A"}


def _checked(summary: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "operation": "fill", "doctype": PI, "name": summary["name"], "summary": summary,
            "fingerprint": FINGERPRINT}


def test_the_slice_keeps_what_approval_checks_and_reads_back() -> None:
    kept = erpnext_fill.slice_of(_summary())
    assert kept is not None and kept["shape"] == "history" and kept["history"] == NAMES
    assert kept["coding"] == CODING and (kept["amount"], kept["bill_total"]) == (123.0, 130.38)
    assert erpnext_fill.slice_of_stored(json.loads(json.dumps(kept))) == kept
    assert erpnext_fill.slice_of_stored({**kept, "extra": 1}) is None
    assert erpnext_fill.slice_of_stored({**kept, "amount": "123"}) is None
    # The day's cap counts the bill's total, tax included.
    assert erpnext_fill.capped(kept) == 130.38
    assert erpnext_fill.card_amount(_checked(_summary())) == 130.38


@pytest.mark.parametrize("change", [
    {"tax": "set"},
    {"history": []},
    {"line": {**CODING, "qty": 1, "rate": 120.0}},                 # the line isn't the amount
    {"line": {**CODING, "qty": 2, "rate": 123.0}},
    {"amount": {"value": 123.0, "from": "the PDF"}},
    {"history_filled_here": 9},
    {"usual_tax_template": ["x"]},
    {"against_usual": {"average": 100.0, "bills": 6, "difference_pct": 23.4, "named": True}},
    {"bill_total": None},
])
def test_a_history_check_that_cant_be_read_whole_leaves_no_card(change: dict[str, Any]) -> None:
    assert erpnext_fill.slice_of(_summary(**change)) is None
    assert erpnext_fill.echo_refusal("ACC-PINV-1", FIELDS, _checked(_summary(**change)), EXPECT, REVIEWER) == (
        "check_mismatch")


@pytest.mark.parametrize(("change", "fields", "expect", "code"), [
    ({}, {}, {}, None),
    ({"totals": {"net_total": 123.0, "grand_total": 130.38}}, {}, {}, "check_fill_tax"),
    ({"totals": {"net_total": 120.0, "grand_total": 120.0}}, {}, {}, "check_fill_total"),
    ({}, {"amount": 120.0}, {}, "check_mismatch"),
    ({}, {"history": list(reversed(NAMES))}, {}, "check_mismatch"),
    ({}, {}, {"coding": {**CODING, "cost_center": "Stores - A"}}, "check_mismatch"),
    ({}, {}, {"amount_from": "total"}, "check_mismatch"),
    ({}, {}, {"usual_tax_template": None}, "check_mismatch"),
    ({}, {}, {"pdf_total": 130.0}, "check_fill_total"),
    ({"bill_total": 0.01}, {}, {"pdf_total": 0.01}, "check_fill_total"),
    ({"bill_tax": -1.0}, {}, {}, "check_fill_total"),
    ({}, {}, {"company_currency": "USD"}, "check_fill_currency"),
    ({"assigned_to": ["someone@co.example"]}, {}, {}, "check_fill_assignee"),
    ({"creators": [REVIEWER]}, {}, {}, "check_fill_sod"),
    ({"bill_no_collides": "PINV-0"}, {}, {}, "check_fill_collides"),
    ({"sender_policy": "none"}, {}, {}, "check_fill_sender"),
])
def test_what_erpnext_reads_back_must_be_the_whole_history_fill(
    change: dict[str, Any], fields: dict[str, Any], expect: dict[str, Any], code: str | None,
) -> None:
    got = erpnext_fill.echo_refusal(
        "ACC-PINV-1", {**FIELDS, **fields}, _checked(_summary(**change)), {**EXPECT, **expect}, REVIEWER)
    assert got == code


def test_a_source_fill_never_passes_as_a_history_one() -> None:
    kept = erpnext_fill.slice_of(_summary())
    assert kept is not None
    assert erpnext_fill.slice_refusal(kept, {"source": {"doctype": PR, "name": "PR-1"}, "lower": [],
                                             "bill_no": "R-2611", "bill_date": "2026-11-02"}) == "check_mismatch"


def test_the_card_labels_each_value_with_its_source_and_leaves_the_tax() -> None:
    view = erpnext_fill.card_view(_summary())
    labels = {f["label"]: f["value"] for f in view["fields"]}
    usual = "as on the last 6 bills from Kestrel Fiber & Phone"
    assert labels[f"Expense account ({usual})"] == "Utilities - A"
    assert labels[f"Cost center ({usual})"] == "Main - A"
    assert labels[f"Item and unit ({usual})"] == "UTIL-FIBER (Nos)"
    assert labels["The line's amount (the bill's subtotal, PDF, page 1)"] == "123.00 EUR"
    assert labels["Tax"] == (
        "Not filled: you set it. The bill shows 7.38 EUR of tax. The last 6 bills used 'Sales Tax 6% - A'.")
    assert labels["Against the usual"] == "23% above the average of the last 6 bills, 100.00 EUR, May–Oct 2026"
    assert labels["Of these, filled from here before"] == "2 of 6, each then submitted by a person"
    assert labels["The bill's total (from the bill's PDF, tax included)"] == "130.38 EUR"
    assert view["lines"] == [{"row": "1", "item": "UTIL-FIBER", "qty": "1", "rate": "123.00 EUR",
                              "amount": "123.00 EUR"}]
    assert any("for you or your accountant" in n for n in view["notes"])
    # No item: the unit alone; under 10% off: no line on the usual.
    plain = erpnext_fill.card_view(_summary(
        line={**CODING, "item_code": None, "item_name": "Kestrel R-2611", "qty": 1, "rate": 123.0},
        against_usual={"average": 120.0, "bills": 6, "from": "2026-05-20", "to": "2026-10-20",
                       "difference_pct": 3, "named": False},
        bill_tax=None, usual_tax_template=None))
    shown = {f["label"]: f["value"] for f in plain["fields"]}
    assert shown[f"Item and unit ({usual})"] == "no item (Nos)" and "Against the usual" not in shown
    assert shown["Tax"] == "Not filled: you set it. The bill shows no tax. The last 6 bills used no tax template."
    assert plain["lines"][0]["item"] == "Kestrel R-2611"


@pytest.mark.parametrize(("pct", "said"), [
    (-12, "12% below the average of the last 6 bills, 100.00 EUR, May–Oct 2026"),
    (200, "200% above the average of the last 6 bills, 100.00 EUR, May–Oct 2026"),
])
def test_the_usual_is_said_with_its_arithmetic(pct: int, said: str) -> None:
    against = {"average": 100.0, "bills": 6, "from": "2026-05-20", "to": "2026-10-20", "difference_pct": pct,
               "named": True}
    assert erpnext_fill.against_usual(against, "EUR") == said
    assert erpnext_fill.month_span("2025-12-01", "2026-05-01") == "Dec 2025–May 2026"
    assert erpnext_fill.month_span("2026-05-01", "2026-05-30") == "May 2026"


# --------------------------------------------------------------------------- #
# A run, and approval
# --------------------------------------------------------------------------- #


def _pdf_reply(name: str, **figures: Any) -> str:
    fields: dict[str, Any] = {
        "invoice_number": {"value": "R-2611", "page": 1, "source": "document"},
        "invoice_date": {"value": "2026-11-02", "page": 1, "source": "document"},
        "totals": [{"label": "total", "value": "130.38", "page": 1}],
        "currencies": [], "purchase_order_references": [],
        **{k: {"value": v, "page": 1, "source": "document"} for k, v in figures.items()},
    }
    return json.dumps({"doctype": PI, "name": name, "file": {"file": "F-1"}, "text": [], "tables": [],
                       "fields": fields, "no_text": False, "truncated": False, "notes": [], "acting": ACTING})


def _reads(erp: FakeErpnext, *, history: Any = None, figures: Any = None) -> None:
    erp.replies.append(_mail([_draft("ACC-PINV-1", SUPPLIER, sender_from="billing@kestrel.example",
                                     sender_policy_domain="kestrel.example")]))
    erp.replies.append(_pdf_reply("ACC-PINV-1", **(figures or {"subtotal": 123.0, "tax": 7.38, "bill_total": 130.38})))
    erp.replies.extend([_list([], "Purchase Order"), _list(RECEIPTS, PR), _list(COMPANY, "Company")])
    if history is not None:
        erp.replies.append(json.dumps(history))


@pytest.fixture
def history_on(job_on: WatchJob, monkeypatch: pytest.MonkeyPatch) -> WatchJob:
    monkeypatch.setenv("ERPNEXT_INVOICE_FILL_HISTORY", "true")
    return job_on


@pytest.fixture
def card(history_on: WatchJob, erp: FakeErpnext, triage: list[Any]) -> Any:
    taxed = [_row(NAMES[i], _month_back("2026-10-20", i), taxes_and_charges="Sales Tax 6% - A", taxes=6.0)
             for i in range(6)]
    _reads(erp, history=_history(taxed))
    erp.replies.append(json.dumps(_checked(_summary())))
    outcome = _run(history_on)
    assert outcome.draft_cards == 1, outcome
    [made] = _job_cards()
    return made


def test_a_run_reads_the_suppliers_last_bills_and_leaves_a_card(
    card: Any, erp: FakeErpnext, team: SimpleNamespace,
) -> None:
    tools = [name for name, _sent in erp.calls]
    assert tools == ["erpnext__mail_invoices_to_fill", "erpnext__read_attachment"] + [
        "erpnext__list_records"] * 4 + ["erpnext__draft_check"]
    asked = _plain(erp.calls[5][1])
    assert asked == {
        "doctype": PI, "fields": invoice_capture.HISTORY_FIELDS,
        "filters": {"company": "Acme", "supplier": SUPPLIER, "docstatus": 1, "is_return": 0,
                    "posting_date": [">=", invoice_capture.history_since(erpnext_fill.company_today())]},
        "order_by": "posting_date desc, name desc", "limit": invoice_capture.HISTORY_LIMIT,
    }
    assert _plain(erp.calls[6][1]) == {"operation": "fill", "doctype": PI, "name": "ACC-PINV-1", "fields": FIELDS}
    payload = drafts._payload(card)
    assert payload["slice"]["shape"] == "history" and payload["slice"]["bill_total"] == 130.38
    shown = next(c for c in drafts.cards(team_person(team.cara)) if "ACC-PINV-1" in c.why)
    assert shown.why.startswith("Fill ACC-PINV-1 from Kestrel's last 6 bills")
    labels = {f["label"]: f["value"] for f in shown.fields}
    assert labels["On the supplier's PDF: tax"] == "7.38 EUR"
    assert labels["Tax"].startswith("Not filled: you set it.")


def test_approving_a_history_fill_sends_exactly_its_arguments(
    card: Any, erp: FakeErpnext, approvals: None,
) -> None:
    erp.replies.append(json.dumps({"ok": True, "operation": "fill", "doctype": PI, "name": "ACC-PINV-1",
                                   "already_done": False, "row_hash": "a" * 64, "chain_index": 9}))
    made = _approve(card)
    assert made["name"] == "ACC-PINV-1"
    tool, sent = erp.calls[-1]
    assert tool == "erpnext__draft_fill_purchase_invoice"
    assert _plain(sent) == {
        "name": "ACC-PINV-1", **FIELDS, "idempotency_key": card.idempotency_key,
        "asked_by": "job:invoice-capture", "configured_by": OWNER, "expected_fingerprint": FINGERPRINT,
    }


def test_a_history_fill_approved_after_its_switch_went_off_is_refused(
    card: Any, erp: FakeErpnext, approvals: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ERPNEXT_INVOICE_FILL_HISTORY", "false")
    assert _refusal(card).code == "fill_off"
    assert not any(t == "erpnext__draft_fill_purchase_invoice" for t, _s in erp.calls)


# oe_connector's history fill refusals, as its fill_history.py words them at
# dynocortex/oe_connector#674's head (badd0dfb), filled with sample values.
HISTORY_REFUSALS = (
    ("Fills from a supplier's last bills are off on this site (oe_connector_fill_history).", "history_off_erp"),
    ("draft_fill_purchase_invoice fills from a Purchase Order or a Purchase Receipt only: "
     "{source, lower, bill_no, bill_date}.", "history_not_offered"),
    ("the account the supplier's last bills used, Utilities - A, is no longer an enabled, unfrozen Expense "
     "account of Acme: a person fills this invoice.", "coding_gone"),
    ("ERPNext's own rules would set a tax on this bill when saved (taxes_and_charges), and the tax is a "
     "person's to set: a person fills this invoice.", "tax_would_be_set"),
    ("ERPNext set a tax on the saved draft (taxes); the tax is a person's to set. Nothing was filled.",
     "tax_would_be_set"),
    ("Purchase Invoice ACC-PINV-1 already carries a tax: a person fills it.", "already_taxed"),
    ("the bill's total, 130.38, is above this site's cap for a draft Purchase Invoice (100.00): a person "
     "fills it.", "over_site_cap"),
    ("the bill's own invoice number isn't R-2611. Nothing is filled.", "pdf_changed"),
    ("the supplier's last bills disagree on cost_center: there's no single coding to copy. Nothing is filled.",
     "history_no_longer_fits"),
    ("the bill's subtotal is 120.00, not 123.00. Nothing is filled.", "history_no_longer_fits"),
)


@pytest.mark.parametrize(("said", "code"), HISTORY_REFUSALS)
def test_a_history_fills_final_refusals_close_the_card(
    card: Any, erp: FakeErpnext, approvals: None, said: str, code: str,
) -> None:
    assert erpnext_fill.final_refusal(said) is not None
    erp.replies.append(json.dumps({"error": said}))
    refused = _refusal(card)
    assert (refused.status, refused.code) == (409, code)
    closed = get_decision_instance(card.id)
    assert closed is not None and closed.status == STATUS_FAILED


def test_a_bill_the_history_doesnt_fit_is_one_a_person_fills(
    history_on: WatchJob, erp: FakeErpnext, triage: list[Any],
) -> None:
    rows = _bills(6)
    rows[0] = _row(NAMES[0], "2026-10-20", cost_center="Stores - A")
    _reads(erp, history=_history(rows))
    outcome = _run(history_on)
    assert outcome.draft_cards == 0
    assert not any(t == "erpnext__draft_check" for t, _s in erp.calls)
    bodies = " ".join(a.body for a in _alerts())
    assert "disagree on the cost center" in bodies and invoice_capture.PERSON_LINE_HISTORY in bodies


def test_a_stored_slice_with_a_bill_total_below_its_amount_is_refused() -> None:
    kept = erpnext_fill.slice_of(_summary())
    assert kept is not None
    for odd in ({"bill_total": 0.01}, {"bill_total": -5.0}, {"bill_tax": -1.0}):
        stored = erpnext_fill.slice_of_stored({**kept, **odd})
        assert stored is not None and erpnext_fill.slice_refusal(stored, FIELDS) == "check_fill_total", odd


@pytest.mark.parametrize("off", ["ERPNEXT_INVOICE_FILL", "ERPNEXT_INVOICE_FILL_HISTORY"])
def test_either_switch_off_reads_no_history(
    history_on: WatchJob, erp: FakeErpnext, triage: list[Any], monkeypatch: pytest.MonkeyPatch, off: str,
) -> None:
    monkeypatch.setenv(off, "false")
    _reads(erp)
    _run(history_on)
    assert [t for t, _s in erp.calls].count("erpnext__list_records") == 3


def test_the_switch_off_reads_no_history(job_on: WatchJob, erp: FakeErpnext, triage: list[Any]) -> None:
    _reads(erp)
    outcome = _run(job_on)
    assert outcome.draft_cards == 0
    assert [t for t, _s in erp.calls].count("erpnext__list_records") == 3
    bodies = " ".join(a.body for a in _alerts())
    assert invoice_capture.WHY["no_receipt"] in bodies and invoice_capture.PERSON_LINE in bodies


def test_a_refused_history_read_is_that_bills_alone(
    history_on: WatchJob, erp: FakeErpnext, triage: list[Any],
) -> None:
    _reads(erp, history={"error": "Not permitted"})
    outcome = _run(history_on)
    assert outcome.status == "done" and outcome.draft_cards == 0
    assert invoice_capture.WHY["history_unread"] in " ".join(a.body for a in _alerts())


def test_the_history_fill_is_pinned_at_oe_connectors_definition() -> None:
    from openexecutive.orchestrator import erpnext_tool_pin as pin

    assert pin.TOOL_DIGESTS["draft_fill_purchase_invoice"] == (
        "cf8f9f10e1c780e1a13f7672f21aab1b671f22ea3842200e34ff1b6ddc2544c5"
    )
    assert pin.TOOL_DIGESTS["draft_check"] == "ce9e6a8bf930742f1b08a5fbb6d671310361554ae6f2fa5515f22bba76f7a5bd"
    assert pin.tools_digest(pin.TOOL_DIGESTS) == pin.TOOLS_DIGEST == (
        "5fb37092cf7b136a6bdc477bf40de5b31f359b8522ba934fa7ddf4fbcea3fe02"
    )
