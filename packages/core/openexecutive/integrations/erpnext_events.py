"""``POST /webhook/erpnext/events`` — alerts ERPNext raises on its own.

ERPNext phase 3 (design: oe_connector's ``docs/erpnext-integration.md``,
"ERPNext pushes events"). oe_connector checks its business rules (an
overdue receivable, stock below its reorder level on a top-selling item, a
purchase invoice far above the supplier's usual size) and posts what it
finds here; each event goes through the alerts pipeline's triage like any
inbound message.

**Who is speaking.** The site itself, with the key it signs the panel with
(``oe_connector_panel_private_key``; ``ERPNEXT_PANEL_PUBLIC_KEYS`` here):
the same ``v1.<payload>.<signature>`` assertion over the exact body, but for
``AUDIENCE`` and naming no one (``sub`` is ""), so a panel assertion is no
good here and this one is no good there.

**Who sees it.** oe_connector computes the events as its read-only service
user, whose view is wider than most people's in ERPNext, so every alert is
private to the principal (``AlertEvent.private``): on their board only,
never broadcast or pushed to anyone else, as ERPNext's figures are in chat
without per-person access. Each event names its rule and its document, and
``dedup_hint`` keeps one open alert per rule and document.

The event text is ERPNext's data, partly written by outsiders (a customer's
name), and reaches triage as the body of an inbound event, as an email's
does. Fields are length-capped and the kinds are a fixed list.

**A suggested draft** (phase 4b): a stock or overdue-receivable event may
carry ``suggest``, the draft ERPNext's own fields make for it. It never
reaches triage: ``erpnext_alert_drafts.remember`` keeps a well-formed one by
the alert's ref, for the principal's "Prepare" button.

**What moved** (finance extras): any event but a credit card's
(``CREDIT_KINDS``, code's and ERPNext's words alone) may carry ``evidence``,
the records behind it in a fixed shape. It never reaches triage either:
``erpnext_evidence.remember`` keeps a well-formed one by the alert's ref, for
the alert's card, and drops the rest; the event is kept either way.

**Readers** (oe_connector's alert readers): a kind both apps list
(``ERPNEXT_NAMED_KINDS`` here, ``oe_connector_alert_readers`` there) may name
the ERPNext users it is for (``for_users``, User IDs, read by address
through the event's ``users`` where it has one: ``_for_users``). oe_connector sends the
principal's event with everything, and one more event per group of readers
who may read the same rows, marked ``readers_only``, with the principal's key,
that group's rows as evidence and, where a reader's reach is narrowed, its
totals withheld. A group's event becomes a copy of its own for the team
members its users are (``alerts.models.READERS_ONLY_TAG``), never routed to
the principal; with no team member among them, or a kind this install doesn't
list, it is dropped whole, never given to the principal instead. Its
``suggest`` is ignored: Prepare reads the principal's event's, by ref.
"""
from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from collections import deque
from datetime import date
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from openexecutive.api.caller import CallerKeysError, JtiLedger
from openexecutive.integrations import erpnext_panel
from openexecutive.integrations.erpnext_panel import (
    PanelRefused,
    panel_keys,
    verify_panel_assertion,
)

logger = logging.getLogger(__name__)

router = APIRouter()

PATH = "/webhook/erpnext/events"
ASSERTION_HEADER = erpnext_panel.ASSERTION_HEADER
# Kept in step with oe_connector/alerts.py.
AUDIENCE = "openexecutive-erpnext-events"

