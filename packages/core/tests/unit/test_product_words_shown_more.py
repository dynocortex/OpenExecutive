"""More surfaces that reach a person name the product's parts in the
product's words on an install with a name (OE_PRODUCT_NAME): "the ERP",
never "ERPNext". Without a name every string stays as it was.

The Audit page's summaries, a watch job's own notice summaries and the mail
written as a person (the first draft and a rewrite of it). A supplier's agent
over A2A gets its answer as written: a supplier isn't one of the product's
people. Made-up companies, people and amounts."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.api.routes import audit as audit_route
from openexecutive.audit.logger import AuditEvent
from openexecutive.delegation import answers
from openexecutive.delegation import ghostwriter as gw
from openexecutive.delegation.ghostwriter import Recipient, compose
from openexecutive.integrations import erpnext_a2a_agent
from openexecutive.utils.product_name import product_name_override
from openexecutive.watch import registry, runner
from openexecutive.watch.jobs import bank_matching, bank_rules

from .test_watch_bank_matching import (
    CANDS,
    LINES,
    ORION_INVOICES,
    SETTINGS,
    TODAY,
    _cands_result,
    _lines_result,
    _list,
)


@pytest.fixture
def named() -> Iterator[None]:
    token = product_name_override.set("Dynocortex")
    yield
    product_name_override.reset(token)


@pytest.fixture
def unnamed() -> Iterator[None]:
    # An override with no usable name is an install without one.
    token = product_name_override.set("")
    yield
    product_name_override.reset(token)


# --------------------------------------------------------------------------- #
# The Audit page
# --------------------------------------------------------------------------- #


def _event(summary: str) -> AuditEvent:
    return AuditEvent(
        id=7, ts="2026-12-14T09:00:00Z", event_type="erpnext_draft_created", session_id=None, turn_id=None,
        actor="executive", summary=summary, details={"doctype": "Purchase Order", "note": "ERPNext"},
    )


SUMMARY = "Person 3 approved an ERPNext Purchase Order create"


def test_an_audit_summary_says_the_erp_on_a_named_install(named: None) -> None:
    [shown] = audit_route._shown([_event(SUMMARY)], {})
    assert shown.summary == "Person 3 approved an ERP Purchase Order create"
    # The details are the row's own record, never reworded.
    assert shown.details == {"doctype": "Purchase Order", "note": "ERPNext"}


def test_an_audit_summary_is_unchanged_without_a_name(unnamed: None) -> None:
    event = _event(SUMMARY)
    [shown] = audit_route._shown([event], {})
    assert shown is event and shown.summary == SUMMARY


def test_a_demo_persons_audit_rows_are_reworded_too(named: None, monkeypatch: pytest.MonkeyPatch) -> None:
    import re

    monkeypatch.setattr("openexecutive.people.demo.principal_name_pattern", lambda: re.compile("Olivia Owner"))
    [shown] = audit_route._shown([_event("Olivia Owner's ERPNext ToDo was already open")], {"demo": True})
    assert "ERPNext" not in shown.summary and "Olivia Owner" not in shown.summary


# --------------------------------------------------------------------------- #
# A watch job's own notice summaries
# --------------------------------------------------------------------------- #


def _job() -> Any:
    return SimpleNamespace(id="bank-rules", title="Bank rules")


def test_the_not_listed_notice_summary_says_the_erp_on_a_named_install(named: None) -> None:
    spec = runner._not_listed_notice(_job(), date(2026, 12, 14), {"the bank lines"})
    assert spec.summary == "Some of this job's reads aren't listed on the ERP's side"


def test_the_not_listed_notice_summary_is_unchanged_without_a_name(unnamed: None) -> None:
    spec = runner._not_listed_notice(_job(), date(2026, 12, 14), {"the bank lines"})
    assert spec.summary == "Some of this job's reads aren't listed on ERPNext's side"


def test_a_chain_notice_summary_says_the_erp_on_a_named_install(named: None) -> None:
    spec = bank_rules._notice("chain:gone:3:abc", "ERPNext's draft log can't be checked", "A note.")
    assert spec.summary == "The ERP's draft log can't be checked"


def test_a_chain_notice_summary_is_unchanged_without_a_name(unnamed: None) -> None:
    spec = bank_rules._notice("chain:gone:3:abc", "ERPNext's draft log can't be checked", "A note.")
    assert spec.summary == "ERPNext's draft log can't be checked"


def _bank_notices() -> list[registry.CardSpec]:
    reads = [
        {"each": [json.loads(_lines_result())], "truncated": False},
        {"each": [json.loads(_cands_result(r, CANDS[r["name"]])) for r in LINES[:4]], "truncated": False},
        {},
        json.loads(_list(ORION_INVOICES)),
    ]
    return [s for s in bank_matching.build(reads, SETTINGS, TODAY) if isinstance(s, registry.CardSpec)]


def test_the_bank_lines_notice_summary_says_the_erp_on_a_named_install(named: None) -> None:
    person = next(n for n in _bank_notices() if n.summary.startswith("Bank lines to match"))
    assert person.summary == "Bank lines to match in the ERP's Banking app"
    # The bank line's own name stays as read.
    assert [i.summary for i in person.items] == ["Bank line BT-3: One payment that may cover several unpaid invoices"]


def test_the_bank_lines_notice_summary_is_unchanged_without_a_name(unnamed: None) -> None:
    person = next(n for n in _bank_notices() if n.summary.startswith("Bank lines to match"))
    assert person.summary == "Bank lines to match in ERPNext's Banking app"


def test_every_bank_line_reason_says_the_erp_on_a_named_install(named: None) -> None:
    # Each reason is said through the product's words in build (bank_matching.WHY).
    from openexecutive.prompts.connected_systems import in_product_reply

    assert in_product_reply(bank_matching.WHY["no_voucher"]) == "A payment with no voucher in the ERP yet"


# --------------------------------------------------------------------------- #
# The supplier agent over A2A
# --------------------------------------------------------------------------- #


class _Provider:
    def __init__(self, text: str) -> None:
        self.text = text

    async def messages_create(self, **kwargs: Any) -> Any:
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=self.text)], usage=None)


REPLY = "PUR-ORD-2026-00012 is open in ERPNext: 40 of 100 received."


def _a2a(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr("openexecutive.providers.get_provider", lambda _model: _Provider(REPLY))
    monkeypatch.setattr("openexecutive.audit.usage.log_model_usage", lambda *a, **k: None)

    async def call(name: str, arguments: dict[str, Any]) -> str:
        raise AssertionError("no tool is called")

    return asyncio.run(erpnext_a2a_agent.answer("Northwind Supplies", "Status of PUR-ORD-2026-00012?", call, model="m")).reply


def test_the_supplier_agents_answer_stays_as_written_on_a_named_install(
    named: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Not one of the product's people: never reworded (connected_systems).
    assert _a2a(monkeypatch) == REPLY


# --------------------------------------------------------------------------- #
# Mail written as a person
# --------------------------------------------------------------------------- #

SIGNATURE = "Olivia Owner\nERPNext consultant, Fernway Studio"
PAYLOAD = {
    "subject": "Your ERPNext order",
    "body": "Hi Dana,\n\nYour order is approved in ERPNext and ships Friday.\n\nThanks,\nOlivia",
    "gist": "Dana asks about the order; the draft says ERPNext approved it.",
}


def _compose(monkeypatch: pytest.MonkeyPatch, *, thread: bool) -> Any:
    async def fake(model: str, system: str, turn: str) -> dict[str, Any]:
        return PAYLOAD

    monkeypatch.setattr(gw, "_call_model", fake)
    return asyncio.run(compose(
        writer_name="Olivia Owner",
        voice_block="<voice>\nShort.\n</voice>",
        thread_text="[1] From: Dana — Mon\nIs my ERPNext order approved?" if thread else None,
        reply_subject="Re: My ERPNext order" if thread else None,
        intent="Say it's approved and ships Friday.",
        recipients=[Recipient(email="dana@northpeak.example", name="Dana Prospect", relation="one of their contacts")],
        signature=SIGNATURE,
        exec_name="Open Executive",
        model="claude-test",
        writer_person_id=None,
    ))


def test_a_drafts_own_words_say_the_erp_on_a_named_install(named: None, monkeypatch: pytest.MonkeyPatch) -> None:
    draft = _compose(monkeypatch, thread=False)
    assert "approved in the ERP and ships Friday" in draft.body
    assert draft.subject == "Your ERP order"
    assert draft.gist == "Dana asks about the order; the draft says the ERP approved it."
    # The writer's own signature stays exactly as they set it.
    assert draft.body.endswith(SIGNATURE)


def test_a_reply_keeps_its_threads_own_subject_on_a_named_install(named: None, monkeypatch: pytest.MonkeyPatch) -> None:
    draft = _compose(monkeypatch, thread=True)
    assert draft.subject == "Re: My ERPNext order"
    assert "ERPNext" not in draft.body.removesuffix(SIGNATURE)


def test_a_signature_the_composer_wrote_in_stays_as_set(named: None, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {**PAYLOAD, "body": f"Hi Dana,\n\nIt's approved in ERPNext.\n\n{SIGNATURE}"}

    async def fake(model: str, system: str, turn: str) -> dict[str, Any]:
        return payload

    monkeypatch.setattr(gw, "_call_model", fake)
    draft = asyncio.run(compose(
        writer_name="Olivia Owner", voice_block="", thread_text=None, reply_subject=None,
        intent="Say it's approved.", recipients=[], signature=SIGNATURE, exec_name="Open Executive",
        model="claude-test", writer_person_id=None,
    ))
    assert draft.body == f"Hi Dana,\n\nIt's approved in the ERP.\n\n{SIGNATURE}"


LINKS = "Write to ERPNext+ops@vendor.example, or see https://x.example/(ERPNext) and https://x.example/?q=1;ERPNext."


def test_an_allowed_link_or_address_stays_byte_exact_on_a_named_install(
    named: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The link check let them through; wording must never turn one into another.
    payload = {**PAYLOAD, "body": f"Hi Dana,\n\nIt's approved in ERPNext. {LINKS}"}

    async def fake(model: str, system: str, turn: str) -> dict[str, Any]:
        return payload

    monkeypatch.setattr(gw, "_call_model", fake)
    draft = asyncio.run(compose(
        writer_name="Olivia Owner", voice_block="", thread_text=None, reply_subject=None,
        intent=f"Say it's approved. {LINKS}", recipients=[], signature=SIGNATURE, exec_name="Open Executive",
        model="claude-test", writer_person_id=None,
    ))
    assert "It's approved in the ERP." in draft.body
    for kept in ("ERPNext+ops@vendor.example", "https://x.example/(ERPNext", "https://x.example/?q=1;ERPNext"):
        assert kept in draft.body


def test_mail_words_skip_every_link_and_address(named: None) -> None:
    text = "ERPNext: mail ERPNext+ops@vendor.example or open https://x.example/p:ERPNext (ERPNext)."
    assert gw.in_product_mail_words(text) == (
        "The ERP: mail ERPNext+ops@vendor.example or open https://x.example/p:ERPNext (the ERP)."
    )


def test_a_draft_is_unchanged_without_a_name(unnamed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    draft = _compose(monkeypatch, thread=False)
    assert draft.subject == "Your ERPNext order"
    assert "approved in ERPNext and ships Friday" in draft.body
    assert draft.gist == PAYLOAD["gist"]


def _rewrite(monkeypatch: pytest.MonkeyPatch) -> tuple[str, dict[str, Any]]:
    async def fake(model: str, system: str, turn: str) -> dict[str, Any]:
        return {"body": "Hi Dana,\n\nIt's approved in ERPNext and ships Monday.", "gist": "Now ERPNext says Monday."}

    stored = SimpleNamespace(profile=SimpleNamespace(signature=SIGNATURE))
    monkeypatch.setattr(answers, "_call_model", fake)
    monkeypatch.setattr(answers, "_check_rate", lambda *a: None)
    monkeypatch.setattr("openexecutive.delegation.voice.get_voice", lambda person_id: stored)
    monkeypatch.setattr("openexecutive.delegation.voice.render_voice_block", lambda *a, **k: "")
    monkeypatch.setattr("openexecutive.delegation.voice.composer_model", lambda: "claude-test")
    person = SimpleNamespace(id=1, full_name="Olivia Owner", email="olivia@fernway.example")
    payload = {
        "draft_body": f"Hi Dana,\n\nIt's approved and ships Friday.\n\n{SIGNATURE}",
        "draft_to": ["dana@northpeak.example"],
        "gist": "Dana asks about the order.",
    }
    body, extra, _ = asyncio.run(answers.rewrite(person, payload, [], change="Say Monday, not Friday."))
    return body, extra


def test_a_rewritten_draft_says_the_erp_on_a_named_install(named: None, monkeypatch: pytest.MonkeyPatch) -> None:
    body, extra = _rewrite(monkeypatch)
    assert body == f"Hi Dana,\n\nIt's approved in the ERP and ships Monday.\n\n{SIGNATURE}"
    assert extra["gist"] == "Now the ERP says Monday."


def test_a_rewritten_draft_is_unchanged_without_a_name(unnamed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    body, extra = _rewrite(monkeypatch)
    assert body == f"Hi Dana,\n\nIt's approved in ERPNext and ships Monday.\n\n{SIGNATURE}"
    assert extra["gist"] == "Now ERPNext says Monday."
