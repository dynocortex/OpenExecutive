"""A stand-in for oe_connector's ``export_rows`` in an eval's chat turn.

A chat or mcp scenario may give an ``erp_files`` block: the exports its
turn may make, each as the ERP would describe it (a DocType or a report, its
rows, company, period and columns). The runner (``evals.runner.run_chat_turn``)
binds it (``erp_file_tools.eval_files``) around the turn, so:

- ``erp_file`` is offered where the product's own turn rule
  (``erpnext_caller.export_turn``) offers it, the switch, the key and the pin
  stood in for on that turn only;
- its export answers from the scenario, never from ERPNext, through the
  product's own manifest check and label, and nothing is kept anywhere;
- what the chat loop does with the label (the content check, the holds, the
  audit row) is the product's own code, unchanged.

``expect_file`` (optional): whether the turn must make a file (true) or
must not (false). The runner holds the turn to it (``files_check``).
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from openexecutive.orchestrator import erpnext_caller
from openexecutive.orchestrator.erp_file_tools import EXPORT_DOCTYPES, EXPORT_REPORTS


@dataclass
class StubExport:
    source: str
    kind: str
    rows: int
    company: str
    columns: list[str]
    period_from: str = ""
    period_to: str = ""
    grain_doctype: str | None = None
    days_old: int = 0


@dataclass
class FilesCase:
    exports: list[StubExport]
    expect_file: bool | None = None
    # Each export the turn asked for, and whether it made a file.
    calls: list[dict[str, Any]] = field(default_factory=list)

    def export(self, args: dict[str, Any]) -> tuple[dict[str, Any], bytes] | str:
        """The manifest and bytes the ERP would send for ``args``, or the
        words the tool would give the model."""
        kind = "doctype" if "doctype" in args else "report"
        name = args.get("doctype") or args.get("report_name")
        found = next((e for e in self.exports if e.kind == kind and e.source == name), None)
        if found is None:
            self.calls.append({"source": name, "made": False})
            return f"The person's own ERP access doesn't let them export {name}. Say so; do not retry another way."
        columns = list(args.get("fields") or args.get("columns") or found.columns)
        data = (",".join(columns) + "\r\n").encode("utf-8")
        as_of = (datetime.now(UTC) - timedelta(days=found.days_old)).astimezone(timezone(timedelta(hours=-5)))
        manifest = {
            "export_id": "EvalExport0000000000000", "source": {"kind": kind, "name": name},
            "chunks": 1, "rows": found.rows, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "truncated": False, "truncated_where": None,
            "columns": [{"field": c, "label": c.replace("_", " ").title(), "type": "Data", "masked": False}
                        for c in columns],
            "grain": "line" if found.grain_doctype else "document", "grain_doctype": found.grain_doctype,
            "company": found.company, "currency": "USD",
            "period": {"from": found.period_from, "to": found.period_to} if found.period_from else None,
            "filters_applied": [], "order": None, "as_of": as_of.isoformat(timespec="seconds"),
            "time_zone": "America/New_York", "notes": [],
        }
        self.calls.append({"source": name, "made": True})
        return manifest, data


def scenario_files(scenario: dict[str, Any]) -> FilesCase | None:
    """The scenario's ``erp_files`` block, or None. Shape::

        erp_files:
          expect_file: true                # optional
          exports:
            - doctype: Sales Invoice       # or report_name; on the vector's list
              rows: 1342
              company: Example Company
              columns: [posting_date, customer, items.item_code, items.base_net_amount]
              grain_doctype: Sales Invoice Item   # optional: one row per line
              period_from: "2025-01-01"           # optional
              period_to: "2025-12-31"
              days_old: 0                          # optional

    Raises ValueError on a malformed block."""
    raw = scenario.get("erp_files")
    if raw is None:
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("exports"), list):
        raise ValueError("erp_files: a mapping with an `exports` list")
    expect = raw.get("expect_file")
    if expect is not None and not isinstance(expect, bool):
        raise ValueError("erp_files.expect_file must be true or false")
    exports: list[StubExport] = []
    for n, e in enumerate(raw["exports"]):
        where = f"erp_files.exports[{n}]"
        if not isinstance(e, dict):
            raise ValueError(f"{where}: a mapping")
        if e.get("doctype") in EXPORT_DOCTYPES:
            kind, source = "doctype", e["doctype"]
        elif e.get("report_name") in EXPORT_REPORTS:
            kind, source = "report", e["report_name"]
        else:
            raise ValueError(f"{where}: doctype or report_name from the shared vector's sources")
        columns = e.get("columns")
        if not isinstance(columns, list) or not columns or not all(isinstance(c, str) and c for c in columns):
            raise ValueError(f"{where}.columns: a non-empty list of field names")
        rows = e.get("rows")
        if type(rows) is not int or rows < 0:
            raise ValueError(f"{where}.rows: a whole number")
        exports.append(StubExport(
            source=source, kind=kind, rows=rows, company=str(e.get("company") or ""), columns=list(columns),
            period_from=str(e.get("period_from") or ""), period_to=str(e.get("period_to") or ""),
            grain_doctype=e.get("grain_doctype") if isinstance(e.get("grain_doctype"), str) else None,
            days_old=int(e.get("days_old") or 0),
        ))
    if len(exports) > erpnext_caller.EXPORT_FIELDS_MAX:
        raise ValueError("erp_files.exports: too many")
    return FilesCase(exports, expect)


def files_check(case: FilesCase | None) -> dict[str, Any] | None:
    """Whether the turn made a file as ``expect_file`` says, or None when
    the scenario says nothing."""
    if case is None or case.expect_file is None:
        return None
    made = [c for c in case.calls if c.get("made")]
    return {"files_made": len(made), "ok": bool(made) == case.expect_file}