# The rules oe_connector checks, and what each is about, for triage.
KINDS: dict[str, str] = {
    "overdue_receivable": "an overdue customer invoice",
    "stock_below_reorder": "stock below its reorder level on a top-selling item",
    "large_purchase_invoice": "a purchase invoice far above the supplier's usual size",
    "budget_exceeded": "a budget line whose actual this fiscal year is above its budget",
    "weekly_margin_drop": "last week's gross margin well below the weeks before it",
    "stalled_repost": "stock reposts that failed or stopped moving, so stock values are not up to date",
    "credit_hold": "a sales order over its customer's credit limit, waiting as a draft",
    # One a day per site, only when one of ERPNext's own scheduled jobs
    # failed overnight or a result looks wrong; what it found comes as
    # evidence (erpnext_evidence), never in the text.
    "overnight_postings": (
        "ERPNext's unattended overnight postings, where a scheduled job failed or a result looks wrong"
    ),
    # A submitted purchase invoice pricing items well above their average on
    # the company's purchase invoices of the months before; keyed by it.
    "purchase_price_rise": "a purchase invoice pricing items well above what they usually cost",
    # Yesterday's valuation rate of an item in a warehouse moving well up or
    # down; keyed by a hash of company, item and warehouse, once a month.
    "valuation_jump": "an item's valuation rate in a warehouse moving sharply in one day",
    # The company's books checked daily, one event per company and
    # check that finds something, keyed "{company}:{check}", its records as
    # evidence (erpnext_evidence); private to the principal like every kind.
    "books_health": (
        "the company's books checked daily: stock on hand valued at zero, stock below zero, a temporary "
        "opening account still holding a balance, or stock value and stock accounts that don't agree"
    ),
    # A customer close to its credit limit, daily or as a draft order
    # is saved, before credit_hold holds an order; the same readers.
    "credit_near_limit": (
        "a customer close to its credit limit: what ERPNext counts as owed, open orders and deliveries not yet "
        "billed, at or near the share of the limit the site watches for"
    ),
    # A manual journal matching one of oe_connector's fixed review
    # rules, one card a journal (keyed by its name), past ten a company a run
    # one "more" card (keyed by the day and a hash of the company). Written
    # by code, never triaged (``_journal_card``); the principal's alone.
    "unusual_journal": (
        "a manual journal that matched one of the fixed review rules: an income, bank or cash account, a round "
        "amount, a day off, a hardly used account, dated back, or a quick reversal"
    ),
    # Weekly, per company with a floor set: the lowest week of oe_connector's
    # Cash Outlook report under it; keyed {company}:{ISO week}. It is about a
    # report, not one document, so Home opens nothing (RECORD_DOCTYPES).
    "cash_low_point": "the cash outlook from today's records falling under the floor the company set",
}
# The kinds whose event may name who it is for (``for_users``): the ERPNext
# users oe_connector checked can read everything the text says. Each is
# matched to an active team member on People by email or alias; the alert
# stays private and reaches only them and the principal
# (alerts.models.named_people), or, for a reader group's event, only them.
# Any other kind's list is ignored, and its readers_only event dropped. This
# install's own list is ``ERPNEXT_NAMED_KINDS`` (``named_kinds``).
# A credit card's action line, written by code for its every reader: the
# figures are ERPNext's and who decides is named; nothing recommends a limit
# (explain, don't advise). Triage's own suggestion never reaches these cards.
CREDIT_ACTION = (
    "Who decides: whoever holds customer credit authority in ERPNext. These are ERPNext's figures; "
    "nothing here recommends a limit."
)
CREDIT_KINDS = frozenset({"credit_hold", "credit_near_limit"})
# An unusual journal's action line, written by code: who decides, and that a
# rule matching is a reason to look, never a finding.
JOURNAL_ACTION = (
    "Who decides: you, or whoever you ask to review the books. A rule matching is a reason to look at a "
    "journal, not a finding."
)
# Kinds whose title is checked against an exact shape, whole, never cut.
EXACT_TITLE_KINDS = frozenset({"books_health", "credit_near_limit", "unusual_journal"})
MAX_NAMED = 5
_MAX_USER = 254
# The alerts pipeline triages 60 events a minute from every source together
# (pipeline._rate_limited) and drops the rest. ERPNext gets a third of that,
# and a 429 when it is full, so oe_connector retries rather than losing them
# and other sources keep room.
MAX_EVENTS = 20
EVENTS_PER_MINUTE = 20
EVENTS_PER_HOUR = 300
MAX_BODY_BYTES = 128 * 1024

