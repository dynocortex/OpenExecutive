"""A meeting's one-pager from the ERP: the shape of oe_connector's
``party_brief`` and ``find_parties`` answers, and the one-pager built from a
``party_brief`` answer, all in code.

**The shape** is the shared contract's (oe_connector and this repo test the
same file, ``tests/fixtures/erpnext/party_brief_vector.json``). ``brief``
holds an answer to it exactly: the top-level keys, each section's own keys
for a customer or a supplier, the types and bounds of every value, the
withheld sections absent, and the party, its type and the company it was
asked for. Anything else is a failed read (``None``), never shown. A section
may be absent (withheld, or a DocType the person can't read, which
``not_shown`` names). ``parties`` does the same for ``find_parties``.

**The one-pager** (``one_pager``) is Markdown, in a fixed order:

1. the party's name, its kind and how it was found, then the company, how
   it was chosen, the currency and the day the figures are from;
2. the meeting's day and time, never its title;
3. each section that holds something, with its figures, periods and the
   documents' names;
4. what wasn't shown and why: the withheld sections, ``not_shown``, a
   list or count that stopped at its cap, and the other companies with
   this party's documents;

with the credit section, who decides on credit: the people with customer
credit authority in People, and the ERP's own role beside them.

**Wording.** Every word is fixed here: it states figures, each with its
company, currency and period, and never advises, rates or labels anyone
(explain, don't advise). The system is "the ERP". Every name the ERP sends
(the party's, a document's, a status) is untrusted text: one line, cut to
its bound, and set in an inline code span (``text``), which Markdown and
GFM never turn into a link, an image, HTML or emphasis, so it reads as text
and nothing else in the web chat (``packages/ui/scripts/partyBriefInert.test.mjs``
renders ``tests/fixtures/party_brief_inert.json`` the way the chat does).

**The check.** Before a brief is saved, every string the ERP sent
(``erp_text``) goes through the content check every other ERP read goes
through (``orchestrator.content_scan``); one it flags, or couldn't check,
makes no brief (``FLAGGED`` / ``UNCHECKED``).
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

PARTY_TYPES = ("Customer", "Supplier")
LIST_MAX = 5
FIND_MAX = 10
NAME_MAX = 140
TITLE_PARTY_MAX = 60
COMPANY_FROM = ("named", "latest_document", "only_company")
WITHHELD_REASONS = ("not_a_company", "restricted")
NOT_SHOWN_REASONS = ("cannot_read", "not_allowed")
# How the person found the party, as the one-pager says it.
PICKED_BY_YOU = "picked by you"

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_CURRENCY_RE = re.compile(r"[A-Z]{3}")
_OTHER_COMPANIES_MAX = 20


# --------------------------------------------------------------------------- #
# Values
# --------------------------------------------------------------------------- #


def _is_date(value: Any) -> bool:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _is_amount(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _is_text(value: Any, high: int = NAME_MAX) -> bool:
    return isinstance(value, str) and 0 < len(value) <= high


def _is_bool(value: Any) -> bool:
    return type(value) is bool


Check = Callable[[Any], bool]


def _maybe(check: Check) -> Check:
    return lambda value: value is None or check(value)


def _record(spec: dict[str, Check]) -> Check:
    """A dict with exactly ``spec``'s keys, each passing its check."""

    def check(value: Any) -> bool:
        return isinstance(value, dict) and set(value) == set(spec) and all(spec[k](value[k]) for k in spec)

    return check


def _rows(spec: dict[str, Check], high: int = LIST_MAX) -> Check:
    row = _record(spec)
    return lambda value: isinstance(value, list) and len(value) <= high and all(row(r) for r in value)


_DOC = _record({"name": _is_text, "valid_till": _is_date})
_LAST_ORDER = _maybe(_record({"date": _is_date, "total": _is_amount}))
_TRADE = _record({"last_order": _LAST_ORDER, "last_12_months": _is_amount, "previous_12_months": _is_amount})
_CONTRACTS = _record({
    "active": _is_count,
    "rows": _rows({"name": _is_text, "end_date": _maybe(_is_date), "fulfilment_status": _maybe(_is_text)}),
})

