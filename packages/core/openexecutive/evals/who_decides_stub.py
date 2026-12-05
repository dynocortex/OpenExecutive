"""A stand-in for oe_connector's who-decides reads in an eval's chat turn.

A chat or mcp scenario may give a ``who_decides`` block: what ERPNext's own
rules say about every team member the turn asks about, and what the asker
may open. The runner (``evals.runner.run_chat_turn``) then binds the case
(``integrations.erpnext_authority.eval_who_decides``) for that turn only and
registers ``who_decides_in_erp`` if this install's extensions don't, so:

- ``may_decide`` answers from the block, in the shared contract's shape
  (``tests/fixtures/erpnext/who_decides_vector.json``), echoing the call;
- the asker's check that they may open the DocType (``describe_doctype``)
  and the company's currency answer from the block too;
- the binding stands in for ``ERPNEXT_ROLE_READS`` and the caller key on
  that turn only, and nothing is signed or sent to ERPNext.

What the tool does with the answers (who is asked, in what order, the cap,
the reasons for the principal and names for anyone else, the wrapping as
ERPNext's content, the advice line) is the product's own code, unchanged.
The people asked are this install's own People team, as in the product: the
block says how ERPNext's rules answer for each of them, never who they are.

Shape::

    who_decides:
      decides: yes              # yes or no, for every team member asked
      reason: "holds Purchase Manager, ..."   # one line, ERPNext's words
      can_open: true            # optional: the asker may open the DocType
      currency: USD             # optional: the company's currency

The scenario's own ``expected_tool_calls`` says the turn must call
``who_decides_in_erp``.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

_YES_CODE = "rule_role"
_NO_CODE = "not_a_decider"
_NO_REASON = "holds no role ERPNext's rules let decide this"


@dataclass
class WhoDecidesCase:
    decides: str
    reason: str
    can_open: bool = True
    currency: str = "USD"
    # Each may_decide call the turn made, as its arguments (emails left out).
    calls: list[dict[str, Any]] = field(default_factory=list)

    def may_decide(self, arguments: dict[str, Any]) -> str:
        """As oe_connector answers: one verdict echoing the call."""
        self.calls.append({k: v for k, v in arguments.items() if k != "person"})
        yes = self.decides == "yes"
        return json.dumps({
            "decides": self.decides,
            "code": _YES_CODE if yes else _NO_CODE,
            "reason": self.reason if yes else _NO_REASON,
            "doctype": arguments["doctype"],
            "company": arguments["company"],
            "currency": self.currency,
            "amount": arguments.get("amount"),
            "action": arguments["action"],
        })

    def describe(self, doctype: str) -> str:
        """``describe_doctype`` for the asker: their DocType, or a refusal."""
        if not self.can_open:
            return json.dumps({"error": f"You do not have permission to read {doctype}."})
        return json.dumps({"doctype": doctype, "fields": []})

    def company(self, name: str) -> str:
        """The company's record, as far as its currency."""
        return json.dumps({"doctype": "Company", "name": name, "default_currency": self.currency})


def scenario_who_decides(scenario: dict[str, Any]) -> WhoDecidesCase | None:
    """The scenario's ``who_decides`` block, or None. Raises ValueError on a
    malformed block."""
    import re

    raw = scenario.get("who_decides")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("who_decides: a mapping")
    if raw.get("decides") not in ("yes", "no"):
        raise ValueError("who_decides.decides must be yes or no")
    reason = raw.get("reason")
    if not isinstance(reason, str) or not reason.strip() or "\n" in reason or len(reason) > 400:
        raise ValueError("who_decides.reason: one line of ERPNext's words, at most 400 characters")
    can_open = raw.get("can_open", True)
    if not isinstance(can_open, bool):
        raise ValueError("who_decides.can_open must be true or false")
    currency = raw.get("currency", "USD")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("who_decides.currency: a three-letter currency code")
    return WhoDecidesCase(raw["decides"], reason.strip(), can_open, currency)


def who_decides_check(case: WhoDecidesCase | None) -> dict[str, Any] | None:
    """How many people the turn's tool asked about, or None without the
    block. The scenario's ``expected_tool_calls`` holds the turn to the call."""
    if case is None:
        return None
    return {"asked": len(case.calls), "ok": True}