# A document name, or item@warehouse.
_KEY_RE = re.compile(r"[\w .,:/()&'+@-]{1,140}")
_MAX_TITLE = 200
_MAX_TEXT = 1500
# overnight_postings reads ERPNext's error and job logs, so only its fixed
# shape is taken: the day's key and a title of counts. Its own text is
# dropped and the title stands for it, so nothing from a log can reach triage
# or the alert even if the site's rule ever sent it.
_OVERNIGHT_KEY_RE = re.compile(r"overnight:\d{4}-\d{2}-\d{2}")
# valuation_jump is keyed by a hash of its company, item and warehouse
# (oe_connector's movements.py), so names with colons or odd characters
# neither collide nor fall outside _KEY_RE; any other key is dropped.
_VALUATION_KEY_RE = re.compile(r"valuation_jump:[0-9a-f]{24}")
# books_health's four checks and the title oe_connector gives each
# (oe_connector alerts.books_health, data_quality): its title is the check's
# then " in " and the company its key names. Kept in step with oe_connector.
BOOKS_HEALTH_CHECKS: dict[str, str] = {
    "stock_without_value": "Stock on hand valued at zero",
    "negative_stock": "Stock below zero",
    "open_temporary_opening": "Opening balances left on a temporary account",
    "stock_account_drift": "Stock value and stock accounts that don't agree",
}
_BOOKS_HEALTH_KEY_RE = re.compile(r"(.+):(" + "|".join(BOOKS_HEALTH_CHECKS) + r")")
# credit_near_limit, as agreed with oe_connector: keyed by a hash of
# company and customer (so no name is in its key), with the draft order's
# name on a save; titled in one of two fixed sentences, the customer's own
# name in it, a whole percent.
_CREDIT_NEAR_KEY_RE = re.compile(r"credit_near:[0-9a-f]{24}(?::(?P<order>[A-Za-z0-9-]{1,40}))?")
_CREDIT_NEAR_DAILY_RE = re.compile(r"(?P<who>.+) is at (?P<pct>[1-9][0-9]{0,2})% of its credit limit")
_CREDIT_NEAR_SAVE_RE = re.compile(
    r"With (?P<order>[A-Za-z0-9-]{1,40}), (?P<who>.+) would be at (?P<pct>[1-9][0-9]{0,2})% of its credit limit"
)
# unusual_journal, as agreed with oe_connector: a journal card keyed
# by the journal's name (no colon), titled with that name and how many of
# the six rules it matched; a "more" card keyed by the day and a hash of the
# company, titled with how many more and the company's own name.
_JOURNAL_TITLE_RE = re.compile(r"Journal (?P<name>.+) matches (?:1 review rule|[2-6] review rules)")
_JOURNAL_MORE_KEY_RE = re.compile(r"more:(?P<day>[0-9]{4}-[0-9]{2}-[0-9]{2}):[0-9a-f]{24}")
_JOURNAL_MORE_TITLE_RE = re.compile(
    r"(?:1 more manual journal|(?:[2-9]|[1-9][0-9]{1,4}) more manual journals) matched review rules in (?P<company>.+)"
)
_OVERNIGHT_TITLE_RE = re.compile(r"Overnight: (?:\d{1,4} failed(?:, \d{1,4} to check)?|\d{1,4} to check)")

# The readers the pipeline ends a named alert's key with, or a reader
# group's copy's (alerts.pipeline).
_READERS_RE = re.compile(r":(?:named|readers):[0-9,]+\Z")

_ledger = JtiLedger()
_recent: deque[float] = deque()


# Kinds that are the principal's alone whatever ERPNEXT_NAMED_KINDS lists: an
# unusual journal is for the principal to look at, never a reader group's.
PRINCIPAL_ONLY_KINDS = frozenset({"unusual_journal"})


def named_kinds() -> frozenset[str]:
    """The kinds whose events may name readers on this install:
    ``ERPNEXT_NAMED_KINDS``, of the kinds there are, never one of the
    ``PRINCIPAL_ONLY_KINDS``. A kind names readers only when oe_connector
    lists it too. Settings that can't be read name none."""
    from openexecutive.config import get_settings

    try:
        listed = get_settings().erpnext_named_kinds
    except Exception:
        logger.exception("erpnext events: couldn't read ERPNEXT_NAMED_KINDS; no kind names readers")
        return frozenset()
    return (frozenset(listed) & frozenset(KINDS)) - PRINCIPAL_ONLY_KINDS


def _room(count: int, now: float) -> bool:
    """Whether ``count`` more events fit this minute and this hour; if so,
    they are counted."""
    while _recent and now - _recent[0] > 3600:
        _recent.popleft()
    last_minute = sum(1 for t in _recent if now - t <= 60)
    if last_minute + count > EVENTS_PER_MINUTE or len(_recent) + count > EVENTS_PER_HOUR:
        return False
    _recent.extend([now] * count)
    return True


# The ERPNext document each rule's event is about, from its key (oe_connector
# alerts.py), for Home's Open (``record_for``). A budget line or a week's
# margin names a report, not one document, so those rules open nothing.
def _record_name(kind: str, key: str) -> str:
    if kind == "stock_below_reorder":
        return key.split("@", 1)[0]
    if kind == "stalled_repost":
        return key.rsplit(":", 1)[-1]
    if kind == "unusual_journal" and ":" in key:
        # A "more" card lists journals; it opens none.
        return ""
    return key