_CUSTOMER_SECTIONS: dict[str, Check] = {
    "owed": _record({
        "open": _is_count, "outstanding": _is_amount, "overdue": _is_count, "overdue_amount": _is_amount,
        "oldest_due": _maybe(_is_date),
        "largest_overdue": _rows({"name": _is_text, "due_date": _is_date, "outstanding": _is_amount}),
        "last_reminder": _maybe(_record({
            "name": _is_text, "posting_date": _is_date, "dunning_type": _maybe(_is_text),
        })),
    }),
    "orders": _record({
        "open": _is_count, "total": _is_amount, "late": _is_count,
        "soonest": _rows({
            "name": _is_text, "delivery_date": _maybe(_is_date), "status": _is_text, "total": _is_amount,
            "late": _is_bool,
        }),
        "saved_not_submitted": _is_count, "saved_amount": _is_amount,
    }),
    "deliveries": _record({
        "count": _is_count, "last_date": _maybe(_is_date), "credit_notes": _is_count,
        "credit_notes_total": _is_amount,
    }),
    "quotations": _record({
        "open": _is_count, "open_total": _is_amount, "soonest_to_lapse": _maybe(_DOC),
        "lapsed": _is_count, "lapsed_total": _is_amount, "latest_lapsed": _maybe(_DOC),
    }),
    "trade": _TRADE,
    "issues": _record({
        "open": _is_count, "oldest": _maybe(_is_date),
        "rows": _rows({
            "name": _is_text, "opening_date": _is_date, "priority": _maybe(_is_text),
            "issue_type": _maybe(_is_text),
        }),
    }),
    "contracts": _CONTRACTS,
    "credit": _record({
        "limit": _maybe(_is_amount), "owed": _is_amount,
        "share_used": _maybe(lambda v: _is_amount(v) and v >= 0),
        "with_saved_orders": _maybe(_is_amount), "bypassed": _is_bool, "decides": _maybe(_is_text),
        "record": _maybe(_record({
            "settled_invoices": _is_count, "paid_late": _is_count,
            "median_days_after_due": _maybe(_is_amount), "most_days_after_due": _maybe(_is_amount),
        })),
    }),
}

_SUPPLIER_SECTIONS: dict[str, Check] = {
    "owed": _record({
        "open": _is_count, "outstanding": _is_amount, "overdue": _is_count, "overdue_amount": _is_amount,
        "oldest_due": _maybe(_is_date),
    }),
    "orders": _record({
        "open": _is_count, "total": _is_amount, "late": _is_count,
        "soonest": _rows({
            "name": _is_text, "schedule_date": _maybe(_is_date), "status": _is_text, "total": _is_amount,
            "late": _is_bool,
        }),
    }),
    "deliveries": _record({
        "lines_late": _is_count, "lines_short": _is_count, "lines_rejected": _is_count,
        "open_lines_past_due": _is_count, "last_receipt": _maybe(_is_date),
    }),
    "quotations": _record({"open": _is_count}),
    "trade": _TRADE,
    "contracts": _CONTRACTS,
}

SECTIONS: dict[str, dict[str, Check]] = {"Customer": _CUSTOMER_SECTIONS, "Supplier": _SUPPLIER_SECTIONS}
_PERIODS: dict[str, frozenset[str]] = {
    "Customer": frozenset({"deliveries_from", "credit_notes_from", "lapsed_from", "trade_from", "record_from"}),
    "Supplier": frozenset({"record_from", "trade_from"}),
}
_TOP = frozenset({
    "party_type", "party", "title", "type", "company", "company_from", "currency", "as_of", "periods",
    "withheld", "not_shown", "other_companies", "truncated",
})


