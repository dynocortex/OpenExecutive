"""Text the server shows names things as the screen does: the product by the
install's name (utils.product_name), never a hard-coded "The Executive"; the
dial of how far it writes as you by its labels on Delegate → Act as me
(delegation/reach_words.py against ReachCard.tsx and lib/reach.ts); a watch
job's settings as changed by whoever runs the app, never a Settings control
the app doesn't have."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from openexecutive.delegation import reach_words
from openexecutive.utils.product_name import (
    DEFAULT_PRODUCT_NAME,
    product_name,
    product_name_override,
)

PACKAGE = Path(__file__).resolve().parents[2] / "openexecutive"
UI = Path(__file__).resolve().parents[3] / "ui" / "src"


def _shown_strings(path: Path) -> list[tuple[int, str]]:
    """Every string literal in ``path`` but docstrings, f-string parts included."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docs.add(id(first.value))
    return [
        (node.lineno, node.value) for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs
    ]


def _routes_and_held_cards() -> list[Path]:
    return [*sorted((PACKAGE / "api" / "routes").glob("*.py")), PACKAGE / "orchestrator" / "take_the_lead.py"]


def test_no_route_or_held_card_text_hard_codes_the_executive() -> None:
    hard = [
        f"{path.name}:{line}: {text[:80]!r}"
        for path in _routes_and_held_cards() for line, text in _shown_strings(path)
        if "The Executive" in text
    ]
    assert hard == []


def test_a_held_cards_headline_names_the_install() -> None:
    token = product_name_override.set("Dynocortex")
    try:
        assert f"{product_name()} wants to: x" == "Dynocortex wants to: x"
    finally:
        product_name_override.reset(token)
    token = product_name_override.set("")
    try:
        assert product_name() == DEFAULT_PRODUCT_NAME
    finally:
        product_name_override.reset(token)
    source = (PACKAGE / "orchestrator" / "take_the_lead.py").read_text(encoding="utf-8")
    assert 'headline=f"{product_name()} wants to: {shown}"' in source


def test_the_reach_words_are_the_screens() -> None:
    card = (UI / "components" / "settings" / "ReachCard.tsx").read_text(encoding="utf-8")
    reach = (UI / "lib" / "reach.ts").read_text(encoding="utf-8")
    assert f'title="{reach_words.REACH_DIAL}"' in card
    for label in (reach_words.REACH_OFF, reach_words.REACH_WHEN_ASKED, reach_words.REACH_INBOX):
        assert f'label: "{label}"' in card
    assert f'inbox: "{reach_words.REACH_INBOX}"' in reach
    act_as_me = (UI / "components" / "settings" / "ActAsMeCard.tsx").read_text(encoding="utf-8")
    assert f'"{reach_words.WRITES_FIRST}"' in act_as_me


@pytest.mark.parametrize("path", [
    PACKAGE / "api" / "routes" / "delegation.py",
    PACKAGE / "delegation" / "reply_send.py",
    PACKAGE / "delegation" / "may_do.py",
    PACKAGE / "api" / "setup_checks.py",
])
def test_no_refusal_or_reason_names_the_old_switches(path: Path) -> None:
    old = re.compile(r"Draft replies to (?:my|your) inbox(?: is|:| first)|Turn on Draft replies|Write drafts as me is|Turn Act as me on")
    assert [f"{line}: {text}" for line, text in _shown_strings(path) if old.search(text)] == []


def test_a_watch_notice_points_at_settings_only_for_what_its_form_offers() -> None:
    """Settings → Watch jobs offers on/off, company, bank accounts and the
    reviewer (components/settings/WatchJobSetup.tsx). A notice may send the
    account owner there for those, never for a setting only the API changes
    (assign_to and the job's other keys)."""
    form = (UI / "components" / "settings" / "WatchJobSetup.tsx").read_text(encoding="utf-8")
    for label in ("Company", "Bank accounts to match", "Reviewer", "labelledBy={id(\"on\")}"):
        assert label in form, label
    pointing = re.compile(r"Settings → Watch|in Settings\b")
    api_only = re.compile(r"assign_to|\{setting\}|an owner for each item|someone else in")
    shown = [
        (f"{path.relative_to(PACKAGE)}:{line}", text)
        for path in sorted((PACKAGE / "watch").rglob("*.py")) for line, text in _shown_strings(path)
    ]
    pointers = [(where, text) for where, text in shown if pointing.search(text)]
    assert pointers, "the reviewer, company and bank-account notices point at Settings → Watch jobs"
    # A line naming an API-only setting may point at Settings for the
    # reviewer beside it, but says the API-only part is someone else's.
    wrong = [
        f"{where}: {text[:100]!r}" for where, text in pointers
        if api_only.search(text) and "whoever runs the app" not in text
    ]
    assert wrong == []