RECORD_DOCTYPES: dict[str, str] = {
    "overdue_receivable": "Sales Invoice",
    "large_purchase_invoice": "Purchase Invoice",
    "purchase_price_rise": "Purchase Invoice",
    "stock_below_reorder": "Item",
    "stalled_repost": "Repost Item Valuation",
    "unusual_journal": "Journal Entry",
}


def record_for(alert: Any) -> dict[str, str] | None:
    """``{"doctype", "name"}`` of the ERPNext document ``alert`` is about,
    for Home's Open; None for any other alert, or a rule without one.
    Only an alert of source ``erpnext`` counts, which the model's
    ``create_alert`` may not use (``alert_tools.RESERVED_SOURCES``): this
    module's events, whose ``dedup_key`` is ``private:erpnext:<kind>:<key>`` (a
    named one adds ``:named:<ids>``),
    and a demo bundle's alerts (``cli.demo_reset``), shown to demo people and
    so not private, as ``erpnext:<kind>:<key>``. It names a record only;
    ERPNext decides whether the person may open it."""
    if getattr(alert, "source", None) != "erpnext":
        return None
    ref = getattr(alert, "dedup_key", "") or ""
    if ref.startswith("private:"):
        # Its readers, if any, aren't part of the document's name.
        ref = _READERS_RE.sub("", ref[len("private:"):], count=1)
    prefix, kind, key = (ref.split(":", 2) + ["", ""])[:3]
    if prefix != "erpnext" or kind not in RECORD_DOCTYPES or not _KEY_RE.fullmatch(key):
        return None
    name = _record_name(kind, key).strip()
    return {"doctype": RECORD_DOCTYPES[kind], "name": name} if name else None


def _text(value: Any, cap: int) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:cap]


def parse_events(data: Any) -> list[dict[str, Any]]:
    """The well-formed events in ``data``; raises ``ValueError`` when it is
    not ``{"events": [...]}`` or holds too many. A single malformed event is
    skipped, not the batch."""
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        raise ValueError("expected {\"events\": [...]}")
    if len(data["events"]) > MAX_EVENTS:
        raise ValueError(f"at most {MAX_EVENTS} events per request")
    naming = named_kinds()
    events: list[dict[str, Any]] = []
    for raw in data["events"]:
        if not isinstance(raw, dict):
            continue
        kind, key = raw.get("kind"), raw.get("key")
        title, text = _text(raw.get("title"), _MAX_TITLE), _text(raw.get("text"), _MAX_TEXT)
        # A key ending as a named alert's or a group's readers would read as
        # theirs (``_READERS_RE``), and one holding ":named:" as another
        # alert's named copy (integrations.erpnext_keep_up), so neither is
        # taken.
        if (
            kind not in KINDS or not isinstance(key, str) or not _KEY_RE.fullmatch(key) or not title
            or _READERS_RE.search(key) or ":named:" in key
        ):
            # Logged by kind only: a key built from names (an item, a warehouse)
            # that isn't in the shape would otherwise vanish without a trace.
            logger.warning("erpnext events: dropped an event not in the shape kind=%s", repr(kind)[:40])
            continue
        if kind == "overnight_postings":
            if not _OVERNIGHT_KEY_RE.fullmatch(key) or not _OVERNIGHT_TITLE_RE.fullmatch(title):
                logger.warning("erpnext events: an overnight_postings event not in its fixed shape was dropped")
                continue
            text = ""
        if kind == "valuation_jump" and not _VALUATION_KEY_RE.fullmatch(key):
            logger.warning("erpnext events: a valuation_jump event not keyed by its hash was dropped")
            continue
        if kind in EXACT_TITLE_KINDS and len(_text(raw.get("title"), _MAX_TEXT)) > _MAX_TITLE:
            # Checked whole: a title cut to fit could match its shape and
            # say another figure than the one sent.
            logger.warning("erpnext events: an event with a title too long for its shape was dropped kind=%s", kind)
            continue
        if kind == "books_health" and not _books_health_shape(key, title):
            logger.warning("erpnext events: a books_health event not in its shape was dropped")
            continue
        if kind == "credit_near_limit" and not _credit_near_shape(key, title):
            logger.warning("erpnext events: a credit_near_limit event not in its shape was dropped")
            continue
        if kind == "unusual_journal":
            # Hidden characters (control, format, direction) are taken out,
            # never a reason to drop: an account's own name could carry one.
            # Taken out before the text's cap, so padding can't push its
            # rules out of what is kept.
            title = _unhidden(title)
            raw_text = raw.get("text")
            text = _text(_unhidden(raw_text), _MAX_TEXT) if isinstance(raw_text, str) else ""
        if kind == "unusual_journal" and not (_journal_shape(key, title) and _journal_plain(key, title)):
            logger.warning("erpnext events: an unusual_journal event not in its shape was dropped")
            continue
        readers_only = raw.get("readers_only") is True
        for_users = _for_users(raw.get("for_users"), raw.get("users", _NO_USERS)) if kind in naming else []
        if readers_only and not for_users:
            # A reader group's event this install may not name anyone for:
            # dropped whole, its evidence with it, never the principal's.
            logger.warning("erpnext events: dropped a readers_only event that names no one here kind=%s", kind)
            continue
        # The draft it suggests, if any: kept as sent, checked by
        # erpnext_alert_drafts.remember before it is stored. Never a reader
        # group's: Prepare reads the principal's event's, by ref.
        events.append({
            # A code-written card suggests nothing (oe_connector sends none).
            "kind": kind, "key": key, "title": title, "text": text,
            "suggest": None if readers_only or kind == "unusual_journal" else raw.get("suggest"),
            # The records behind it, if any: checked by erpnext_evidence.remember
            # and never part of the text triage reads.
            # A credit card is code's and ERPNext's words alone: no rows.
            "evidence": None if kind in CREDIT_KINDS else raw.get("evidence"),
            "for_users": for_users,
            "readers_only": readers_only,
            # The kinds ERPNext keeps up (integrations.erpnext_keep_up): the
            # seq from the counter its updates carry, and the figures an
            # update says it was; checked by erpnext_keep_up.raised.
            "seq": raw.get("seq"),
            "figures": raw.get("figures"),
        })
    return events