def brief(result: Any, *, party_type: str, party: str, company: str | None = None) -> dict[str, Any] | None:
    """``result`` when it is a ``party_brief`` answer of the shared shape for
    exactly this party (and company, when one was named), else None."""
    if not isinstance(result, dict) or party_type not in SECTIONS:
        return None
    sections = SECTIONS[party_type]
    keys = set(result)
    if not keys >= _TOP or keys - _TOP - set(sections):
        return None
    withheld = result["withheld"]
    held: set[str] = set()
    if withheld is not None:
        if not (
            isinstance(withheld, dict) and set(withheld) == {"sections", "reason"}
            and withheld["reason"] in WITHHELD_REASONS and isinstance(withheld["sections"], list)
            and all(isinstance(s, str) and s in sections for s in withheld["sections"])
        ):
            return None
        held = set(withheld["sections"])
    periods = result["periods"]
    if not (
        result["party_type"] == party_type and result["party"] == party
        and _is_text(result["title"]) and _is_text(result["type"]) and _is_text(result["company"])
        and result["company_from"] in COMPANY_FROM and isinstance(result["currency"], str)
        and _CURRENCY_RE.fullmatch(result["currency"]) and _is_date(result["as_of"])
        and isinstance(periods, dict) and set(periods) <= _PERIODS[party_type]
        and all(_is_date(v) for v in periods.values())
        and _is_bool(result["truncated"])
        and isinstance(result["other_companies"], list)
        and len(result["other_companies"]) <= _OTHER_COMPANIES_MAX
        and all(_is_text(c) for c in result["other_companies"])
        and isinstance(result["not_shown"], list)
        and all(
            isinstance(n, dict) and set(n) == {"doctype", "reason"} and _is_text(n["doctype"])
            and n["reason"] in NOT_SHOWN_REASONS
            for n in result["not_shown"]
        )
    ):
        return None
    if company is not None and (result["company"] != company or result["company_from"] != "named"):
        return None
    for name, check in sections.items():
        if name in result and (name in held or not check(result[name])):
            return None
    return result


@dataclass(frozen=True)
class Party:
    """One party ``find_parties`` found: its type, the ERP's name for it,
    its title and its kind (Company, Individual, …)."""

    party_type: str
    name: str
    title: str
    type: str


_FOUND = _record({
    "parties": _rows(
        {"party_type": lambda v: v in PARTY_TYPES, "name": _is_text, "title": _is_text, "type": _is_text},
        FIND_MAX,
    ),
    "truncated": _is_bool,
})


def parties(result: Any, *, party_type: str | None = None) -> tuple[list[Party], bool] | None:
    """The parties and ``truncated`` from a ``find_parties`` answer of the
    shared shape (each of ``party_type`` when it was asked for), else None."""
    if not _FOUND(result):
        return None
    found = [Party(p["party_type"], p["name"], p["title"], p["type"]) for p in result["parties"]]
    if party_type is not None and any(p.party_type != party_type for p in found):
        return None
    return found, bool(result["truncated"])


# --------------------------------------------------------------------------- #
# Text
# --------------------------------------------------------------------------- #

_BACKTICKS = re.compile(r"`+")
# What a name the ERP sent as nothing but control characters reads as.
NO_NAME = "(no name)"


def plain(value: Any, high: int = NAME_MAX) -> str:
    """Untrusted ERP text as one line: whitespace collapsed, control and
    format characters (bidi overrides among them) dropped, cut to ``high``."""
    text = "".join(ch for ch in str(value or "") if unicodedata.category(ch)[0] != "C" or ch in " \t\n")
    text = " ".join(text.split())
    return text if len(text) <= high else text[: high - 1].rstrip() + "…"


def text(value: Any, high: int = NAME_MAX) -> str:
    """Untrusted ERP text for the one-pager: ``plain``, as one inline code
    span. Its fence is one backtick longer than the longest run of backticks
    in it, so nothing in it can close the span (CommonMark), and it is
    padded with a space each side when it starts or ends with a backtick
    (the renderer takes one off each side again). Inside a code span nothing
    is Markdown: no link, autolink, GFM link literal (``www.``, ``https://``,
    an address), HTML, image or emphasis, so it reads as text and nothing
    else."""
    out = plain(value, high)
    if not out:
        return NO_NAME
    fence = "`" * (max((len(run) for run in _BACKTICKS.findall(out)), default=0) + 1)
    pad = " " if out[0] == "`" or out[-1] == "`" else ""
    return f"{fence}{pad}{out}{pad}{fence}"


# A summary's word that GFM could make a link of: a bare www. host, a
# scheme with something after its colon (https://, mailto:, xmpp:) or an
# address. Set as a code span, as the ERP's names are.
_LINKY = re.compile(r"www\.|[a-z][a-z0-9+.\-]*:[^\s]|@", re.I)
# Every other character Markdown could read as markup, escaped with a
# backslash (CommonMark escapes any ASCII punctuation this way).
_MARKUP = re.compile(r"([\\`*_\[\]()<>#+\-!|~{}&])")
SUMMARY_MAX = 1200
# Above the one-pager, in the same first message.
SUMMARY_LEAD = "**In short:**"