def test_the_owner_only_draft_refusals_read_as_the_erp() -> None:
    from openexecutive.prompts.connected_systems import in_product_reply

    token = product_name_override.set("Dynocortex")
    try:
        credit = (PACKAGE / "integrations" / "erpnext_credit.py").read_text(encoding="utf-8")
        drafts = (PACKAGE / "integrations" / "erpnext_drafts.py").read_text(encoding="utf-8")
        assert '"Only the account owner can prepare drafts in ERPNext."' in credit
        assert '"Only the account owner can have drafts prepared in ERPNext."' in drafts
        assert in_product_reply("Only the account owner can prepare drafts in ERPNext.") == (
            "Only the account owner can prepare drafts in the ERP.")
    finally:
        product_name_override.reset(token)


def test_pausing_and_resuming_name_the_account_owner() -> None:
    # The card and the guide say "account owner"; the refusal does too.
    path = PACKAGE / "api" / "routes" / "executive.py"
    said = [text for _line, text in _shown_strings(path)]
    assert "Only the account owner can resume it." in said
    assert not [text for text in said if "the principal" in text]


def test_a_kind_that_is_off_is_named_in_words_never_as_a_doctype() -> None:
    # "Purchase order drafts are turned off here.", never "ERP Purchase Order drafts …".
    from openexecutive.integrations import erpnext_changes, erpnext_drafts, erpnext_words

    known = set(erpnext_words.DOCTYPE_WORDS)
    assert set(erpnext_drafts.DRAFT_TOOLS) <= known
    assert set(erpnext_changes.UPDATE_FIELDS) | erpnext_changes.COMMENT_ALLOWED <= known
    assert erpnext_drafts.drafts_off_text("Purchase Order") == "Purchase order drafts are turned off here."
    assert erpnext_drafts.drafts_off_text("Dunning") == "Payment reminder drafts are turned off here."
    assert erpnext_drafts.drafts_off_text("ToDo") == "Task drafts are turned off here."
    assert erpnext_drafts.drafts_off_text("Nope") == "Drafts of this kind are turned off here."
    assert erpnext_changes.changes_off_text("update", "Purchase Invoice") == (
        "Changes to purchase invoices are turned off here."
    )
    assert erpnext_changes.changes_off_text("comment", "ToDo") == "Comments on tasks are turned off here."
    assert erpnext_drafts.kind_label("Purchase Order") == "Purchase order draft"
    assert erpnext_words.kind_words("Sales Invoice") == "credit note"
    assert erpnext_words.kind_words("Sales Invoice", "update") == "sales invoice"
    # "credit note" and "return delivery" hold only while every drafted Sales
    # Invoice and Delivery Note is a return: their one create tool each is
    # oe_connector's make_sales_return (is_return=1). A path that drafts an
    # ordinary one must choose the words by is_return first.
    assert {d: erpnext_drafts.DRAFT_TOOLS[d] for d in erpnext_words.DRAFTED_AS} == {
        "Sales Invoice": "erpnext__draft_credit_note",
        "Delivery Note": "erpnext__draft_return_delivery",
    }
    assert erpnext_words.kind_words("Delivery Note", "comment") == "delivery note"
    assert erpnext_words.kind_words("Sales Invoice", "block") == "sales invoice"
    assert erpnext_words.kind_words("Stock Entry") == "stock entry"
    assert erpnext_words.kind_words(["Quotation"]) == "document"
    assert erpnext_words.with_article("item") == "an item"
    assert erpnext_words.with_article("purchase invoice") == "a purchase invoice"
    assert erpnext_drafts.drafts_off_text(["Quotation"]) == "Drafts of this kind are turned off here."
    assert erpnext_changes.changes_off_text("update", {"x": 1}) == "Changes to documents are turned off here."
    doctypes = known
    for pair in [*erpnext_words.DOCTYPE_WORDS.values(), *erpnext_words.DRAFTED_AS.values()]:
        for words in pair:
            assert words == words.lower() and words not in {"oe dispute", "todo", "dunning"}
    # No refusal in the drafts modules builds its text around a DocType name.
    for path in (PACKAGE / "integrations").glob("erpnext_*.py"):
        source = path.read_text(encoding="utf-8")
        for line in source.splitlines():
            if "turned off here" in line:
                # A DocType straight into the text; through a words map is fine.
                assert not re.search(r"\{(payload\[.doctype.\]|payload\.get\(.doctype.\)|doctype)\}", line), (
                    path.name, line.strip(),
                )
                assert not any(f"ERP {d} " in line for d in doctypes), (path.name, line.strip())
    # Nor does a card's chip, label or kind: a kind is named through erpnext_words.
    # The audit trail and the logs are for whoever runs it, and keep DocTypes.
    for path in (PACKAGE / "integrations").glob("erpnext_*.py"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if re.search(r"\baudit\(|logger\.|log_event\(", line):
                continue
            assert not re.search(r"\{(doctype|_one_line\(doctype[^}]*)\} draft|\"value\": f\"\{doctype\}|(change to|comment on) a \{(?!erpnext_words)", line), (
                path.name, line.strip(),
            )
            assert not re.search(r"\"ERP (\{doctype\}|ToDo|Dunning|Quotation|Purchase Order|Material Request|Stock Entry)\b", line), (
                path.name, line.strip(),
            )
    from openexecutive.api.routes.erpnext_drafts import DraftCardOut

    assert "kind_words" in DraftCardOut.model_fields
