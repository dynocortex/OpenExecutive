"""Check 3 of the answer check (oe_connector's docs/answer-check-plan.md,
section 4; PR (c)): a headline figure added up from a list read is held to its
standard report. Made-up companies and amounts."""
from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from openexecutive.orchestrator import answer_check, answer_review, figure_confirm, mcp_gateway
from openexecutive.orchestrator.answer_review import Review
from openexecutive.orchestrator.figure_check import ErpnextResult
from openexecutive.orchestrator.figure_confirm import MAX_CONFIRMS, quick_totals, report_total

TODAY = date(2026, 11, 5)
MEASURES = [
    {"measure": "revenue", "report": "Profit and Loss Statement",
     "quick": [{"doctype": "Sales Invoice", "fields": ["base_net_total", "grand_total"]}]},
    {"measure": "receivables_outstanding", "report": "Accounts Receivable Summary",
     "quick": [{"doctype": "Sales Invoice", "fields": ["outstanding_amount"]}]},
    {"measure": "cash_and_bank", "report": "General Ledger",
     "quick": [{"doctype": "GL Entry", "fields": ["debit", "credit"], "account_type": ["Bank", "Cash"]}]},
]
COMPANY = "Example Trading Co"


def _read(arguments: dict[str, Any], rows: list[dict[str, Any]], filters: list[list[Any]], **extra: Any) -> ErpnextResult:
    payload = {"doctype": arguments["doctype"], "rows": rows, "filters": filters, "company": COMPANY, **extra}
    return ErpnextResult("erpnext__list_records", arguments, payload)


REVENUE = _read(
    {"doctype": "Sales Invoice", "aggregates": [{"function": "SUM", "field": "base_net_total", "as": "revenue"}]},
    [{"revenue": 123450.0}],
    [["company", "=", COMPANY], ["posting_date", "between", ["2026-10-01", "2026-10-31"]], ["docstatus", "=", 1]],
)
OWED = _read(
    {"doctype": "Sales Invoice", "fields": ["name", "outstanding_amount"]},
    [{"name": "SINV-0001", "outstanding_amount": 30000.0}, {"name": "SINV-0002", "outstanding_amount": 18200.0}],
    [["company", "=", COMPANY], ["customer", "=", "Northwind Supplies"], ["docstatus", "=", 1]],
)


def test_a_reads_total_is_a_quick_way_only_when_nothing_else_narrows_it() -> None:
    got = quick_totals([REVENUE, OWED], MEASURES, TODAY)
    assert [(q.measure, q.value, q.from_date, q.to_date, q.party) for q in got] == [
        ("revenue", 123450.0, "2026-10-01", "2026-10-31", None),
        ("receivables_outstanding", 48200.0, None, "2026-11-05", "Northwind Supplies"),
    ]
    assert got[1].arguments() == {
        "measure": "receivables_outstanding", "company": COMPANY, "to_date": "2026-11-05",
        "party_type": "Customer", "party": "Northwind Supplies",
    }
    overdue = _read(OWED.arguments, OWED.payload["rows"], [*OWED.payload["filters"], ["status", "=", "Overdue"]])
    grouped = _read({**REVENUE.arguments, "group_by": ["customer"]}, [{"revenue": 1.0}], REVENUE.payload["filters"])
    open_ended = _read(REVENUE.arguments, REVENUE.payload["rows"], [["posting_date", ">=", "2026-10-01"]])
    drafts = _read(REVENUE.arguments, REVENUE.payload["rows"], [*REVENUE.payload["filters"][:2], ["docstatus", "=", 0]])
    assert quick_totals([overdue, grouped, open_ended, drafts], MEASURES, TODAY) == []


def test_a_ledger_read_on_named_accounts_is_one_with_its_accounts() -> None:
    cash = _read(
        {"doctype": "GL Entry", "aggregates": [
            {"function": "SUM", "field": "debit", "as": "d"}, {"function": "SUM", "field": "credit", "as": "c"},
        ]},
        [{"d": 90000.0, "c": 15000.0}],
        [["company", "=", COMPANY], ["account", "in", ["Main Bank - EX", "Petty Cash - EX"]],
         ["posting_date", "<=", "2026-10-31"], ["is_cancelled", "=", 0]],
    )
    (got,) = quick_totals([cash], MEASURES, TODAY)
    assert (got.measure, got.value, got.to_date, got.accounts) == (
        "cash_and_bank", 75000.0, "2026-10-31", ("Main Bank - EX", "Petty Cash - EX"),
    )
    # Every account of the type can't be what a list read chose.
    unnamed = _read(cash.arguments, cash.payload["rows"], [["company", "=", COMPANY]])
    assert quick_totals([unnamed], MEASURES, TODAY) == []