def summary_text(value: Any, high: int = SUMMARY_MAX) -> str:
    """A model's summary of the one-pager (``briefing.meeting_summary``) as
    one inert paragraph: ``plain`` (one line, control and format characters
    dropped, cut to ``high``); a word GFM could link (``www.``, a scheme, an
    address) or holding a backtick set as an inline code span (``text``);
    every other Markdown character escaped. So the model, which may repeat
    a name the ERP sent, never makes a link, an image, HTML, emphasis, a
    heading or a list in the web chat. Empty for empty text."""
    words: list[str] = []
    for word in plain(value, high).split(" "):
        if not word:
            continue
        if "`" in word or _LINKY.search(word):
            words.append(text(word, high))
        else:
            words.append(_MARKUP.sub(r"\\\1", word))
    return " ".join(words)


def with_summary(summary: str, one_pager: str) -> str:
    """The brief's first message: the summary (already ``summary_text``)
    under ``SUMMARY_LEAD``, then the one-pager as it is."""
    return f"{SUMMARY_LEAD} {summary}\n\n{one_pager}" if summary else one_pager


def erp_text(result: dict[str, Any]) -> str:
    """Every string the ERP sent in ``result`` (an answer that passed
    ``brief``), once each, one per line: what the content check reads, apart
    from the one-pager's own fixed words."""
    seen: dict[str, None] = {}

    def walk(value: Any) -> None:
        if isinstance(value, str):
            seen.setdefault(value, None)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(result)
    return "\n".join(seen)


def money(value: float, currency: str) -> str:
    return f"{currency} {value:,.2f}"


def day(value: str, *, weekday: bool = False) -> str:
    """"Nov 5, 2026" (or "Thu Nov 5, 2026") from an ISO date."""
    d = date.fromisoformat(value[:10])
    head = d.strftime("%a %b" if weekday else "%b")
    return f"{head} {d.day}, {d.year}"


