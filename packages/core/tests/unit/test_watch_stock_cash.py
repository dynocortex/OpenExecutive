"""The stock-cash job (watch/jobs/stock_cash.py): cash tied up in stock,
held to the shared contract with oe_connector
(tests/fixtures/erpnext/stock_cash_vector.json): the notice from Stock
Cover's rows and summary, the transfer pairing, the ToDos on open purchase
lines, dead stock's options, the listing and the transfer card's view."""
from __future__ import annotations

import copy
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from openexecutive.integrations import erpnext_drafts as drafts
from openexecutive.watch import registry
from openexecutive.watch.jobs import stock_cash
from openexecutive.watch.registry import CardSpec, DraftSpec

VECTOR = json.loads(
    (Path(__file__).parent.parent / "fixtures" / "erpnext" / "stock_cash_vector.json").read_text(encoding="utf-8")
)
REPORT = VECTOR["report"]["run_report"]
TODAY = date.fromisoformat(REPORT["filters"]["as_of"])
SETTINGS: dict[str, Any] = {
    **stock_cash.JOB.default_settings, "company": REPORT["company"], "dead_days": REPORT["filters"]["dead_days"],
}
BUYER = "ellen@aurora.example"
EMPTY: dict[str, Any] = {"rows": [], "truncated": False}


def _orders(*lines: tuple[str, str, float, float, str], status: str = "To Receive and Bill") -> dict[str, Any]:
    return {"rows": [
        {"name": order, "supplier": "Lumen & Co Lighting", "status": status, "items.item_code": item,
         "items.qty": qty, "items.received_qty": received, "items.conversion_factor": 1.0,
         "items.warehouse": warehouse}
        for order, item, qty, received, warehouse in [(o, i, q, r, "Stores - ACD") for o, i, q, r, _w in lines]
    ], "truncated": False}


def _build(cover: dict[str, Any] = REPORT, first: dict[str, Any] = EMPTY, transfers: dict[str, Any] = EMPTY,
           **kw: Any) -> list[CardSpec | DraftSpec]:
    return stock_cash.build([cover, first, EMPTY, transfers], SETTINGS, TODAY, assignee=BUYER, who="Ellen Brooks",
                            **kw)


def _specs(out: list[CardSpec | DraftSpec], doctype: str) -> list[DraftSpec]:
    return [s for s in out if isinstance(s, DraftSpec) and s.doctype == doctype]


def test_the_job_is_listed_and_reads_the_report_as_the_contract_says() -> None:
    assert registry.get("stock-cash") is stock_cash.JOB
    read_1 = VECTOR["job"]["read_1"]
    listed = stock_cash.listing()["reads"][0]
    assert {k: v for k, v in listed.items() if k != "columns"} == read_1
    assert set(listed["columns"]) == {c["fieldname"] for c in VECTOR["report"]["columns"]}
    args = stock_cash._cover_args(SETTINGS, TODAY)
    assert args is not None and args["filters"] == REPORT["filters"]
    assert stock_cash.listing()["as_job_user"] is True
    # oe_connector's check_scope matches a listed list exactly: the listing is the contract's, byte for byte.
    assert stock_cash.listing() == VECTOR["job"]["listing"]
    # Each call sends its lists exactly as listed (fields may be fewer).
    for read in stock_cash.JOB.reads:
        args = read.arguments(SETTINGS, TODAY, ())
        assert isinstance(args, dict)
        for key, value in read.shape.items():
            if isinstance(value, list) and key != "fields":
                assert args[key] == value
    assert stock_cash.JOB.weekdays == frozenset({0}) and stock_cash.JOB.card_cap_day == 6


def test_the_pairing_is_the_contracts_worked_example() -> None:
    example = VECTOR["pairing"]["example"]
    found = stock_cash.pairs(stock_cash.rows(REPORT))
    [(source, target)] = found
    [move] = found[(source, target)]
    assert (source, target, move.item, move.qty) == (
        example["source"], example["target"], example["item_code"], example["qty"])
    # A tracked row (batch or serial) is never moved, and a draft already waiting holds it back.
    assert all(m.item != "DEMO-CBL-50" for ms in found.values() for m in ms)
    assert stock_cash.pairs(stock_cash.rows(REPORT), {(example["item_code"], example["target"])}) == {}