def _books_health_shape(key: str, title: str) -> bool:
    """A books_health event's key names one of the four checks after its
    company, and its title is exactly that check's own words and the same
    company, as oe_connector builds it (folded as every title is here). A
    company name the site's mask would change in the title, or one too long
    for the key, is dropped: it fails closed."""
    match = _BOOKS_HEALTH_KEY_RE.fullmatch(key)
    if match is None:
        return False
    company, check = match.group(1), match.group(2)
    if not company.strip() or company != company.strip():
        # ERPNext strips a document's name: a company of spaces, or with
        # spaces at its edges, is not one.
        return False
    return title == _text(f"{BOOKS_HEALTH_CHECKS[check]} in {company}", _MAX_TITLE)


def _credit_near_shape(key: str, title: str) -> bool:
    """A credit_near_limit event's key is its hash (and, on a draft's save,
    the order), and its title the matching sentence: "is at" for the daily
    check, "With <the same order>, ... would be at" on a save."""
    keyed = _CREDIT_NEAR_KEY_RE.fullmatch(key)
    if keyed is None:
        return False
    order = keyed.group("order")
    said = (_CREDIT_NEAR_SAVE_RE if order else _CREDIT_NEAR_DAILY_RE).fullmatch(title)
    if said is None or (order and said.group("order") != order):
        return False
    who = said.group("who")
    return bool(who.strip()) and who == who.strip()


def _unhidden(text: str) -> str:
    """``text`` without control, format or direction characters, which
    could mirror or hide an unusual journal's figures on its card."""
    kept = "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf", "Cs"))
    return " ".join(kept.split())


def _journal_plain(key: str, title: str) -> bool:
    """A journal card's title is shown as sent (``_inert`` leaves it
    unchanged), so the name on the card and in Ask why is the journal Open
    opens; and unchanged by NFKC, as Ask why's seed shows it ("ＪＶ-1"
    would read as another journal, "JV-1")."""
    return ":" in key or (_inert(title) == title and unicodedata.normalize("NFKC", title) == title)


def _journal_shape(key: str, title: str) -> bool:
    """An unusual_journal event is a journal card, keyed by the journal its
    title names, or a "more" card, keyed by a real day and the company's
    hash and titled with the company, no spaces at its edges."""
    if ":" not in key:
        said = _JOURNAL_TITLE_RE.fullmatch(title)
        return said is not None and said.group("name") == key
    keyed = _JOURNAL_MORE_KEY_RE.fullmatch(key)
    said = _JOURNAL_MORE_TITLE_RE.fullmatch(title)
    if keyed is None or said is None:
        return False
    try:
        date.fromisoformat(keyed.group("day"))
    except ValueError:
        return False
    company = said.group("company")
    return bool(company.strip()) and company == company.strip()


