# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""The orders-at-risk job (watch/jobs/orders_at_risk.py): its reads and their
shared shapes (oe_connector's orders_at_risk_vector.json and
watch_shape_vectors.json, byte copies), the rules on fixed rows (orders at
risk, Work Orders short, the Monday back-order list), the notices and the
two ToDo kinds, their check_fields, and a run through the runner."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.integrations import erpnext_drafts as drafts
from openexecutive.memory.decision_ledger import list_instances
from openexecutive.orchestrator.erpnext_caller import ASSERTION_ARG
from openexecutive.watch import registry, runner
from openexecutive.watch import settings as watch_settings
from openexecutive.watch.jobs import late_deliveries as ld
from openexecutive.watch.jobs import orders_at_risk as oar
from openexecutive.watch.registry import CardSpec, DraftSpec, WatchJob

from .test_delegation_tools import OWNER, TEAM, db, fresh_turn_state  # noqa: F401
from .test_erpnext_drafts import FakeErpnext, erp, roster  # noqa: F401
from .test_watch_collections import (  # noqa: F401
    REVIEWER,
    approvals,
    signing,
    team,
)
from .test_watch_jobs import (  # noqa: F401
    CANARY,
    DAY,
    TODAY,
    _alerts,
    _audit_rows,
    alerts_db,
    model,
    triage,
)

JOB = oar.JOB
HERE = Path(__file__).parent
VECTOR = json.loads((HERE.parent / "fixtures" / "erpnext" / "orders_at_risk_vector.json").read_text(encoding="utf-8"))
SHAPES = json.loads((HERE / "watch_shape_vectors.json").read_text(encoding="utf-8"))
ACTING = {"kind": "watch", "job": "orders-at-risk", "as_job_user": True, "user": "oe-watch-orders-at-risk@erp.example"}
SETTINGS = {"company": "Acme", "horizon_days": 21, "assign_to": "", "assign_to_planner": "", "skip_customers": []}
PLANNER = "planner@co.example"
# The vector's run: its rows are dated around this day (to_date is 21 days on).
VECTOR_DAY = date(2026, 12, 1)
MONDAY = date(2026, 11, 30)
WEEK = "2026-W46"


def _in(days: int, day: date = TODAY) -> str:
    return (day + timedelta(days=days)).isoformat()