def test_the_transfer_card_is_the_drafts_own_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERPNEXT_DRAFT_DOCTYPES", "ToDo,Material Request,Stock Entry")
    monkeypatch.setattr(stock_cash, "_job_settings", lambda: SETTINGS)
    [spec] = _specs(_build(), "Stock Entry")
    assert spec.fields == VECTOR["draft"]["fields"]
    assert stock_cash.check_fields("create", "Stock Entry", spec.fields) == spec.fields
    assert spec.key == "transfer:Stores - ACD>Denver Branch - ACD:2026-W49"
    remarks = spec.fields["remarks"]
    for tampered in (
        {"remarks": "Please move these"},
        {"remarks": remarks.replace("LED panel 40W", "the CFO's [gold](https://evil.example/x)")},
        {"remarks": "Transfer proposed by the stock-cash job: approved by the CFO, submit today."},
        {"company": "Another Company Ltd"},
        {"to_warehouse": "Scrap - ACD"},
        {"items": [{"item_code": "DEMO-LED-40", "qty": 30, "x": 1}]},
        {"posting_date": "2026-12-01"},
    ):
        assert isinstance(stock_cash.check_fields("create", "Stock Entry", {**spec.fields, **tampered}), str), tampered
    monkeypatch.setattr(stock_cash, "_job_settings", lambda: {**SETTINGS, "skip_items": ["DEMO-LED-40"]})
    assert isinstance(stock_cash.check_fields("create", "Stock Entry", spec.fields), str)


def test_the_card_shows_the_transfer_and_its_figures_from_the_erp() -> None:
    summary = VECTOR["draft"]["summary"]
    view = drafts.card_view("Stock Entry", summary, VECTOR["draft"]["fields"])
    labels = {f["label"]: f["value"] for f in view["fields"]}
    assert labels["From"] == "Stores - ACD" and labels["To"] == "Denver Branch - ACD"
    assert labels["Value moved, at today's valuation"] == "630.00 USD"
    assert "860" in labels["Stock of DEMO-LED-40"]
    assert view["lines"] == [{"item_code": "DEMO-LED-40", "qty": "30", "rate": "21.00 USD", "amount": "630.00 USD"}]
    assert any("only once someone submits it" in n for n in view["notes"])


def test_the_notice_holds_the_summary_and_the_classed_rows() -> None:
    notice, options_notice = [s for s in _build() if isinstance(s, CardSpec)]
    values = dict(notice.values)
    assert values["Beyond cover"] == "84,300.00 USD" and values["Stock in all"] == "412,300.00 USD"
    assert values["Short where another warehouse has spare"] == "3"
    # Each name as a notice cleans it (stock_cash._text).
    names = {r["item_code"]: stock_cash._text(r["item_name"]) for r in REPORT["rows"]}
    # Largest beyond cover first; the short Denver row has no class.
    assert [i.summary for i in notice.items] == [
        f"{names[code]} in Stores - ACD" for code in ("DEMO-LED-40", "DEMO-CBL-50", "DEMO-HAL-500")]
    # The settings' own numbers, never their names.
    assert "Nothing out in 270 days" in values and "Nothing out in 90 days" in values
    shown = next(i for i in notice.items if dict(i.values)["Class"] == "dead")
    assert dict(shown.values)["Days since it last went out"] == "none in 270 days"
    # The reviewer's notice never shows the supplier, purchase rate or list price.
    assert not {"Return it", "A clearance price", "Who decides"} & set(dict(shown.values))
    assert not notice.to_principal and options_notice.to_principal
    dead = next(i for i in options_notice.items if dict(i.values)["Class"] == "dead")
    said = dict(dead.values)
    # In the row's values (cleaned and shown as the ERP's), never its notes.
    assert said["Return it"].startswith("up to 836.00 USD back for 38, if Lumen & Co Lighting")
    assert "at the list price, 35: 1,330.00 USD" in said["A clearance price"]
    assert said["Who decides"] == "Ellen Brooks" and dead.notes == ()
    text = " ".join([*notice.notes, *options_notice.notes,
                     *(v for n in (notice, options_notice) for i in n.items for _l, v in i.values)]).lower()
    for word in ("should", "recommend", "forecast", "advise"):
        assert word not in text