# What makes a customer's own words inert in a card and a chat message:
# links masked; Slack's <url|text> and <!channel>, a Markdown link's "](",
# and @-mentions broken. Brackets, underscores and the rest stay, and < and
# > read as ‹ ›, so figures read as sent.
_LINKISH = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_MENTION = re.compile(r"(?<![\w.])@(?=\w)")
# A bare domain, with or without a path ("pay-acme.example/refund", an IDN
# too), which Slack and Telegram link on their own: its dots become "․"
# (U+2024). The last label is letters only, so a figure ("1,200.00") stays.
_DOMAINISH = re.compile(r"\b[\w-]+(?:\.[\w-]+)*\.[^\W\d_]{2,24}\b(?:/\S*)?")


def _inert(text: str) -> str:
    text = _LINKISH.sub("(link removed)", text)
    text = _DOMAINISH.sub(lambda m: m.group(0).replace(".", "․"), text)
    text = text.replace("<", "‹").replace(">", "›").replace("|", " ").replace("](", "] (")
    text = _MENTION.sub("", text)
    return " ".join(text.split())


def _credit_card(event: dict[str, Any]) -> Any:
    """A credit card, written wholly by code (``AlertEvent.card``): its
    title and ERPNext's text as sent, made inert (a customer names itself),
    and who decides; never a model's word, nor its say on whether it is
    raised. A hold is high, a warning before one medium."""
    from openexecutive.alerts.models import AlertSeverity, CodeCard
    from openexecutive.prompts.connected_systems import in_product_reply

    kind = event["kind"]
    headline = _inert(event["title"]) or (
        "An order is over its customer's credit limit" if kind == "credit_hold" else "A customer is near its credit limit"
    )
    return CodeCard(
        headline=headline,
        body=in_product_reply(_inert(event["text"]) or headline),
        action=in_product_reply(CREDIT_ACTION),
        severity=AlertSeverity.HIGH if kind == "credit_hold" else AlertSeverity.MEDIUM,
        # Most specific first: "Mute this topic" mutes the first tag, and
        # only a mute equal to it, the kind, drops the card
        # (preferences.matches_kind_mute).
        topic_tags=[kind, "credit", "finance"],
    )


def _journal_card(event: dict[str, Any]) -> Any:
    """An unusual journal's card, written wholly by code: its title and
    ERPNext's text as sent, made inert (an account's name is the company's
    own words), and who decides. Never a model's word: a rule matching is
    named, never called suspicious, and nothing guesses why it was posted."""
    from openexecutive.alerts.models import AlertSeverity, CodeCard
    from openexecutive.prompts.connected_systems import in_product_reply

    headline = _inert(event["title"]) or "A manual journal matched review rules"
    return CodeCard(
        headline=headline,
        body=in_product_reply(_inert(event["text"]) or headline),
        action=in_product_reply(JOURNAL_ACTION),
        # Nothing is held or due.
        severity=AlertSeverity.MEDIUM,
        # Most specific first: "Mute this topic" mutes the first tag.
        topic_tags=["unusual_journal", "journals", "finance"],
    )


def _code_card(event: dict[str, Any]) -> Any:
    """The card code writes for ``event``'s kind, or None for triage's."""
    if event["kind"] in CREDIT_KINDS:
        return _credit_card(event)
    if event["kind"] == "unusual_journal":
        return _journal_card(event)
    return None


def _credit_near_save_prefix(event: dict[str, Any]) -> str:
    """The key one customer's save-time near-limit cards share for their
    once-a-day message (its hash), or "" for any other event, the daily
    check's included: that one messages on its own."""
    if event["kind"] != "credit_near_limit":
        return ""
    keyed = _CREDIT_NEAR_KEY_RE.fullmatch(event["key"])
    if keyed is None or not keyed.group("order"):
        return ""
    return f"credit_near_limit:save:{event['key'][: keyed.start('order') - 1]}"


# An event without ``users``, told apart from one whose ``users`` is null.
_NO_USERS: Any = object()
_MAX_DESCRIBED = 50