def _moment(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def meeting_when(start: str, end: str) -> str:
    """"Thu Dec 3, 14:00–15:00", in the company's time, as the meeting's row
    gives it."""
    begin, finish = _moment(start), _moment(end)
    if begin is None:
        return ""
    when = f"{begin.strftime('%a %b')} {begin.day}, {begin.strftime('%H:%M')}"
    if finish is not None and finish != begin:
        when += f"–{finish.strftime('%H:%M')}"
    return when


def conversation_title(result: dict[str, Any], start: str) -> str:
    """"Brief: Example Customer Ltd · Thu Dec 3, 14:00"."""
    begin = _moment(start)
    when = f" · {begin.strftime('%a %b')} {begin.day}, {begin.strftime('%H:%M')}" if begin is not None else ""
    return f"Brief: {plain(result.get('title') or result.get('party'), TITLE_PARTY_MAX)}{when}"


def _n(count: int, one: str, many: str | None = None) -> str:
    return f"{count} {one if count == 1 else (many or one + 's')}"


# --------------------------------------------------------------------------- #
# The one-pager
# --------------------------------------------------------------------------- #

_KIND = {"Customer": "customer", "Supplier": "supplier"}
_COMPANY_FROM_WORDS = {
    "named": "the company you chose",
    "latest_document": "the company with its latest invoice or order",
    "only_company": "the one company you can read",
}
_SECTION_WORDS = {
    "owed": "what is owed", "orders": "orders", "deliveries": "deliveries and their record",
    "quotations": "quotations", "trade": "trade over 24 months", "issues": "issues",
    "contracts": "contracts", "credit": "credit",
}
_NOT_SHOWN_WORDS = {
    "cannot_read": "your access in the ERP doesn't include it",
    "not_allowed": "the ERP doesn't allow it here",
}
_WITHHELD_WORDS = {
    "not_a_company": "the party is a person or a partnership, not a company, so no record of how they "
    "pay, deliver or trade is shown",
    "restricted": "it is a total that includes records you can't see",
}


def _owed(s: dict[str, Any], party_type: str, cur: str) -> list[str]:
    if not (s["open"] or s["overdue"] or s.get("largest_overdue") or s.get("last_reminder")):
        return []
    what = "sales invoices" if party_type == "Customer" else "purchase invoices"
    head = "Owed to you" if party_type == "Customer" else "Owed by you"
    lines = [f"### {head}", f"- {_n(s['open'], 'open ' + what[:-1], 'open ' + what)}, "
             f"{money(s['outstanding'], cur)} outstanding today."]
    if s["overdue"]:
        oldest = f"; the oldest was due {day(s['oldest_due'])}" if s["oldest_due"] else ""
        lines.append(f"- {s['overdue']} of them overdue, {money(s['overdue_amount'], cur)}{oldest}.")
    for row in s.get("largest_overdue") or []:
        lines.append(
            f"- Overdue: {text(row['name'])}, due {day(row['due_date'])}, "
            f"{money(row['outstanding'], cur)} outstanding."
        )
    reminder = s.get("last_reminder")
    if reminder:
        kind = f" ({text(reminder['dunning_type'])})" if reminder["dunning_type"] else ""
        lines.append(f"- Last payment reminder: {text(reminder['name'])}{kind}, {day(reminder['posting_date'])}.")
    return lines


def _orders(s: dict[str, Any], party_type: str, cur: str) -> list[str]:
    saved = s.get("saved_not_submitted", 0)
    if not (s["open"] or saved):
        return []
    customer = party_type == "Customer"
    what = "sales order" if customer else "purchase order"
    due_key, due_words = ("delivery_date", "for delivery") if customer else ("schedule_date", "required by")
    done = "fully delivered" if customer else "fully received"
    lines = ["### Open orders", f"- {_n(s['open'], 'open ' + what)}, {money(s['total'], cur)} today."]
    if s["late"]:
        late = "1 of them is past its date" if s["late"] == 1 else f"{s['late']} of them are past their date"
        lines.append(f"- {late} and not {done}.")
    for row in s["soonest"]:
        when = f", {due_words} {day(row[due_key])}" if row[due_key] else ""
        late = " (past its date)" if row["late"] else ""
        lines.append(f"- {text(row['name'])}{when}, {text(row['status'])}, {money(row['total'], cur)}{late}.")
    if saved:
        lines.append(
            f"- {_n(saved, 'order')} saved and not yet submitted, {money(s['saved_amount'], cur)}."
        )
    return lines


def _since(periods: dict[str, str], key: str) -> str:
    return f" since {day(periods[key])}" if key in periods else ""


def _deliveries(s: dict[str, Any], party_type: str, cur: str, periods: dict[str, str]) -> list[str]:
    if party_type == "Customer":
        if not (s["count"] or s["credit_notes"]):
            return []
        last = f", the last on {day(s['last_date'])}" if s["last_date"] else ""
        lines = ["### Deliveries", f"- {_n(s['count'], 'delivery note')}{_since(periods, 'deliveries_from')}{last}."]
        if s["credit_notes"]:
            lines.append(
                f"- {_n(s['credit_notes'], 'credit note')}{_since(periods, 'credit_notes_from')}, "
                f"{money(s['credit_notes_total'], cur)}."
            )
        return lines
    counts = (s["lines_late"], s["lines_short"], s["lines_rejected"], s["open_lines_past_due"])
    if not (any(counts) or s["last_receipt"]):
        return []
    lines = [
        "### Deliveries",
        f"- Received{_since(periods, 'record_from')}: {_n(s['lines_late'], 'line')} late, "
        f"{s['lines_short']} short, {s['lines_rejected']} rejected.",
        f"- {_n(s['open_lines_past_due'], 'open line')} past {'its' if s['open_lines_past_due'] == 1 else 'their'} date today.",
    ]
    if s["last_receipt"]:
        lines.append(f"- Last receipt {day(s['last_receipt'])}.")
    return lines


def _quotations(s: dict[str, Any], party_type: str, cur: str, periods: dict[str, str]) -> list[str]:
    if party_type == "Supplier":
        return ["### Quotations", f"- {_n(s['open'], 'open supplier quotation')} today."] if s["open"] else []
    if not (s["open"] or s["lapsed"]):
        return []
    lines = ["### Quotations"]
    if s["open"]:
        soonest = s["soonest_to_lapse"]
        lapse = (
            f"; the first to lapse is {text(soonest['name'])}, valid till {day(soonest['valid_till'])}"
            if soonest else ""
        )
        lines.append(f"- {_n(s['open'], 'open quotation')}, {money(s['open_total'], cur)}{lapse}.")
    if s["lapsed"]:
        latest = s["latest_lapsed"]
        last = (
            f"; the latest {text(latest['name'])}, valid till {day(latest['valid_till'])}" if latest else ""
        )
        lines.append(
            f"- {_n(s['lapsed'], 'quotation')} lapsed{_since(periods, 'lapsed_from')}, "
            f"{money(s['lapsed_total'], cur)}{last}."
        )
    return lines


def _trade(s: dict[str, Any], party_type: str, cur: str, as_of: str) -> list[str]:
    if not (s["last_order"] or s["last_12_months"] or s["previous_12_months"]):
        return []
    what = "sales" if party_type == "Customer" else "purchase"
    lines = ["### Trade"]
    if s["last_order"]:
        lines.append(f"- Last order {day(s['last_order']['date'])}, {money(s['last_order']['total'], cur)}.")
    lines.append(
        f"- Invoiced ({what} invoices, returns netted) in the 12 months to {day(as_of)}: "
        f"{money(s['last_12_months'], cur)}; in the 12 months before: {money(s['previous_12_months'], cur)}."
    )
    return lines


def _issues(s: dict[str, Any]) -> list[str]:
    if not s["open"]:
        return []
    oldest = f", the oldest opened {day(s['oldest'])}" if s["oldest"] else ""
    lines = ["### Open issues", f"- {_n(s['open'], 'open issue')} today{oldest}."]
    for row in s["rows"]:
        bits = [f"opened {day(row['opening_date'])}"]
        if row["priority"]:
            bits.append(f"priority {text(row['priority'])}")
        if row["issue_type"]:
            bits.append(f"type {text(row['issue_type'])}")
        lines.append(f"- {text(row['name'])}: {', '.join(bits)}.")
    return lines


def _contracts(s: dict[str, Any]) -> list[str]:
    if not (s["active"] or s["rows"]):
        return []
    lines = ["### Contracts", f"- {_n(s['active'], 'active contract')} today."]
    for row in s["rows"]:
        bits = [f"ends {day(row['end_date'])}" if row["end_date"] else "no end date"]
        if row["fulfilment_status"]:
            bits.append(f"fulfilment {text(row['fulfilment_status'])}")
        lines.append(f"- {text(row['name'])}: {', '.join(bits)}.")
    return lines


def _credit(s: dict[str, Any], cur: str, periods: dict[str, str], decides_people: str) -> list[str]:
    lines = ["### Credit"]
    if s["limit"] is not None:
        share = f" ({s['share_used'] * 100:.1f}% of the limit)" if s["share_used"] is not None else ""
        lines.append(f"- Credit limit {money(s['limit'], cur)}; the ERP counts {money(s['owed'], cur)} against it today{share}.")
    else:
        lines.append(f"- No credit limit is set; the ERP counts {money(s['owed'], cur)} owed today.")
    if s["with_saved_orders"] is not None:
        lines.append(f"- With the orders saved and not yet submitted: {money(s['with_saved_orders'], cur)}.")
    if s["bypassed"]:
        lines.append("- The ERP's credit check is bypassed for this customer.")
    record = s["record"]
    if record:
        paid = (
            f"- Invoices settled{_since(periods, 'record_from')}: {record['settled_invoices']}; "
            f"paid after their due date: {record['paid_late']}"
        )
        if record["median_days_after_due"] is not None and record["most_days_after_due"] is not None:
            paid += (
                f" (days after the due date: median {record['median_days_after_due']:g}, "
                f"most {record['most_days_after_due']:g})"
            )
        lines.append(paid + ".")
    role = f"; in the ERP, the {text(s['decides'])} role decides" if s["decides"] else ""
    lines.append(f"- Decisions on credit are for {decides_people}{role}.")
    return lines


def one_pager(
    result: dict[str, Any], *, start: str, end: str, found: str = PICKED_BY_YOU, decides_people: str = "",
) -> str:
    """The one-pager for a ``party_brief`` answer that passed ``brief``, for
    the meeting from ``start`` to ``end`` (its row's times; never its
    title). ``found`` says how the party was found; ``decides_people`` who
    holds customer credit authority in People (shown with the credit
    section)."""
    party_type = result["party_type"]
    cur = result["currency"]
    periods = result["periods"]
    as_of = result["as_of"]
    kind = _KIND[party_type]
    head = [
        f"## {text(result['title'])}",
        "",
        f"A {kind} in the ERP ({text(result['type'])}), {found}. Figures for {text(result['company'])} "
        f"({_COMPANY_FROM_WORDS[result['company_from']]}), in {cur}, as of {day(as_of, weekday=True)}.",
    ]
    when = meeting_when(start, end)
    if when:
        head.append(f"For your meeting on {when}.")
    body: list[str] = []
    sections: list[list[str]] = []
    if "owed" in result:
        sections.append(_owed(result["owed"], party_type, cur))
    if "orders" in result:
        sections.append(_orders(result["orders"], party_type, cur))
    if "deliveries" in result:
        sections.append(_deliveries(result["deliveries"], party_type, cur, periods))
    if "quotations" in result:
        sections.append(_quotations(result["quotations"], party_type, cur, periods))
    if "trade" in result:
        sections.append(_trade(result["trade"], party_type, cur, as_of))
    if "issues" in result:
        sections.append(_issues(result["issues"]))
    if "contracts" in result:
        sections.append(_contracts(result["contracts"]))
    if "credit" in result:
        sections.append(_credit(result["credit"], cur, periods, decides_people or "your credit controller"))
    for lines in sections:
        if lines:
            body += ["", *lines]
    if not body:
        body = ["", f"Nothing is open with them in the ERP for {text(result['company'])} today."]
    gaps: list[str] = []
    withheld = result["withheld"]
    if withheld:
        names = ", ".join(_SECTION_WORDS.get(s, s) for s in withheld["sections"])
        gaps.append(f"- Left out: {names}, since {_WITHHELD_WORDS[withheld['reason']]}.")
    for gap in result["not_shown"]:
        gaps.append(f"- Not shown: {text(gap['doctype'])}, since {_NOT_SHOWN_WORDS[gap['reason']]}.")
    if result["truncated"]:
        gaps.append(f"- Some lists show only their first {LIST_MAX} rows, and counts stop at 500.")
    if result["other_companies"]:
        others = ", ".join(text(c) for c in result["other_companies"])
        gaps.append(f"- This {kind} also has documents with {others}, not counted here.")
    if gaps:
        body += ["", "### Not shown here", *gaps]
    return "\n".join(head + body) + "\n"


# --------------------------------------------------------------------------- #
# Refusals in plain words
# --------------------------------------------------------------------------- #

NOT_SHARED = "The ERP doesn't share briefs here yet."
# The content check of what the ERP sent (``erp_text``) flagged it, or
# couldn't check it: no brief is made.
FLAGGED = "The ERP's answer for this party had text in it that looked like instructions, so no brief was made."
UNCHECKED = "The ERP's answer couldn't be checked just now, so no brief was made. Try again in a moment."
_REFUSALS: tuple[tuple[str, str, str], ...] = (
    # oe_connector's own words (the shared vector's refusals), then the gateway's.
    ("are off on this site", "erp_off", "The ERP doesn't share briefs here."),
    ("are a person's own reads", "not_a_person", "The ERP answers this only to your own sign-in."),
    ("of that name that this", "unknown_party", "The ERP has no {kind} of that name that you can read."),
    ("does not exist or", "unknown_company", "That company isn't in the ERP, or you can't read it."),
    ("no company readable by", "no_company",
     "None of the companies you can read in the ERP has this party's documents."),
    ("takes party_type", "bad_request", "The ERP didn't take that request."),
    ("takes text of", "bad_request", "The ERP didn't take that search."),
    ("no erpnext user", "no_erp_user", "The ERP has no user with your email, so it can't answer as you."),
    ("not pinned", "not_shared", NOT_SHARED),
    ("has not pinned", "not_shared", NOT_SHARED),
    ("description or schema this install has not", "not_shared", NOT_SHARED),
    ("doesn't use this erpnext tool", "not_shared", NOT_SHARED),
)


def refusal(said: str, *, party_type: str | None = None) -> tuple[str, str]:
    """``(code, message)`` for a refusal: fixed words matched on what was
    said, never the ERP's own text, which names its system."""
    low = (said or "").lower()
    for needle, code, message in _REFUSALS:
        if needle in low:
            return code, message.format(kind=_KIND.get(party_type or "", "party"))
    return "erp_refused", "The ERP didn't answer that just now. Try again in a moment."


__all__ = [
    "FLAGGED",
    "LIST_MAX",
    "NOT_SHARED",
    "NO_NAME",
    "PARTY_TYPES",
    "PICKED_BY_YOU",
    "SECTIONS",
    "SUMMARY_LEAD",
    "UNCHECKED",
    "Party",
    "brief",
    "conversation_title",
    "erp_text",
    "meeting_when",
    "one_pager",
    "parties",
    "plain",
    "refusal",
    "summary_text",
    "text",
    "with_summary",
]