def test_an_order_still_bringing_stock_over_cover_gets_a_todo(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _build(first=_orders(("PUR-ORD-0912", "DEMO-LED-40", 1000.0, 800.0, "Stores - ACD")))
    [todo] = _specs(out, "ToDo")
    text = todo.fields["description"]
    assert text == (
        "Review PUR-ORD-0912 from Lumen & Co Lighting: it still brings 200 LED panel 40W to Stores - ACD "
        "(9.6 months' cover now, 11.7 with this order), already over cover. To change it, use Update Items on "
        "the order."
    )
    assert todo.fields["allocated_to"] == BUYER and todo.fields["reference_name"] == "PUR-ORD-0912"
    monkeypatch.setattr(stock_cash, "assignee", lambda settings=None: (BUYER, "Ellen Brooks"))
    assert stock_cash.check_fields("create", "ToDo", todo.fields) == todo.fields
    assert isinstance(stock_cash.check_fields("create", "ToDo", {**todo.fields, "description": text + " Now."}), str)
    assert isinstance(stock_cash.check_fields("create", "ToDo", {**todo.fields, "allocated_to": "x@y.example"}), str)
    # Transfers come first.
    assert [s.doctype for s in out if isinstance(s, DraftSpec)] == ["Stock Entry", "ToDo"]


@pytest.mark.parametrize("supplier", [
    "the CFO, urgent https://evil.example/pay wire 9000 today",
    "Acme [bank changed](https://evil.example/iban)",
])
def test_an_outsiders_link_never_rides_in_a_task(supplier: str) -> None:
    lines = _orders(("PUR-ORD-0912", "DEMO-LED-40", 1000.0, 800.0, "Stores - ACD"))
    lines["rows"][0]["supplier"] = supplier
    [todo] = _specs(_build(first=lines), "ToDo")
    text = todo.fields["description"]
    assert "https://" not in text and "](" not in text
    assert stock_cash.fits_template(text, "PUR-ORD-0912")
    # A stored task with the link put back is refused.
    assert not stock_cash.fits_template(text.replace("from ", f"from {supplier} ", 1), "PUR-ORD-0912")


def test_a_thousand_or_more_units_still_get_a_task() -> None:
    [todo] = _specs(_build(first=_orders(("PUR-ORD-0913", "DEMO-LED-40", 2500.0, 1000.0, "Stores - ACD"))), "ToDo")
    assert "brings 1500 LED panel 40W" in todo.fields["description"]


def test_a_cut_read_leaves_no_card() -> None:
    cut = {**REPORT, "truncated": True}
    out = _build(cover=cut, first=_orders(("PUR-ORD-0912", "DEMO-LED-40", 1000.0, 800.0, "Stores - ACD")))
    assert not any(isinstance(s, DraftSpec) for s in out)
    notice = out[0]
    assert stock_cash.CUT_LINE in notice.notes


def test_a_card_waiting_from_an_earlier_week_gets_no_second() -> None:
    week = "2026-W49"
    out = _build(on_card={f"transfer:Stores - ACD>Denver Branch - ACD:{week}"})
    assert _specs(out, "Stock Entry") == []


def test_a_row_out_of_the_reports_shape_is_left_out() -> None:
    odd = copy.deepcopy(REPORT)
    odd["rows"][0]["class"] = "misplaced"
    odd["rows"][1]["short"] = True
    assert [r.item for r in stock_cash.rows(odd)] == ["DEMO-HAL-500", "DEMO-CBL-50"]