def _for_users(value: Any, described: Any = _NO_USERS) -> list[str]:
    """The ERPNext users an event names, by address, lower-cased: at most
    ``MAX_NAMED`` well-formed addresses, the rest dropped.

    ``for_users`` holds User IDs. An event that carries ``users`` (a row
    ``{id, email, full_name}`` per user it names) is read through it, since
    with random IDs an ID is no address: an ID without a row, or whose row
    has no address, names no one, and a ``users`` not in that shape names no
    one at all. Without ``users`` (oe_connector before it sent them) an ID is
    the address. ``full_name`` is never read."""
    if not isinstance(value, list):
        return []
    addresses: dict[str, Any] | None = None
    if described is not _NO_USERS:
        addresses = _user_addresses(described)
        if addresses is None:
            logger.warning("erpnext events: an event's users list was not in its shape; it names no one")
            return []
    users: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        address = item if addresses is None else addresses.get(item)
        if not isinstance(address, str):
            continue
        well_formed = 3 <= len(address) <= _MAX_USER and "@" in address and not any(c.isspace() for c in address)
        if well_formed and address.lower() not in users:
            users.append(address.lower())
        if len(users) == MAX_NAMED:
            break
    return users



def _user_addresses(value: Any) -> dict[str, Any] | None:
    """``users`` as ID → address (None where the user has none), or None
    when it isn't a list of at most ``_MAX_DESCRIBED`` rows of exactly
    ``{id, email, full_name}``, each ID a string named once."""
    if not isinstance(value, list) or len(value) > _MAX_DESCRIBED:
        return None
    out: dict[str, Any] = {}
    for row in value:
        if not isinstance(row, dict) or set(row) != {"id", "email", "full_name"}:
            return None
        user_id, email = row["id"], row["email"]
        if not isinstance(user_id, str) or not user_id or user_id in out:
            return None
        if email is not None and not isinstance(email, str):
            return None
        out[user_id] = email
    return out


def named_person_ids(users: list[str]) -> list[int]:
    """The active team members on People whose email or an alias is one of
    ``users``, in the event's order, the principal left out (a private alert
    is theirs anyway). Someone not on People gets nothing, and neither does a
    contact (someone outside the team, such as a customer's buyer whose
    address is on People for mail); a roster that can't be read names no
    one. Never raises."""
    if not users:
        return []
    from openexecutive.people.store import list_people

    try:
        # A demo person looks only, and is never told a real hold.
        roster = [
            p for p in list_people()
            if p.active and p.kind == "team" and not p.is_principal and p.id is not None and not p.demo
        ]
    except Exception:
        logger.exception("erpnext events: couldn't read People to name an alert's readers")
        return []
    ids: list[int] = []
    for user in users:
        for person in roster:
            own = {a.lower() for a in [person.email or "", *person.email_aliases] if a}
            if user in own and person.id not in ids:
                ids.append(int(person.id))  # type: ignore[arg-type]
    return ids


def _schedule(event: dict[str, Any]) -> None:
    from openexecutive.alerts.models import NEEDS_FYI, AlertEvent
    from openexecutive.alerts.pipeline import schedule_evaluation
    from openexecutive.audit.context import get_active_session_id, set_turn
    from openexecutive.orchestrator.content_trust import wrap_untrusted
    from openexecutive.prompts.connected_systems import in_product_reply

    ref = f"erpnext:{event['kind']}:{event['key']}"
    named = event["named_ids"] if "named_ids" in event else named_person_ids(event.get("for_users") or [])
    readers_only = bool(event.get("readers_only"))
    # One a month per rule and document (oe_connector resends at most
    # monthly), so a document can raise again after its alert is dismissed;
    # dedup_hint still keeps one open alert per document. A reader group's
    # copy is its own event, so the group ends its id (as the pipeline's key).
    external_id = f"{ref}:{event.get('month') or time.strftime('%Y-%m')}"
    if readers_only:
        external_id += ":readers:" + ",".join(str(i) for i in sorted(set(named)))
    # The text names customers and suppliers in their own words (a web-form
    # sign-up names itself), so it reaches triage as untrusted content.
    details = wrap_untrusted(event["text"] or event["title"], source="erpnext", author="erpnext_alert")
    # Its own turn id, so the triage's model calls can be told apart as an
    # ERPNext alert's (`AuditLogger.erpnext_usage`); schedule_evaluation
    # carries it into the task that runs them.
    with set_turn(session_id=get_active_session_id(), turn_id=f"erpnext-alert:{external_id}"):
        schedule_evaluation(
            AlertEvent(
                source="erpnext",
                external_id=external_id,
                subject=event["title"],
                # Code's sentence in the product's words on an install with
                # a name, as the alert is shown; ERPNext's text as it sent it.
                body=(
                    in_product_reply(
                        f"ERPNext's rule for {KINDS[event['kind']]} matched. These are ERPNext's own "
                        "figures, checked by its read-only service user."
                    )
                    + f"\n\n{details}"
                ),
                user="ERPNext",
                dedup_hint=ref,
                # Computed as the service user: the principal's alone, and,
                # for a kind that names its readers, theirs too; a reader
                # group's copy, its readers' alone.
                private=True,
                named_person_ids=named,
                readers_only=readers_only,
                # A reader's copy is theirs to know and ask about (the
                # principal's own card is the one acted on), and an unusual
                # journal is for looking at, never approving: Approve or Edit &
                # approve would start a model's turn on it.
                needs=NEEDS_FYI if readers_only or event["kind"] == "unusual_journal" else "",
                # A credit card's or an unusual journal's words are code's
                # and ERPNext's, never triage's: its title (shape-checked)
                # and ERPNext's text.
                card=_code_card(event),
                # A draft order's save is a card each, but a message to each
                # reader at most once a day per customer.
                push_once_a_day=_credit_near_save_prefix(event),
            )
        )


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=status)