def test_a_report_total_counts_only_when_whole() -> None:
    assert report_total({"total": 118500.0, "truncated": False}) == 118500.0
    assert report_total({"total": None, "truncated": True}) is None
    assert report_total({"error": "not a measure", "reason": "not_this_measure"}) is None


# ---------------------------------------------------------------------------
# In the check


@pytest.fixture(autouse=True)
def quiet(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    rows: list[Any] = []
    monkeypatch.setattr(
        "openexecutive.audit.log_event",
        lambda *a, **kw: rows.append(kw.get("details")) if a and a[0] == "answer_check" else None,
    )

    async def no_review(**kw: Any) -> list[Review]:
        return [answer_review.CANNOT_TELL] * len(kw["flagged"])

    async def no_rewrite(*_a: Any) -> None:
        return None

    monkeypatch.setattr(answer_review, "review", no_review)
    monkeypatch.setattr(answer_check, "_rewrite", no_rewrite)
    # Per-person access on: there is a person's caller to run a report as.
    monkeypatch.setattr("openexecutive.orchestrator.erpnext_caller.signing_setting", lambda: "key")
    return rows


def _turn(*results: ErpnextResult, brief: bool = False) -> answer_check.AnswerCheckTurn:
    turn = answer_check.AnswerCheckTurn(brief=brief)
    turn.results.extend(results)
    turn._context = {"number_format": "#,###.##", "measures": MEASURES}
    return turn


def _reports(monkeypatch: pytest.MonkeyPatch, totals: dict[str, float | None]) -> list[dict[str, Any]]:
    asked: list[dict[str, Any]] = []

    async def report(_turn: Any, quick: Any) -> float | None:
        asked.append(quick.arguments())
        return totals.get(quick.measure)

    monkeypatch.setattr(answer_check, "_report", report)
    return asked


def _check(text: str, turn: answer_check.AnswerCheckTurn) -> str:
    return asyncio.run(answer_check.check_reply(text, turn, question="How are we doing?", model="m"))


def test_a_list_total_the_report_disagrees_with_takes_the_reports(monkeypatch: pytest.MonkeyPatch, quiet: list[Any]) -> None:
    asked = _reports(monkeypatch, {"revenue": 118500.0})
    out = _check("Revenue in October was $123,450.", _turn(REVENUE))
    assert out == "Revenue in October was $118,500."
    assert asked == [{"measure": "revenue", "company": COMPANY, "to_date": "2026-10-31", "from_date": "2026-10-01"}]
    assert quiet[-1]["report_runs"] == 1 and quiet[-1]["report_differs"] == 1


def test_a_report_that_agrees_leaves_it_and_clears_a_cut_off_total(monkeypatch: pytest.MonkeyPatch) -> None:
    _reports(monkeypatch, {"revenue": 123450.0, "receivables_outstanding": 48200.0})
    assert _check("Revenue in October was $123,450.", _turn(REVENUE)) == "Revenue in October was $123,450."
    cut = _read(OWED.arguments, OWED.payload["rows"], OWED.payload["filters"], truncated=True)
    # A sum over a cut-off list is from_truncated in check 1; the report clears it.
    assert _check("Northwind Supplies owes $48,200.", _turn(cut)) == "Northwind Supplies owes $48,200."


def test_no_report_no_change_and_never_for_the_brief(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _reports(monkeypatch, {"revenue": None})
    assert _check("Revenue in October was $123,450.", _turn(REVENUE)) == "Revenue in October was $123,450."
    asked.clear()
    assert _check("Revenue in October was $123,450.", _turn(REVENUE, brief=True)) == "Revenue in October was $123,450."
    assert asked == []  # the brief's service caller: confirm_figure refuses it


def test_at_most_three_reports_a_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _reports(monkeypatch, {"revenue": 1.0})
    months = [
        _read(REVENUE.arguments, [{"revenue": 1000.0 * (n + 1)}],
              [["company", "=", COMPANY], ["posting_date", "between", [f"2026-0{n + 1}-01", f"2026-0{n + 1}-28"]],
               ["docstatus", "=", 1]])
        for n in range(5)
    ]
    _check("Sales: $1,000, $2,000, $3,000, $4,000 and $5,000 over the months.", _turn(*months))
    assert len(asked) == MAX_CONFIRMS


def test_the_model_is_never_offered_confirm_figure(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit._erpnext_pins import pin_listing

    listing = "".join(f"## {n}\n**Description:** {n}\n\n" for n in ("erpnext__confirm_figure", "erpnext__run_report"))
    pin_listing(monkeypatch, listing)
    kept = mcp_gateway._drop_blocked_tools(listing)
    assert "erpnext__run_report" in kept and "erpnext__confirm_figure" not in kept


def test_a_sorted_or_limited_row_read_is_not_a_quick_way() -> None:
    # "Which invoice owes the most?": its one row is never the receivables total.
    top = _read({**OWED.arguments, "order_by": "outstanding_amount desc", "limit": 1},
                [{"name": "SINV-0042", "outstanding_amount": 48200.0}], OWED.payload["filters"][::2])
    limited = _read({**OWED.arguments, "limit": 1}, [{"name": "SINV-0042", "outstanding_amount": 48200.0}],
                    OWED.payload["filters"][::2])
    assert quick_totals([top, limited], MEASURES, TODAY) == []
    # A SUM aggregate isn't cut by a row limit.
    assert quick_totals([_read({**REVENUE.arguments, "limit": 1}, REVENUE.payload["rows"], REVENUE.payload["filters"])],
                        MEASURES, TODAY)


def test_a_period_bound_twice_or_no_filters_echoed_is_not_one() -> None:
    twice = _read(REVENUE.arguments, REVENUE.payload["rows"],
                  [*REVENUE.payload["filters"], ["posting_date", ">=", "2026-10-15"]])
    assert quick_totals([twice], MEASURES, TODAY) == []
    unechoed = ErpnextResult("erpnext__list_records", OWED.arguments,
                             {"doctype": "Sales Invoice", "rows": OWED.payload["rows"], "company": COMPANY})
    assert quick_totals([unechoed], MEASURES, TODAY) == []


def test_one_rows_value_equal_to_a_row_total_is_never_held_to_the_report(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _reports(monkeypatch, {"receivables_outstanding": 999999.0})
    one = _read(OWED.arguments, [{"name": "SINV-0001", "outstanding_amount": 30000.0},
                                 {"name": "SINV-0002", "outstanding_amount": 0.0}], OWED.payload["filters"])
    # 30,000 is one invoice's value and the rows' total alike: check 1 reads it as the value.
    assert _check("SINV-0001 owes $30,000.", _turn(one)) == "SINV-0001 owes $30,000."
    assert asked == []


def test_no_report_runs_without_a_persons_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _reports(monkeypatch, {"revenue": 1.0})
    monkeypatch.setattr("openexecutive.orchestrator.erpnext_caller.signing_setting", lambda: "")
    assert _check("Revenue in October was $123,450.", _turn(REVENUE)) == "Revenue in October was $123,450."
    assert asked == []


# ---------------------------------------------------------------------------
# The cash outlook's lowest week (oe_connector's Cash Outlook report)

CASH = json.loads((Path(__file__).parent.parent / "fixtures" / "erpnext" / "cash_outlook_vector.json").read_text(
    encoding="utf-8"))["confirm_figure"]
BALANCE = _read(
    {"doctype": "GL Entry", "aggregates": [
        {"function": "SUM", "field": "debit", "as": "d"}, {"function": "SUM", "field": "credit", "as": "c"},
    ]},
    [{"d": 90000.0, "c": 15000.0}],
    [["company", "=", COMPANY], ["account", "in", ["Main Bank - EX"]], ["is_cancelled", "=", 0]],
)
AHEAD = "What will our cash look like week by week for the next 13 weeks?"


def test_the_low_point_is_the_shared_vectors() -> None:
    company, day = CASH["arguments"]["company"], date.fromisoformat(CASH["arguments"]["to_date"])
    assert figure_confirm.low_point_arguments(company, day) == CASH["arguments"]
    low = figure_confirm.low_point(CASH["result"])
    assert low == figure_confirm.LowPoint(6700.0, 6, "2027-01-05", "USD")
    for odd in ({"measure": "cash_and_bank"}, {"truncated": True}, {"week": 14}, {"week": True},
                {"week_start": "Jan 5"}, {"currency": "usd"}, {"total": "6700"}):
        assert figure_confirm.low_point({**CASH["result"], **odd}) is None, odd


def _low(monkeypatch: pytest.MonkeyPatch, payload: Any) -> list[dict[str, Any]]:
    asked: list[dict[str, Any]] = []

    async def ask(arguments: dict[str, Any]) -> Any:
        # The balance's own report agrees with the read; the outlook's is the vector's.
        if arguments["measure"] != "cash_low_point":
            return {"measure": arguments["measure"], "total": 75000.0, "truncated": False}
        asked.append(arguments)
        return payload

    monkeypatch.setattr(answer_check, "_ask_confirm", ask)
    return asked


def _ahead(text: str, turn: answer_check.AnswerCheckTurn, question: str = AHEAD) -> str:
    return asyncio.run(answer_check.check_reply(text, turn, question=question, model="m", typed_question=question))


def test_a_hand_worked_lowest_week_equal_to_the_reports_is_confirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _low(monkeypatch, {**CASH["result"], "company": COMPANY})
    text = "Cash today is $75,000. The lowest week is week 6, at $6,700."
    assert _ahead(text, _turn(BALANCE)) == text
    assert asked == [{"measure": "cash_low_point", "company": COMPANY, "to_date": date.today().isoformat()}]


def test_otherwise_the_reply_stands_with_the_reports_lowest_week_under_its_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _low(monkeypatch, {**CASH["result"], "company": COMPANY})
    out = _ahead("Cash today is $75,000. The lowest week is week 6, at $5,000.", _turn(BALANCE))
    # The reply's figure stands (it may hold a what-if); the report's is under it.
    assert "$5,000" in out and out.endswith(
        "_The Cash Outlook report in ERPNext, an outlook from today's records, has its lowest week as week 6, "
        "from 2027-01-05, at 6,700.00 USD._"
    )
    assert answer_check.PROJECTION_NOTE in out


def test_a_close_below_zero_confirms_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _low(monkeypatch, {**CASH["result"], "company": COMPANY, "total": -6700.0})
    out = _ahead("Cash today is $75,000. The lowest week is week 6, at $6,700.", _turn(BALANCE))
    assert out.endswith("at -6,700.00 USD._") and answer_check.PROJECTION_NOTE in out


def test_nothing_is_asked_when_every_figure_is_placed_or_the_runs_are_used(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _low(monkeypatch, {**CASH["result"], "company": COMPANY})
    assert _ahead("Cash today is $75,000.", _turn(BALANCE)) == "Cash today is $75,000."
    turn = _turn(BALANCE)
    turn._reports = {str(n): 1.0 for n in range(MAX_CONFIRMS)}
    _ahead("Cash today is $75,000. The lowest week is week 6, at $5,000.", turn)
    assert asked == []
    assert figure_confirm.low_point({**CASH["result"], "week_start": "2027-01-05\n"}) is None


@pytest.mark.parametrize("refused", CASH["refused"], ids=lambda r: r["case"])
def test_a_refused_low_point_is_no_figure(refused: dict[str, Any]) -> None:
    from openexecutive.orchestrator.figure_check import parse_result

    text = refused["result"]["content"][0]["text"]
    # The gateway hands an MCP error on as text; either way, no figure.
    assert figure_confirm.low_point(parse_result(f"Tool error: {text}")) is None
    assert figure_confirm.low_point(parse_result(text)) is None
    assert figure_confirm.low_point(refused["result"]) is None


@pytest.mark.parametrize("case", ["ran_the_report", "not_ahead", "no_balance", "brief", "phase_one"])
def test_the_report_is_asked_only_for_an_outlook_worked_out_by_hand(
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    asked = _low(monkeypatch, {**CASH["result"], "company": COMPANY})
    results = [BALANCE]
    question = AHEAD
    if case == "ran_the_report":
        results.append(ErpnextResult("erpnext__run_report", {"report_name": "Cash Outlook", "filters": {}},
                                     {"rows": []}))
    elif case == "not_ahead":
        question = "How much cash do we have?"
    elif case == "no_balance":
        results = [REVENUE]
    elif case == "phase_one":
        monkeypatch.setattr("openexecutive.orchestrator.erpnext_caller.signing_setting", lambda: "")
    turn = _turn(*results, brief=case == "brief")
    out = _ahead("Cash today is $75,000. The lowest week is week 6, at $5,000.", turn, question)
    assert asked == []
    assert "Cash Outlook report" not in out


def test_confirm_figure_is_pinned_with_the_low_point() -> None:
    from openexecutive.orchestrator import erpnext_tool_pin as pin

    # oe_connector's confirm_figure with cash_low_point among its measures:
    # not the definition before it (later pairs add measures and move it).
    assert pin.TOOL_DIGESTS["confirm_figure"] != "7e92126de1a33bced94e4b247220bac4fddaf8c26f0ec141fd612011cf34102b"
    # In the digest of every pin since (a later pair moves the digest).
    assert pin.tools_digest(pin.TOOL_DIGESTS) == pin.TOOLS_DIGEST