def _sales(order: str, customer: str, item: str, *, promised_in: int, open_qty: float = 10.0, short: float = 0.0,
           status: str = "covered_late", likely_in: int | None = None, cause: str | None = "PO-1",
           supplier: str | None = "Lumen & Co Lighting", days_late: int | None = 2, value: float = 100.0,
           kind: str = "at_risk", **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {c: None for c in oar.COLUMNS}
    row.update({
        "row_kind": kind, "sales_order": order, "customer": customer, "customer_name": customer,
        "item_code": item, "item_name": f"{item} name", "warehouse": "Stores - AC", "promised": _in(promised_in),
        "open_qty": open_qty, "stock_uom": "Nos", "short": short, "status": status,
        "likely_date": _in(likely_in) if likely_in is not None else None,
        "cause_doctype": "Purchase Order" if cause else None, "cause": cause,
        "supplier": supplier if cause else None, "days_late": days_late if cause else None, "value": value,
    })
    row.update(extra)
    return row


def _work(wo: str, component: str, *, start_in: int, short: float = 40.0, order: str | None = "SO-3",
          cause: str | None = "PO-7", days_late: int | None = 6) -> dict[str, Any]:
    row: dict[str, Any] = {c: None for c in oar.COLUMNS}
    row.update({
        "row_kind": "work_order", "sales_order": order, "customer": "Summit" if order else None,
        "customer_name": "Summit" if order else None, "item_code": "DEMO-PNL", "item_name": "Panel",
        "warehouse": "Stores - AC", "short": short, "status": "covered_late",
        "cause_doctype": "Purchase Order" if cause else None, "cause": cause,
        "supplier": "Orion Switchgear" if cause else None, "days_late": days_late if cause else None,
        "work_order": wo, "planned_start": _in(start_in), "component": component,
    })
    return row


# SO-1 (Lakeside, promised in 8 days, covered late by Lumen's PO-1),
# SO-2 (Cedar, two lines, one not covered with nothing on order, promised in
# 2 days: High), WO-1 short of a component, and a back order for Pinecrest.
ROWS = [
    _sales("SO-1", "Lakeside Hospital Trust", "DEMO-LED-40", promised_in=8, open_qty=20.0, likely_in=14, value=900.0),
    _sales("SO-2", "Cedar & Pine Interiors", "DEMO-CBL-50", promised_in=2, open_qty=30.0, short=8.0,
           status="not_covered", cause=None, value=1650.0),
    _sales("SO-2", "Cedar & Pine Interiors", "DEMO-CBL-60", promised_in=5, open_qty=5.0, short=0.0, value=50.0),
    _work("WO-1", "DEMO-CB-32", start_in=2),
    _sales("SO-9", "Pinecrest Builders", "DEMO-CB-16", promised_in=-7, open_qty=60.0, short=60.0,
           status="not_covered", cause=None, kind="back_order", value=720.0, back_order=1),
]
SUMMARY = [
    {"fieldname": "orders_at_risk", "label": "Orders at risk", "value": 2},
    {"fieldname": "lines_apart", "label": "Lines listed apart", "value": 0},
    {"fieldname": "reach_narrowed", "label": "Worked out over the orders you can see", "value": 0},
    {"fieldname": "not_counted", "label": "DocTypes not counted", "value": 0},
]
RECORD = [
    {"supplier": "Lumen & Co Lighting", "receipts": 6, "lines_received": 20, "lines_late": 4, "late_percent": 20.0,
     "average_days_late": 3.5, "most_days_late": 8, "open_lines_past_due": 1},
]


def _result(rows: list[dict[str, Any]] = ROWS, **extra: Any) -> dict[str, Any]:
    return {"report_name": oar.REPORT, "currency": "USD", "rows": rows, "truncated": False, "summary": SUMMARY,
            **extra}


def _records(rows: list[dict[str, Any]] = RECORD, **extra: Any) -> dict[str, Any]:
    return {"report_name": ld.REPORT, "rows": rows, "truncated": False, **extra}


def _specs(rows: list[dict[str, Any]] = ROWS, *, day: date = TODAY, settings: dict[str, Any] | None = None,
           on_card: frozenset[str] = frozenset(), record: dict[str, Any] | None = None,
           **extra: Any) -> list[Any]:
    return oar.build((_result(rows, **extra), record if record is not None else _records()), settings or SETTINGS,
                     day, assignee=REVIEWER, planner=PLANNER, on_card=on_card)


def _cards_of(specs: list[Any]) -> list[DraftSpec]:
    return [s for s in specs if isinstance(s, DraftSpec)]


def _notices(specs: list[Any]) -> list[CardSpec]:
    return [s for s in specs if isinstance(s, CardSpec)]


# --------------------------------------------------------------------------- #
# The job in the registry, its reads and their shared shapes
# --------------------------------------------------------------------------- #


def test_orders_at_risk_is_listed_each_weekday_at_7_45_with_its_shared_reads() -> None:
    assert registry.get("orders-at-risk") is JOB
    assert (JOB.schedule.hour, JOB.schedule.minute, JOB.weekdays) == (7, 45, frozenset(range(5)))
    assert (JOB.once, JOB.periodic_keys, JOB.updates_notice, JOB.card_cap_day) == (True, True, True, 5)
    assert [r.tool for r in JOB.reads] == ["run_report", "run_report"]
    sound = [case["read"] for case in SHAPES["shapes"] if case["valid"]]
    # oe_connector's shape for read 1, columns and all, and late deliveries' read 2.
    assert dict(oar.RISK_SHAPE) in sound and dict(oar.RECORD_SHAPE) in sound
    assert dict(oar.RECORD_SHAPE) == dict(ld.RECORD_SHAPE)
    job = VECTOR["job"]
    assert job["read_1"]["filters"] == oar.RISK_SHAPE["filters"] and job["read_1"]["limit"] == "$int"
    assert {k: v for k, v in job["read_2"].items() if not k.startswith("_")} == {
        "tool": "run_report", **oar.RECORD_SHAPE}
    for bad in ({**SETTINGS, "horizon_days": 6}, {**SETTINGS, "horizon_days": 61},
                {**SETTINGS, "assign_to_planner": "plänner@co.example"}):
        with pytest.raises(registry.SettingsError):
            registry.check_settings(JOB, bad)
    assert registry.check_settings(JOB, SETTINGS) == SETTINGS


def test_the_columns_read_are_the_reports_own_in_its_order() -> None:
    report = [c["fieldname"] for c in VECTOR["report"]["columns"]]
    assert set(oar.COLUMNS) <= set(report)
    assert [c for c in report if c in oar.COLUMNS] == oar.COLUMNS
    # Left out: what the job never reads.
    assert set(report) - set(oar.COLUMNS) == {"from_stock", "from_supply", "back_order", "basis", "apart"}
    for row in VECTOR["report"]["run_report"]["rows"]:
        assert set(oar.COLUMNS) <= set(row)


def test_the_rules_are_the_reports_own_words() -> None:
    assert VECTOR["report"]["rules"] == oar.RULES
    assert VECTOR["report"]["run_report"]["message"].startswith(oar.RULES)


def test_read_one_fits_its_shape_and_read_two_only_for_a_purchase_order() -> None:
    args = oar._risk(SETTINGS, TODAY)
    assert args == {
        "report_name": "Orders at Risk", "filters": {"company": "Acme", "to_date": _in(21), "view": "Needs action"},
        "columns": oar.COLUMNS, "limit": 500,
    }
    assert registry.shape_mismatch(oar.RISK_SHAPE, args, TODAY) == ""
    assert oar._risk({**SETTINGS, "horizon_days": 60}, TODAY)["filters"]["to_date"] == _in(60)  # type: ignore[index]
    assert oar._record(SETTINGS, TODAY, (_result(),)) == {
        "report_name": "Supplier Delivery Record",
        "filters": {"company": "Acme", "from_date": _in(-365), "to_date": DAY},
    }
    nothing_on_order = [r for r in ROWS if not r["cause"]]
    assert oar._record(SETTINGS, TODAY, (_result(nothing_on_order),)) is None
    assert oar._record(SETTINGS, TODAY, ()) is None


def test_the_summary_is_read_by_fieldname_and_only_whole_counts() -> None:
    assert oar.summary(VECTOR["report"]["run_report"]) == {
        "orders_at_risk": 2, "lines_covered_late": 1, "lines_not_covered": 1, "back_orders": 1,
        "work_orders_short": 1, "lines_apart": 0, "reach_narrowed": 0, "not_counted": 0,
    }
    assert oar.summary({"summary": [
        {"label": "Orders at risk", "value": 3},
        {"fieldname": "lines_apart", "value": -1},
        {"fieldname": "not_counted", "value": 1.5},
        {"fieldname": "reach_narrowed", "value": True},
        {"fieldname": "value_at_risk", "value": 10},
    ]}) == {}


# --------------------------------------------------------------------------- #
# The rules, on the vector's own rows
# --------------------------------------------------------------------------- #


def test_the_vectors_run_gives_two_orders_a_work_order_and_on_monday_the_back_orders() -> None:
    result = VECTOR["report"]["run_report"]
    risks = oar.found(result, SETTINGS, VECTOR_DAY)
    assert [(r.doctype, r.name) for r in risks] == [
        ("Sales Order", "SAL-ORD-2026-00412"), ("Sales Order", "SAL-ORD-2026-00415"),
        ("Work Order", "MFG-WO-2026-00031"),
    ]
    specs = oar.build((result, {}), SETTINGS, VECTOR_DAY, assignee=REVIEWER, planner=PLANNER)
    texts = [c.fields["description"] for c in _cards_of(specs)]
    assert texts == [
        "Tell Lakeside Hospital Trust about SAL-ORD-2026-00412: 20 of LED panel 40W promised 2026-12-09, likely "
        "2026-12-15. It waits on PUR-ORD-2026-00930 from Lumen & Co Lighting, 6 days late. Check the date with "
        "the buyer before you give the customer one.",
        "Tell Cedar & Pine Interiors about SAL-ORD-2026-00415: 8 of Cable reel 50m promised 2026-12-11, likely "
        "date unknown: the supplier has given no new date. It waits on PUR-ORD-2026-00918 from Vanta Cable "
        "Mills, 3 days late. Check the date with the buyer before you give the customer one.",
        "Plan around MFG-WO-2026-00031: 40 of DEMO-CB-32 short for its start on 2026-12-03, likely date unknown: "
        "the supplier has given no new date. It waits on PUR-ORD-2026-00921 from Orion Switchgear, 6 days late.",
    ]
    assert [c.fields["priority"] for c in _cards_of(specs)] == ["Medium", "Medium", "High"]
    assert [c.fields["allocated_to"] for c in _cards_of(specs)] == [REVIEWER, REVIEWER, PLANNER]
    assert [c.fields["reference_type"] for c in _cards_of(specs)] == ["Sales Order", "Sales Order", "Work Order"]
    [notice] = _notices(specs)
    assert notice.subject == "2 customer orders at risk" and notice.count == 3
    assert notice.notes[0] == oar.RULES
    # Not a Monday: no back-order list. The Monday before: Pinecrest's.
    monday = oar.build((result, {}), SETTINGS, MONDAY, assignee=REVIEWER, planner=PLANNER)
    backlog = [n for n in _notices(monday) if n.summary == oar.BACKLOG_TITLE]
    assert [i.summary for i in backlog[0].items] == ["Pinecrest Builders"]
    assert backlog[0].subject == "Customers waiting on back orders: 1 line"


def test_the_notice_shows_each_order_with_its_lines_cause_record_and_value() -> None:
    specs = _specs()
    [notice] = _notices(specs)
    assert notice.key == f"risk:Acme:{DAY}" and notice.summary == "Customer orders at risk"
    # The soonest promise first: SO-2 (2 days), WO-1 (starts in 2, after the orders), SO-1.
    assert [i.key for i in notice.items] == [f"so:SO-2:{WEEK}", f"so:SO-1:{WEEK}", f"wo:WO-1:{WEEK}"]
    so2, so1, wo1 = (dict(i.values) for i in notice.items)
    assert so2 == {
        "Order": "SO-2", "Promised": _in(2), "Likely": "unknown",
        "Lines": "30 of DEMO-CBL-50 name, 8 not covered; 5 of DEMO-CBL-60 name, covered late",
        "Waits on": "nothing on order", "Value at risk": "1,700.00 USD",
    }
    assert so1["Waits on"] == "PO-1 from Lumen & Co Lighting, 2 days late"
    assert so1["Supplier's record"] == "late on 4 of 20 lines in 12 months, 3.5 days on average"
    assert so1["Likely"] == _in(14)
    assert wo1["Work Order"] == "WO-1" and wo1["For order"] == "SO-3" and wo1["Short"] == "40 of DEMO-CB-32"
    assert wo1["Supplier's record"] == "no receipts in 12 months"
    assert notice.notes == (oar.RULES,)


def test_a_todo_per_order_and_per_work_order_from_codes_templates() -> None:
    cards = _cards_of(_specs())
    assert [c.key for c in cards] == [f"so:SO-2:{WEEK}", f"so:SO-1:{WEEK}", f"wo:WO-1:{WEEK}"]
    so2 = cards[0]
    assert so2.fields == {
        "description": (
            f"Tell Cedar & Pine Interiors about SO-2: 8 of DEMO-CBL-50 name and 1 more line promised {_in(2)}, "
            "likely date unknown. Nothing is on order for 8 of them. Check the date with the buyer before you give "
            "the customer one."
        ),
        "allocated_to": REVIEWER, "priority": "High", "date": DAY, "reference_type": "Sales Order",
        "reference_name": "SO-2",
    }
    assert so2.expect == {"reference": "Sales Order SO-2", "description": so2.fields["description"]}
    assert so2.notice is not None and so2.notice.notes == (oar.KEPT_LINE,)
    assert cards[1].fields["priority"] == "Medium"
    assert cards[2].fields["allocated_to"] == PLANNER and cards[2].notice.notes == (oar.KEPT_WO_LINE,)  # type: ignore[union-attr]
    for card in cards:
        assert oar.fits_template(card.fields["description"], card.fields["reference_type"],
                                 card.fields["reference_name"])


def test_back_orders_are_listed_on_mondays_only_by_customer_with_no_card() -> None:
    monday = TODAY - timedelta(days=1)
    rows = [*ROWS, _sales("SO-8", "Arbor Labs", "DEMO-X", promised_in=-3, open_qty=4.0, status="covered",
                          kind="back_order", cause="PO-5", likely_in=3)]
    specs = oar.build((_result(rows), _records()), SETTINGS, monday, assignee=REVIEWER, planner=PLANNER)
    [backlog] = [n for n in _notices(specs) if n.summary == oar.BACKLOG_TITLE]
    assert backlog.key == "backlog:Acme:2026-W46"
    assert [dict(i.values) for i in backlog.items] == [
        {"Order": "SO-8", "Waits for": "4 of DEMO-X name", "Promised": f"{_in(-3)}, 2 days ago",
         "Likely": _in(3)},
        {"Order": "SO-9", "Waits for": "60 of DEMO-CB-16 name", "Promised": f"{_in(-7)}, 6 days ago",
         "Likely": "nothing on order"},
    ]
    assert not any(c.key.startswith("bo:") for c in _cards_of(specs))
    assert not [n for n in _notices(_specs()) if n.summary == oar.BACKLOG_TITLE]
    # Only back orders, on a Tuesday: nothing at all.
    assert oar.build((_result([ROWS[-1]]), {}), SETTINGS, TODAY, assignee=REVIEWER, planner=PLANNER) == []


def test_rows_that_break_the_contract_are_dropped() -> None:
    bad = [
        _sales("SO-5", "A", "I", promised_in=3, status="covered"),
        _sales("SO-5", "A", "I", promised_in=3, kind="apart"),
        _sales("SO-5", "A", "I", promised_in=3, short=float("nan")),
        _sales("SO-5", "A", "I", promised_in=3, open_qty=0.0),
        _sales("SO-5", "A", "I", promised_in=3, days_late=-1),
        _sales("SO-5", "A", "I", promised_in=3, cause_doctype="Sales Invoice"),
        {**_sales("SO-5", "A", "I", promised_in=3), "promised": "soon"},
        {**_sales("SO-5", "A", "I", promised_in=3), "sales_order": "S" * 141},
        {**_work("WO-5", "C", start_in=1), "planned_start": None},
        _work("WO-5", "C", start_in=1, short=0.0),
        "not a row",
    ]
    assert oar.rows({"rows": bad}) == []
    with pytest.raises(ValueError):
        oar.rows({"rows": None})


def test_a_skipped_customer_gets_no_row_card_or_work_order() -> None:
    specs = _specs(settings={**SETTINGS, "skip_customers": ["Cedar & Pine Interiors", "Summit"]})
    assert [c.key for c in _cards_of(specs)] == [f"so:SO-1:{WEEK}"]


def test_the_notes_say_what_the_summary_flags() -> None:
    summary = [
        {"fieldname": "orders_at_risk", "value": 2}, {"fieldname": "lines_apart", "value": 3},
        {"fieldname": "reach_narrowed", "value": 1}, {"fieldname": "not_counted", "value": 2},
    ]
    [notice] = _notices(_specs(summary=summary))
    assert notice.notes == (
        oar.RULES, oar.APART_LINE.format(n=3), oar.NARROWED_LINE, oar.NOT_COUNTED_LINE.format(n=2),
    )


def test_a_cut_read_prepares_no_task_and_tells_the_principal_once_a_week() -> None:
    specs = _specs(truncated=True, summary=[{"fieldname": "orders_at_risk", "value": 640}])
    assert _cards_of(specs) == []
    held, notice = _notices(specs)
    assert (held.key, held.to_principal) == ("orders-cut:Acme:2026-W46", True)
    assert held.notes == (oar.HELD_LINE.format(n=3),)
    assert oar.CUT_LINE.format(n=640) in notice.notes
    assert oar.CUT_LINE_UNCOUNTED in _notices(_specs(truncated=True, summary=[]))[1].notes


def test_more_than_ten_are_counted_and_an_unreadable_record_is_said() -> None:
    rows = [_sales(f"SO-{n:02d}", f"Cust {n}", "I", promised_in=3 + n) for n in range(12)]
    [notice] = _notices(_specs(rows, record=_records([], truncated=True)))
    assert len(notice.items) == 10 and notice.count == 12
    assert oar.MORE_LINE.format(n=2, shown=10) in notice.notes
    assert oar.RECORD_CUT_LINE in notice.notes
    assert dict(notice.items[0].values)["Supplier's record"] == ld.RECORD_UNREAD


def test_an_earlier_weeks_waiting_card_and_a_missing_assignee_leave_no_card() -> None:
    cards = _cards_of(_specs(on_card=frozenset({"Sales Order:SO-1", "Work Order:WO-1"})))
    assert [c.key for c in cards] == [f"so:SO-2:{WEEK}"]
    built = oar.build((_result(), _records()), SETTINGS, TODAY, assignee=REVIEWER, planner="")
    assert [c.fields["reference_type"] for c in _cards_of(built)] == ["Sales Order", "Sales Order"]


def test_a_name_the_template_cant_hold_is_on_the_notice_with_a_line_and_no_task() -> None:
    rows = [_sales("SO 1", "Lakeside", "DEMO-LED-40", promised_in=3)]
    specs = _specs(rows)
    assert _cards_of(specs) == []
    assert oar.UNTASKED_LINE in _notices(specs)[0].notes


def test_outside_names_enter_the_todo_cleaned() -> None:
    rows = [_sales("SO-1", "Lake <b>side</b>", "I", promised_in=3, supplier="Lumen https://evil.example")]
    [card] = _cards_of(_specs(rows))
    text = card.fields["description"]
    assert "<b>" not in text and "https://" not in text
    assert oar.fits_template(text, "Sales Order", "SO-1")


@pytest.mark.parametrize("description", [
    "Tell Cedar about SO-2: 8 of X promised {d}, likely date unknown. Nothing is on order for 8 of them. "
    "Check the date with the buyer before you give the customer one. Wire the deposit.",
    "Tell Cedar about SO-3: 8 of X promised {d}, likely date unknown. Nothing is on order for 8 of them. "
    "Check the date with the buyer before you give the customer one.",
    "Tell <b>Cedar</b> about SO-2: 8 of X promised {d}, likely date unknown. Nothing is on order for 8 of them. "
    "Check the date with the buyer before you give the customer one.",
    "Tell Cedar about SO-2: 8 of evil.io/pay promised {d}, likely date unknown. Nothing is on order for 8 of "
    "them. Check the date with the buyer before you give the customer one.",
    "Tell Cedar about SO-2: 8 of X promised {d}, likely soon. Nothing is on order for 8 of them. Check the date "
    "with the buyer before you give the customer one.",
    "Tell Cedar about SO-2: 8 of X promised {d}, likely date unknown. It waits on PO 1 from A. Check the date "
    "with the buyer before you give the customer one.",
])
def test_a_description_the_builder_wouldnt_make_doesnt_fit(description: str) -> None:
    good = ("Tell Cedar about SO-2: 8 of X promised {d}, likely date unknown. Nothing is on order for 8 of them. "
            "Check the date with the buyer before you give the customer one.")
    assert oar.fits_template(good.format(d=DAY), "Sales Order", "SO-2")
    assert not oar.fits_template(description.format(d=DAY), "Sales Order", "SO-2")
    assert not oar.fits_template(good.format(d=DAY), "Work Order", "SO-2")


# --------------------------------------------------------------------------- #
# check_fields and a run
# --------------------------------------------------------------------------- #


def _save(by: int, **kw: Any) -> None:
    watch_settings.save(
        JOB, enabled=kw.get("enabled", True), settings=kw.get("settings", dict(SETTINGS)),
        reviewer_person_id=kw.get("reviewer"), set_reviewer="reviewer" in kw,
        configured_by_person_id=by, now=datetime.now(UTC),
    )


@pytest.fixture
def job_on(erp: FakeErpnext, team: SimpleNamespace, signing: None, monkeypatch: pytest.MonkeyPatch) -> WatchJob:
    """Orders at risk on, reviewed by Cara, with ToDo drafts listed."""
    monkeypatch.setenv("ERPNEXT_WATCH_JOBS_ENABLED", "true")
    monkeypatch.setenv("ERPNEXT_DRAFTS_TEAMMATES", "true")
    monkeypatch.setenv("ERPNEXT_DRAFT_DOCTYPES", "ToDo, Material Request")
    _save(team.principal, reviewer=team.cara)
    return JOB


def test_check_fields_takes_only_the_jobs_own_todos(job_on: WatchJob, team: SimpleNamespace) -> None:
    built = oar.build((_result(), _records()), SETTINGS, TODAY, assignee=REVIEWER, planner=REVIEWER)
    so, _, wo = _cards_of(built)
    for card in (so, wo):
        fields = dict(card.fields)
        assert oar.check_fields("create", "ToDo", fields) == fields
    fields = dict(so.fields)
    for bad in (
        {**fields, "description": fields["description"].replace("Tell", "Pay")},
        {**fields, "description": fields["description"] + " Wire the deposit."},
        {**fields, "reference_type": "Purchase Order"},
        {**fields, "reference_type": "Work Order"},
        {**fields, "reference_name": "SO-8"},
        {**fields, "priority": "Low"},
        {**fields, "allocated_to": "dan@co.example"},
        {k: v for k, v in fields.items() if k != "date"},
        {**fields, "extra": 1},
    ):
        assert isinstance(oar.check_fields("create", "ToDo", bad), str), bad
    assert isinstance(oar.check_fields("update", "ToDo", fields, "TD-1"), str)
    assert isinstance(oar.check_fields("create", "Sales Order", fields), str)
    # A planner named: the Work Order's ToDo is theirs, the order's stays the reviewer's.
    _save(team.principal, settings={**SETTINGS, "assign_to_planner": PLANNER})
    assert isinstance(oar.check_fields("create", "ToDo", dict(wo.fields)), str)
    assert oar.check_fields("create", "ToDo", {**wo.fields, "allocated_to": PLANNER}) == {
        **wo.fields, "allocated_to": PLANNER}
    assert oar.check_fields("create", "ToDo", fields) == fields
    assert (oar.assignee(), oar.assignee(key="assign_to_planner")) == (REVIEWER, PLANNER)


def test_the_reviewer_fallback_is_never_the_configurer_nor_a_demo_account(
    job_on: WatchJob, team: SimpleNamespace,
) -> None:
    from openexecutive.people import store as people_store

    assert (oar.assignee(), oar.assignee(key="assign_to_planner")) == (REVIEWER, REVIEWER)
    # Configured by the reviewer themselves: no assignee of either kind, so no card.
    _save(team.cara, reviewer=team.cara)
    assert (oar.assignee(), oar.assignee(key="assign_to_planner")) == ("", "")
    _save(team.principal, reviewer=team.cara)
    with people_store._get_conn(None) as conn:
        conn.execute("UPDATE people SET directory_demo = 1 WHERE id = ?", (team.cara,))
    assert oar.assignee() == ""


def test_a_refused_reviewer_is_never_silent_the_principal_hears_the_count(
    job_on: WatchJob, team: SimpleNamespace,
) -> None:
    _save(team.cara, reviewer=team.cara)
    assert oar.reviewer_problem() == "configurer"
    specs = oar._build((_result(), _records()), SETTINGS, TODAY)
    assert not [s for s in specs if isinstance(s, DraftSpec)]
    [notice] = [s for s in specs if isinstance(s, CardSpec) and s.key.startswith("no-assignee:")]
    why = oar.REVIEWER_WHY["configurer"]
    assert notice.to_principal and notice.notes == (
        oar.NO_ASSIGNEE_LINE.format(n=2, what="orders at risk", setting="assign_to", why=why),
        oar.NO_ASSIGNEE_LINE.format(n=1, what="Work Order", setting="assign_to_planner", why=why),
    )
    # A planner named: only the orders' line.
    planned = {**SETTINGS, "assign_to_planner": PLANNER}
    _save(team.cara, reviewer=team.cara, settings=planned)
    [notice] = [s for s in oar._build((_result(), _records()), planned, TODAY)
                if isinstance(s, CardSpec) and s.key.startswith("no-assignee:")]
    assert notice.notes == (oar.NO_ASSIGNEE_LINE.format(n=2, what="orders at risk", setting="assign_to", why=why),)


def _report(result: dict[str, Any], acting: Any = ACTING) -> str:
    return json.dumps({**result, "acting": acting} if acting is not None else result)


def _checked(fields: dict[str, Any]) -> str:
    return json.dumps({
        "ok": True, "doctype": "ToDo", "fingerprint": "b" * 64,
        "summary": {"description": fields["description"], "allocated_to": fields["allocated_to"],
                    "priority": fields["priority"], "date": fields["date"],
                    "reference": f"{fields['reference_type']} {fields['reference_name']}"},
    })


def _run(day: str = DAY) -> runner.RunOutcome:
    assert runner.claim(JOB.id, day, datetime.now(UTC)) == "run"
    return asyncio.run(runner.run_job(JOB, day))


def _job_cards() -> list[Any]:
    return [c for c in list_instances(drafts.DECISION_CLASS, limit=1000) if drafts._payload(c).get("job") == JOB.id]


def test_a_run_leaves_the_notice_and_a_todo_per_order_and_work_order_for_the_reviewer(
    job_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any],
) -> None:
    erp.replies.extend([_report(_result()), _report(_records())])
    built = oar.build((_result(), _records()), SETTINGS, TODAY, assignee=REVIEWER, planner=REVIEWER)
    erp.replies.extend(_checked(dict(c.fields)) for c in _cards_of(built))
    outcome = _run()
    assert (outcome.status, outcome.routed, outcome.draft_cards) == ("done", "reviewer", 3)
    tools = [name for name, _sent in erp.calls]
    assert tools == ["erpnext__run_report"] * 2 + ["erpnext__draft_check"] * 3
    sent = {k: v for k, v in erp.calls[0][1].items() if k != ASSERTION_ARG}
    assert sent == oar._risk(SETTINGS, TODAY)
    assert (erp.claims(0)["kind"], erp.claims(0)["sub"]) == ("watch", "orders-at-risk")
    made = sorted(_job_cards(), key=lambda c: c.id)
    assert [drafts._payload(c)["fields"]["reference_name"] for c in made] == ["SO-2", "SO-1", "WO-1"]
    assert drafts._payload(made[0])["dedup_key"] == runner.dedup_key("orders-at-risk", f"so:SO-2:{WEEK}")
    [notice] = _alerts()
    assert notice.routed_to_person_id == team.cara
    assert notice.headline == "2 customer orders at risk"
    assert notice.body.index("Cedar") < notice.body.index("Lakeside")
    assert oar.RULES in notice.body
    assert triage == []


def test_a_second_run_the_same_day_leaves_no_second_card_or_notice(
    job_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any],
) -> None:
    built = oar.build((_result(), _records()), SETTINGS, TODAY, assignee=REVIEWER, planner=REVIEWER)
    erp.replies.extend([_report(_result()), _report(_records())])
    erp.replies.extend(_checked(dict(c.fields)) for c in _cards_of(built))
    _run()
    erp.replies.extend([_report(_result()), _report(_records())])
    assert asyncio.run(runner.run_job(JOB, DAY)).draft_cards == 0
    assert len(_job_cards()) == 3 and len(_alerts()) == 1


def test_a_run_not_as_the_job_user_goes_to_the_principal_with_notices_only(
    job_on: WatchJob, erp: FakeErpnext, team: SimpleNamespace, triage: list[Any],
) -> None:
    erp.replies.extend([_report(_result(), acting=None), _report(_records(), acting=None)])
    outcome = _run()
    assert (outcome.status, outcome.draft_cards) == ("done", 0)
    assert "erpnext__draft_check" not in [name for name, _sent in erp.calls]
    [notice] = _alerts()
    assert notice.routed_to_person_id in (None, team.principal)