async def _read_capped(request: Request) -> bytes | None:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            return None
    return bytes(body)


@router.post(PATH)
async def erpnext_events(request: Request) -> JSONResponse:
    try:
        keys = panel_keys()
    except CallerKeysError:
        logger.error("ERPNEXT_PANEL_PUBLIC_KEYS is malformed; refusing ERPNext events")
        return _error(503, "not_configured", "ERPNext events are not set up on OpenExecutive.")
    if not keys:
        return _error(503, "not_configured", "ERPNext events are not set up on OpenExecutive.")
    body = await _read_capped(request)
    if body is None:
        return _error(413, "too_large", "Too many events in one request.")
    tokens = request.headers.getlist(ASSERTION_HEADER)
    try:
        if len(tokens) != 1:
            raise PanelRefused("missing" if not tokens else "duplicate_header")
        verify_panel_assertion(
            tokens[0].strip(), keys=keys, body=body, now=int(time.time()), ledger=_ledger, audience=AUDIENCE
        )
    except PanelRefused as refused:
        logger.warning("erpnext events refused reason=%s", refused.reason)
        return _error(401, "unauthorized", "This request was not signed by the ERPNext site.")
    try:
        events = parse_events(json.loads(body))
    except (ValueError, RecursionError) as bad:
        return _error(400, "bad_request", str(bad)[:200])
    if not _room(len(events), time.monotonic()):
        return _error(
            429,
            "rate_limited",
            f"At most {EVENTS_PER_MINUTE} events a minute and {EVENTS_PER_HOUR} an hour; send the rest later.",
        )
    from openexecutive.audit import log_event as audit_log

    for event in events:
        details: dict[str, Any] = {"channel": "erpnext", "kind": event["kind"], "key": event["key"]}
        if event["readers_only"]:
            # A reader group's copy of an event the principal's own row
            # already tells: kept out of the principal's brief.
            details.update(readers_only=True, in_brief=False)
        audit_log(
            "integration_inbound",
            f"Inbound erpnext event {event['kind']}: {event['title'][:160]}",
            actor="erpnext_events",
            details=details,
            private=True,
        )
        from openexecutive.integrations import erpnext_keep_up

        if event["kind"] in erpnext_keep_up.KINDS:
            # Never raises: the event is raised whatever happens to its seq.
            erpnext_keep_up.raised(event["kind"], event["key"], event["seq"], event["figures"])
        if event["suggest"] is not None:
            from openexecutive.integrations.erpnext_alert_drafts import remember

            remember(event["kind"], event["key"], event["suggest"])
        # Worked out once, so the alert and its evidence name the same month
        # and the same readers.
        event["month"] = time.strftime("%Y-%m")
        event["named_ids"] = named_person_ids(event.get("for_users") or [])
        if event["readers_only"] and not event["named_ids"]:
            # No team member among the group's users: nobody's copy, and
            # never the principal's instead.
            logger.info("erpnext events: a readers_only event named no team member kind=%s", event["kind"])
            continue
        from openexecutive.integrations import erpnext_evidence

        try:
            erpnext_evidence.remember(
                event["kind"], event["key"], event["evidence"], readers=event["named_ids"],
                readers_only=event["readers_only"],
            )
        except Exception:
            # Evidence is extra: the event is raised whatever happens to it.
            logger.exception("erpnext events: couldn't keep an event's evidence")
        _schedule(event)
    return JSONResponse({"accepted": len(events)})
