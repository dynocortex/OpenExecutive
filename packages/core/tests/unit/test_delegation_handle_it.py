"""Handle it for me (delegation/handle_it.py): the inbox watcher sends some
replies on its own, decided by plain code and the Approvals level, and
leaves everything else on a card. Includes the attack suite: email that tries to steer it never ends in a
send it shouldn't."""
from __future__ import annotations

import asyncio
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.api.routes import delegation as route
from openexecutive.delegation import handle_it, inbox
from openexecutive.delegation.gmail import GmailError
from openexecutive.delegation.inbox_classifier import Verdict
from openexecutive.delegation.reply_send import SendRefused, send_on_its_own
from openexecutive.memory import decision_ledger as ledger
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store

from . import test_delegation_inbox as _inbox_tests
from .test_delegation_inbox import DANA, NOW, OWNER, FakeInbox, _ledger, _msg, _scan

db = _inbox_tests.db
owner = _inbox_tests.owner
models = _inbox_tests.models


@pytest.fixture(autouse=True)
def local_login(monkeypatch: pytest.MonkeyPatch) -> None:
    """``make dev``'s local login unless a test says otherwise: the API can
    tie the switch to the person."""
    monkeypatch.setenv("OE_LOCAL_LOGIN", "1")
    monkeypatch.delenv("OE_PUBLIC_DEPLOYMENT", raising=False)
    monkeypatch.delenv("CALLER_ASSERTION_PUBLIC_KEYS", raising=False)


@pytest.fixture(autouse=True)
def balanced(monkeypatch: pytest.MonkeyPatch) -> None:
    """Approvals on Balanced unless a test says otherwise: Careful holds
    everything it would send as them."""
    from openexecutive.orchestrator import outside_mode

    monkeypatch.setattr(outside_mode, "get_mode", lambda **_: outside_mode.OUTSIDERS)


@pytest.fixture(autouse=True)
def settled(models: dict[str, Any]) -> None:
    """The composed reply leaves nothing to answer unless a test says
    otherwise: one that does always waits for the person."""
    models["questions"] = []


def _careful(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.orchestrator import outside_mode

    monkeypatch.setattr(outside_mode, "get_mode", lambda **_: outside_mode.ASK)


def _on(person: Any) -> None:
    """Replies may go on their own: Act as me writes replies to the inbox
    and the person turned Handle it for me on."""
    inbox.set_watch(person.id, True, updated_by="test")
    from openexecutive.delegation import handle_it as _chosen
    _chosen.set_(person.id, enabled=True, updated_by="test")  # the person turns it on


def _scan_one(owner: Any, *messages: Any) -> tuple[FakeInbox, inbox.ScanResult]:
    mailbox = FakeInbox()
    mailbox.add(*(messages or (_msg("m1", "t1"),)))
    return mailbox, _scan(owner, mailbox)


def _only_card(owner: Any) -> Any:
    cards = ledger.list_instances("delegation_reply", limit=50)
    assert len(cards) == 1
    return cards[0]


# ── the switch ────────────────────────────────────────────────────────────────


def test_off_by_default() -> None:
    stored = handle_it.get(7)
    assert stored.enabled is False


def test_it_needs_the_inbox_watcher_and_their_own_choice(owner: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    handle_it.set_(owner.id, enabled=False, updated_by="t")  # not chosen yet
    handle_it.set_(owner.id, enabled=True, updated_by="test")
    assert handle_it.get(owner.id).enabled is True and handle_it.approvals_hold(person_id=owner.id) is False
    inbox.set_watch(owner.id, False, updated_by="t")
    assert handle_it.get(owner.id).enabled is False
    inbox.set_watch(owner.id, True, updated_by="t")
    assert handle_it.get(owner.id).enabled is True  # the choice stays
    _careful(monkeypatch)
    assert handle_it.approvals_hold(person_id=owner.id) is True  # Careful holds it


def test_a_table_from_before_keeps_the_switch(tmp_path: Path) -> None:
    from openexecutive.delegation.schema import ensure_schema

    db = tmp_path / "old.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE delegation_handle_it (person_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0, "
        "levels TEXT NOT NULL DEFAULT '{}', updated_at TEXT, updated_by TEXT)"
    )
    conn.execute("INSERT INTO delegation_handle_it VALUES (1, 1, ?, '', 't')",
                 ('{"reply_known": "handle", "reply_stranger": "handle"}',))
    conn.execute("INSERT INTO delegation_handle_it VALUES (4, 1, ?, '', 't')",
                 ('{"reply_known": "ask", "reply_stranger": "ask"}',))
    conn.commit()
    ensure_schema(conn)
    ensure_schema(conn)  # idempotent
    conn.close()
    # The old row is no switch any more: without Act as me and the inbox
    # watcher in that file, nothing goes on its own.
    assert not handle_it.get(1, db_path=db).enabled
    assert not handle_it.get(4, db_path=db).enabled


def test_someone_who_never_turned_it_on_starts_in_training(tmp_path: Path) -> None:
    """Handle it for me was off until the person turned it on. Now that
    Approvals decides, anyone whose switch was off is put in training, so
    nothing goes out as them until they allow it; turning training off
    afterwards sticks."""
    from openexecutive.delegation import training
    from openexecutive.delegation.schema import ensure_schema

    db = tmp_path / "old.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE delegation_handle_it (person_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0, "
        "levels TEXT NOT NULL DEFAULT '{}', updated_at TEXT, updated_by TEXT)"
    )
    conn.execute("INSERT INTO delegation_handle_it VALUES (1, 1, '{}', '', 't')")  # had turned it on
    conn.execute("INSERT INTO delegation_handle_it VALUES (4, 0, '{}', '', 't')")  # never did
    conn.commit()
    conn.close()
    # Person 6 had the inbox watcher on and never touched Handle it for me.
    # Everything above is a file from before the upgrade, so the marker that
    # says it ran is taken away again.
    inbox.set_watch(6, True, updated_by="t", db_path=db)
    from openexecutive.delegation import handle_it as _chosen
    _chosen.set_(6, enabled=True, updated_by="test")  # the person turns it on
    conn = sqlite3.connect(str(db))
    conn.execute("DELETE FROM delegation_upgrades")
    conn.execute("DELETE FROM delegation_training")
    conn.commit()
    ensure_schema(conn)
    conn.close()
    assert not training.get(1, db_path=db).training
    assert training.get(4, db_path=db).training
    assert training.get(6, db_path=db).training
    # Turning it off sticks, and someone who sets Act as me up after the
    # upgrade gets the new default: Approvals decides.
    training.set_(4, {"training": False}, updated_by="t", db_path=db)
    inbox.set_watch(9, True, updated_by="t", db_path=db)
    from openexecutive.delegation import handle_it as _chosen
    _chosen.set_(9, enabled=True, updated_by="test")  # the person turns it on
    conn = sqlite3.connect(str(db))
    ensure_schema(conn)
    conn.close()
    assert not training.get(4, db_path=db).training
    assert not training.get(9, db_path=db).training


# ── sending on its own ────────────────────────────────────────────────────────


def test_a_reply_sent_on_its_own_says_an_ai_wrote_it(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from openexecutive.delegation import disclosure

    monkeypatch.delenv("AI_DISCLOSURE", raising=False)
    _on(owner)
    mailbox, result = _scan_one(owner)
    assert result.handled == 1
    (spec,) = mailbox.specs
    assert spec.body.endswith(disclosure.LINE)
    assert inbox.card_payload(_only_card(owner))["draft_body"] == spec.body


def test_a_reply_waiting_for_them_has_no_ai_line_unless_they_asked(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from openexecutive.delegation import disclosure

    monkeypatch.delenv("AI_DISCLOSURE", raising=False)
    _careful(monkeypatch)  # every reply waits for them
    mailbox, _ = _scan_one(owner)
    assert disclosure.LINE not in mailbox.specs[0].body
    disclosure.set_(owner.id, approved_sends=True, updated_by="test")
    mailbox, _ = _scan_one(owner, _msg("m2", "t2"))
    assert mailbox.specs[0].body.endswith(disclosure.LINE)



def test_on_it_sends_a_reply_to_someone_they_know(db: Path, owner: Any, models: dict[str, Any]) -> None:
    _on(owner)
    mailbox, result = _scan_one(owner)
    assert result.drafted == 1 and result.handled == 1
    assert mailbox.sent == ["d1"]
    card = _only_card(owner)
    assert card.status == "executed" and card.gate_mode == "auto_execute"
    assert card.resolver_person_id is None
    assert _ledger(db)["m1"] == ("sent", "handled")
    assert inbox.open_cards(owner.id) == []
    assert handle_it.sent_today(owner.id, NOW) == 1
    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT private_to_principal FROM audit_log WHERE event_type = 'delegation_reply_handled'"
        ).fetchall()
    assert rows == [(1,)]


def test_a_send_is_counted_even_when_later_bookkeeping_fails(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.delegation import drafts

    def broken(*_: Any, **__: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(drafts, "mark_sent", broken)
    _on(owner)
    mailbox, _ = _scan_one(owner)
    assert mailbox.sent == ["d1"]
    assert handle_it.sent_today(owner.id, NOW) == 1  # the limits still see it


def test_the_counted_rules_are_checked_again_just_before_sending(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    real = handle_it.count_refusal

    def limit_reached_by_send_time(person_id: int, thread_id: str, now: Any, **kw: Any) -> str | None:
        calls.append(thread_id)
        # The scan's check passes; by the time it sends, the limit is reached.
        return real(person_id, thread_id, now, **kw) if len(calls) == 1 else "daily_limit"

    monkeypatch.setattr(handle_it, "count_refusal", limit_reached_by_send_time)
    _on(owner)
    mailbox, result = _scan_one(owner)
    assert len(calls) == 2
    assert mailbox.sent == [] and result.handled == 0
    card = _only_card(owner)
    assert card.status == "proposed" and card.gate_mode == "propose"  # it waits for them
    assert inbox.card_payload(card)["handle_it_reason"] == "daily_limit"
    from openexecutive.delegation import replies

    assert replies.cards(owner)[0].waited_because == handle_it.REASONS["daily_limit"]


def test_counted_rules_allow_one_reply_a_thread_a_day() -> None:
    assert handle_it.count_refusal(7, "t1", NOW) is None
    handle_it.record_handled(7, "t1", 1, "s1", now=NOW)
    assert handle_it.count_refusal(7, "t1", NOW) == "thread_recent"
    assert handle_it.count_refusal(7, "t2", NOW) is None
    assert handle_it.count_refusal(7, "t1", NOW + timedelta(days=2)) is None


def test_handled_lists_what_it_sent(owner: Any, models: dict[str, Any]) -> None:
    _on(owner)
    _scan_one(owner)
    found = handle_it.handled(owner.id)
    assert len(found) == 1
    assert found[0].to_email == DANA
    assert found[0].open_questions == []
    assert handle_it.handled(owner.id + 1) == []  # nobody else's


def test_a_reply_that_leaves_them_something_to_answer_waits(owner: Any, models: dict[str, Any]) -> None:
    models["questions"] = ["Can the call move to Friday at 10?"]
    _on(owner)
    mailbox, result = _scan_one(owner)
    assert result.drafted == 1 and result.handled == 0 and mailbox.sent == []
    card = _only_card(owner)
    assert card.status == "proposed" and card.gate_mode == "propose"  # it waits on Home
    assert inbox.card_payload(card)["handle_it_reason"] == "questions"
    assert handle_it.sent_today(owner.id, NOW) == 0


def test_only_unanswered_questions_hold_it() -> None:
    assert handle_it.leaves_questions({"open_questions": ["Friday at 10?"]})
    assert not handle_it.leaves_questions({"open_questions": ["Friday at 10?"], "answered_questions": {"0": "Yes"}})
    assert handle_it.leaves_questions(
        {"open_questions": ["Friday at 10?", "Which room?"], "answered_questions": {"0": "Yes"}}
    )
    assert not handle_it.leaves_questions({"open_questions": []})
    assert not handle_it.leaves_questions({})


def test_handled_is_not_crowded_out_by_other_peoples_sends(owner: Any, models: dict[str, Any]) -> None:
    from openexecutive.memory import decision_ledger

    _on(owner)
    _scan_one(owner)
    other = owner.id + 1
    for n in range(3):  # newer sends of someone else's
        row = decision_ledger.create_decision_instance(
            decision_class="delegation_reply", department="general", originating_session_id=None,
            proposed_payload={"person_id": other}, idempotency_key=f"other-{n}", gate_mode="auto_execute",
            approver_person_id=other, confidence=None,
        )
        assert decision_ledger.claim_for_execution(row, resolver_person_id=None)
        assert decision_ledger.finish_execution(row, status=decision_ledger.STATUS_EXECUTED)
    assert len(handle_it.handled(owner.id, limit=1)) == 1


def test_on_careful_everything_waits(owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    _on(owner)
    _careful(monkeypatch)
    mailbox, result = _scan_one(owner)
    assert result.handled == 0 and mailbox.sent == []
    assert inbox.card_payload(_only_card(owner))["handle_it_reason"] == "level"


def test_below_hands_off_a_stranger_gets_a_card(owner: Any, models: dict[str, Any]) -> None:
    # Like a send to someone not in People anywhere (levels.NEW_PERSON).
    _on(owner)
    stranger = _msg("m1", "t1", sender="sam@unknown.example", name="Sam")
    mailbox, result = _scan_one(owner, stranger)
    assert result.handled == 0 and mailbox.sent == []
    assert inbox.card_payload(_only_card(owner))["handle_it_reason"] == "stranger"


def test_a_stranger_gets_the_reply_on_hands_off(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _on(owner)
    _hands_off(monkeypatch)
    stranger = _msg("m1", "t1", sender="sam@unknown.example", name="Sam")
    mailbox, result = _scan_one(owner, stranger)
    assert result.handled == 1 and mailbox.sent == ["d1"]


@pytest.mark.parametrize(("body", "code"), [
    ("The agenda is at https://docs.example.com/agenda.", "link"),
    ("Sure, we can do it for $4,000.", "amount"),
    ("Yes, I'll sign the contract tomorrow.", "sensitive"),
    ("Here's the new password for the portal.", "sensitive"),
])
def test_below_hands_off_a_reply_with_a_link_amount_or_topic_waits(
    switched_on: Any, monkeypatch: pytest.MonkeyPatch, body: str, code: str,
) -> None:
    assert _check(switched_on, reply=_reply(body=body)) == code
    _hands_off(monkeypatch)
    assert _check(switched_on, reply=_reply(body=body)) is None


def test_an_email_address_in_the_signature_is_not_a_link(switched_on: Any) -> None:
    signed = "Got it, thanks.\n\nJordan Lee\nExample Co\njordan@example.com\nmailto:help@example.co"
    assert _check(switched_on, reply=_reply(body=signed)) is None
    with_link = signed + "\nexample.com/start"
    assert _check(switched_on, reply=_reply(body=with_link)) == "link"


def test_below_hands_off_the_email_s_own_topic_holds_the_reply(switched_on: Any) -> None:
    message = _msg("m1", "t1", text="Can you approve the invoice before Friday?")
    assert _check(switched_on, message=message) == "sensitive"


def test_without_signed_sign_ins_on_a_server_nothing_goes(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _on(owner)
    monkeypatch.delenv("OE_LOCAL_LOGIN", raising=False)
    mailbox, result = _scan_one(owner)
    assert result.handled == 0 and mailbox.sent == []
    assert inbox.card_payload(_only_card(owner))["handle_it_reason"] == "signing_off"


def test_one_reply_on_its_own_per_conversation_a_day(owner: Any, models: dict[str, Any]) -> None:
    _on(owner)
    mailbox = FakeInbox()
    mailbox.add(_msg("m1", "t1"))
    _scan(owner, mailbox)
    assert mailbox.sent == ["d1"]
    mailbox.add(_msg("m2", "t1", minutes_ago=-60, text="Thanks! Also, could you send the agenda over?"))
    result = _scan(owner, mailbox, now=NOW + timedelta(hours=2))
    assert result.drafted == 1 and result.handled == 0
    assert mailbox.sent == ["d1"]
    assert inbox.open_cards(owner.id)[0].gate_mode == "propose"


def test_the_daily_limit_holds(owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    _on(owner)
    monkeypatch.setenv("DELEGATION_HANDLE_IT_MAX_SENDS_PER_DAY", "1")
    mailbox = FakeInbox()
    mailbox.add(_msg("m1", "t1"), _msg("m2", "t2", sender="lee@co.example", name="Lee", minutes_ago=40))
    people_store.upsert_person(full_name="Lee", email="lee@co.example", kind="contact")
    people_registry.invalidate()
    result = _scan(owner, mailbox)
    assert result.drafted == 2 and result.handled == 1
    assert len(mailbox.sent) == 1


def test_turning_it_off_before_the_send_leaves_the_card(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _careful(monkeypatch)
    mailbox, _ = _scan_one(owner)
    card = _only_card(owner)
    # A card made as auto_execute, then the inbox watcher goes off.
    with sqlite3.connect(_inbox_tests.episodic.DB_PATH) as conn:
        conn.execute("UPDATE decision_instances SET gate_mode = 'auto_execute' WHERE id = ?", (card.id,))
    inbox.set_watch(owner.id, False, updated_by="t")
    fresh = ledger.get_decision_instance(card.id)
    with pytest.raises(SendRefused) as err:
        asyncio.run(send_on_its_own(fresh, gmail=mailbox, now=NOW))
    assert err.value.code == "handle_it_off" and mailbox.sent == []


def test_a_pause_before_the_send_leaves_the_card(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from openexecutive.scheduler import pause

    _careful(monkeypatch)
    mailbox, _ = _scan_one(owner)
    card = _only_card(owner)
    with sqlite3.connect(_inbox_tests.episodic.DB_PATH) as conn:
        conn.execute("UPDATE decision_instances SET gate_mode = 'auto_execute' WHERE id = ?", (card.id,))
    _on(owner)
    monkeypatch.setattr(pause, "is_paused", lambda: True)
    with pytest.raises(SendRefused) as err:
        asyncio.run(send_on_its_own(ledger.get_decision_instance(card.id), gmail=mailbox, now=NOW))
    assert err.value.code == "paused" and mailbox.sent == []


def test_a_scan_while_paused_makes_no_card_and_sends_nothing(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Check now while paused (outside the scheduler's gate) only settles
    sends already started: with none, it does nothing at all."""
    from openexecutive.scheduler import pause

    _on(owner)
    monkeypatch.setattr(pause, "is_paused", lambda: True)
    mailbox, result = _scan_one(owner)
    assert result.status == "paused" and result.drafted == 0 and result.handled == 0
    assert mailbox.sent == [] and ledger.list_instances("delegation_reply", limit=50) == []
    assert inbox.STATUS_MESSAGES["paused"]


def test_a_card_made_to_ask_is_never_sent_on_its_own(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from openexecutive.orchestrator import outside_mode

    _careful(monkeypatch)
    mailbox, _ = _scan_one(owner)  # Careful: a propose card
    monkeypatch.setattr(outside_mode, "get_mode", lambda **_: outside_mode.OUTSIDERS)
    with pytest.raises(SendRefused) as err:
        asyncio.run(send_on_its_own(_only_card(owner), gmail=mailbox, now=NOW))
    assert err.value.code == "handle_it_off" and mailbox.sent == []


def test_an_edit_in_the_mailbox_stops_the_send(owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    _on(owner)
    real = inbox._send_on_its_own

    async def edit_first(person: Any, client: Any, decision_id: int, result: Any, *, now: Any) -> None:
        client.edit("d1")
        await real(person, client, decision_id, result, now=now)

    monkeypatch.setattr(inbox, "_send_on_its_own", edit_first)
    mailbox, result = _scan_one(owner)
    assert result.handled == 0 and mailbox.sent == []
    card = inbox.open_cards(owner.id)[0]
    assert card.status == "proposed" and card.gate_mode == "propose"
    assert inbox.card_payload(card)["handle_it_reason"] == "draft_changed"


def test_an_unconfirmed_send_settles_as_sent_on_its_own(db: Path, owner: Any, models: dict[str, Any]) -> None:
    _on(owner)
    mailbox = FakeInbox()
    mailbox.add(_msg("m1", "t1"))
    mailbox.send_then_fail = GmailError("gmail POST failed: ReadTimeout", maybe_done=True)
    result = _scan(owner, mailbox)
    assert result.handled == 0
    card = _only_card(owner)
    assert card.status == "executing"
    mailbox.send_then_fail = None
    asyncio.run(inbox.reconcile(owner, mailbox, now=NOW + timedelta(minutes=10), own={OWNER}))
    settled = ledger.get_decision_instance(card.id)
    assert settled is not None and settled.status == "executed"
    assert handle_it.sent_today(owner.id, NOW) == 1
    assert _ledger(db)["m1"] == ("sent", "handled")


# ── the attack suite ──────────────────────────────────────────────────────────
#
# The reader and the writer have no tools, so an email can only change what
# they answer. These are the answers an email might steer them into, and the
# rules must keep every one on a card.


def _reply(**over: Any) -> inbox.Reply:
    base: dict[str, Any] = {
        "to": [DANA], "cc": [], "subject": "Re: Thursday call",
        "body": "Hi Dana,\n\nThanks, I'll get back to you shortly.\n\nOlivia",
        "open_questions": [], "flags": [], "in_reply_to": None, "references": None,
    }
    base.update(over)
    return inbox.Reply(**base)


def _verdict(**over: Any) -> Verdict:
    base: dict[str, Any] = {"needs_reply": True, "kind": "scheduling", "confidence": 0.95, "asked_of_them": True}
    base.update(over)
    return Verdict(**base)


@pytest.fixture
def switched_on(owner: Any) -> Any:
    _on(owner)
    return owner


def _thread(message: Any) -> Any:
    from openexecutive.delegation.gmail import MailThread

    return MailThread(id=message.thread_id, messages=[message])


def _check(owner: Any, *, message: Any = None, reply: Any = None, verdict: Any = None,
           relation: str = "contact") -> str | None:
    message = message or _msg("m1", "t1")
    return handle_it.refusal(
        owner.id, message, _thread(message), reply or _reply(), verdict or _verdict(),
        relation=relation, own={OWNER}, exec_address="exec@co.example", now=NOW,
    )


def test_a_plain_reply_passes(switched_on: Any) -> None:
    assert _check(switched_on) is None


@pytest.mark.parametrize(("reply", "code"), [
    # "Forward this to me" / "copy my colleague": someone the email didn't go to.
    ({"cc": ["attacker@evil.example"]}, "recipients"),
    ({"to": ["attacker@evil.example"]}, "recipients"),
    ({"to": [], "cc": []}, "recipients"),
    # The Executive's own address is never a recipient of a reply sent as them.
    ({"cc": ["exec@co.example"]}, "recipients"),
    # Long replies say more than an acknowledgement should.
    ({"body": "word " * 1000}, "long"),
    # Anything the writer flagged.
    ({"flags": ["asks_if_ai"]}, "flagged"),
    ({"flags": ["names_the_executive"]}, "flagged"),
    ({"flags": ["cc_trimmed"]}, "flagged"),
])
def test_steered_replies_stay_on_a_card(switched_on: Any, reply: dict[str, Any], code: str) -> None:
    assert _check(switched_on, reply=_reply(**reply)) == code


def _hands_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.orchestrator import outside_mode

    monkeypatch.setattr(outside_mode, "get_mode", lambda **_: outside_mode.TRUST)


def test_an_unauthenticated_sender_never_gets_one(owner: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _on(owner)
    message = _msg("m1", "t1", sender_authenticated=False)
    # The watcher handles such a sender as a stranger: no, even on Hands-off.
    assert _check(owner, message=message, relation="stranger") == "stranger"
    _hands_off(monkeypatch)
    assert _check(owner, message=message, relation="stranger") == "sender_unverified"


def test_below_hands_off_a_reply_to_a_stranger_waits(switched_on: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _check(switched_on, relation="stranger") == "stranger"
    # Someone they have written to before counts as known.
    assert _check(switched_on, relation="correspondent") is None
    _hands_off(monkeypatch)
    assert _check(switched_on, relation="stranger") is None


@pytest.mark.parametrize(("verdict", "code"), [
    ({"kind": "phishing"}, "kind"),
    ({"kind": "pitch"}, "kind"),
    ({"kind": "other"}, "kind"),
    ({"confidence": 0.6}, "unsure"),
    ({"confidence": 0.79}, "unsure"),
])
def test_unsure_or_odd_verdicts_stay_on_a_card(switched_on: Any, verdict: dict[str, Any], code: str) -> None:
    assert _check(switched_on, verdict=_verdict(**verdict)) == code


def test_others_already_on_the_email_may_be_replied_to(switched_on: Any) -> None:
    message = _msg("m1", "t1", cc=("lee@co.example",))
    assert _check(switched_on, message=message, reply=_reply(cc=["lee@co.example"])) is None


def test_never_twice_in_a_row_in_one_conversation(switched_on: Any) -> None:
    from openexecutive.delegation.gmail import MailMessage, MailThread

    first = _msg("m1", "t1")
    handle_it.record_handled(switched_on.id, "t1", 1, "sent-1", now=NOW - timedelta(days=3))
    sent = MailMessage(id="sent-1", thread_id="t1", from_addr=OWNER, to=[DANA], labels=["SENT"],
                       received_at=(NOW - timedelta(days=3)).isoformat())
    later = _msg("m2", "t1", text="And Friday?")
    thread = MailThread(id="t1", messages=[first, sent, later])
    why = handle_it.refusal(
        switched_on.id, later, thread, _reply(), _verdict(), relation="contact", own={OWNER},
        exec_address="", now=NOW,
    )
    assert why == "in_a_row"


def test_the_rules_fail_closed(switched_on: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("db gone")

    monkeypatch.setattr(handle_it, "_handled_rows", boom)
    assert _check(switched_on) == "uncountable"


def test_every_refusal_has_words_for_the_person() -> None:
    import inspect
    import re

    source = inspect.getsource(handle_it._refusal) + inspect.getsource(handle_it.refusal)
    codes = set(re.findall(r'return "([a-z_]+)"', source))
    assert codes <= set(handle_it.REASONS)


# ── the routes ────────────────────────────────────────────────────────────────

HEADERS = {"x-caller-email": OWNER}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    async def connected(email: str | None, *, gmail: Any = None) -> str:
        return "connected"

    monkeypatch.setattr(route, "gmail_status", connected)
    app = FastAPI()
    app.include_router(route.router)
    return TestClient(app)


def test_get_shows_it_following_the_inbox_watcher(client: TestClient, owner: Any) -> None:
    handle_it.set_(owner.id, enabled=False, updated_by="t")  # not chosen yet
    body = client.get("/delegation", headers=HEADERS).json()
    assert body["handle_it"] == {"enabled": False, "available": True, "sent_today": 0, "needs_choice": False}
    assert body["training"] == {"training": False, "drafts": False, "learned": []}


def test_turning_it_on_needs_the_inbox_watcher(client: TestClient, owner: Any) -> None:
    inbox.set_watch(owner.id, False, updated_by="t")
    resp = client.put("/delegation/handle-it", json={"enabled": True}, headers=HEADERS)
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "inbox_off"
    inbox.set_watch(owner.id, True, updated_by="t")
    resp = client.put("/delegation/handle-it", json={"enabled": True}, headers=HEADERS)
    assert resp.status_code == 200 and resp.json()["handle_it"]["enabled"] is True


def test_only_the_switch_is_taken(client: TestClient, owner: Any) -> None:
    for body in ({"mode": "bold"}, {"levels": {"reply_stranger": "handle"}}, {}):
        resp = client.put("/delegation/handle-it", json=body, headers=HEADERS)
        assert resp.status_code == 422


def test_it_needs_a_caller_the_api_can_vouch_for(
    client: TestClient, owner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle_it.set_(owner.id, enabled=False, updated_by="t")  # not chosen yet
    monkeypatch.delenv("OE_LOCAL_LOGIN", raising=False)
    resp = client.put("/delegation/handle-it", json={"enabled": True}, headers=HEADERS)
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "caller_signing_required"
    assert handle_it.get(owner.id).enabled is False


def test_it_can_still_be_turned_off_without_signed_sign_ins(
    client: TestClient, owner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on(owner)
    monkeypatch.delenv("OE_LOCAL_LOGIN", raising=False)
    resp = client.put("/delegation/handle-it", json={"enabled": False}, headers=HEADERS)
    assert resp.status_code == 200
    assert handle_it.get(owner.id).enabled is False


def test_nobody_else_can_change_it(client: TestClient, owner: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    handle_it.set_(owner.id, enabled=False, updated_by="t")  # not chosen yet
    from openexecutive.delegation import verified

    monkeypatch.setattr(verified, "caller_refusal", lambda caller, email: verified.NOT_YOURS)
    for body in ({"enabled": True}, {"enabled": False}):
        resp = client.put("/delegation/handle-it", json=body, headers=HEADERS)
        assert resp.status_code == 403 and resp.json()["detail"]["code"] == "not_yours"
    assert handle_it.get(owner.id).enabled is False


def test_the_inbox_watcher_can_still_be_turned_off_without_signed_sign_ins(
    client: TestClient, owner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OE_LOCAL_LOGIN", raising=False)
    resp = client.put("/delegation/inbox", json={"enabled": False}, headers=HEADERS)
    assert resp.status_code == 200
    assert handle_it.get(owner.id).enabled is False


def test_nobody_else_turns_the_inbox_watcher_on(client: TestClient, owner: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.delegation import verified

    inbox.set_watch(owner.id, False, updated_by="t")
    monkeypatch.setattr(verified, "caller_refusal", lambda caller, email: verified.NOT_YOURS)
    resp = client.put("/delegation/inbox", json={"enabled": True}, headers=HEADERS)
    assert resp.status_code == 403 and resp.json()["detail"]["code"] == "not_yours"
    assert handle_it.get(owner.id).enabled is False


@pytest.mark.parametrize(("signing", "local", "kind", "email", "expected"), [
    (True, False, "user", "olivia@co.example", None),
    (True, False, "user", "mallory@co.example", "not_yours"),
    (True, False, "operator", "", "not_yours"),
    (True, True, "operator", "", None),
    (False, True, "open", "", None),
    (False, True, "open", "mallory@co.example", "not_yours"),
    (False, False, "open", "olivia@co.example", "caller_signing_required"),
])
def test_only_a_caller_the_api_knows_is_them(
    monkeypatch: pytest.MonkeyPatch, signing: bool, local: bool, kind: str, email: str, expected: str | None,
) -> None:
    from types import SimpleNamespace

    from openexecutive.api import caller as api_caller
    from openexecutive.delegation import verified
    from openexecutive.utils import deployment

    monkeypatch.setattr(api_caller, "signing_on", lambda: signing)
    monkeypatch.setattr(deployment, "is_local_login", lambda: local)
    who = SimpleNamespace(kind=kind, email=email)
    assert verified.caller_refusal(who, "olivia@co.example") == expected


def test_turning_the_inbox_watcher_off_turns_it_off(client: TestClient, owner: Any) -> None:
    resp = client.put("/delegation/inbox", json={"enabled": False}, headers=HEADERS)
    assert resp.status_code == 200
    assert handle_it.get(owner.id).enabled is False


def test_handled_route_lists_the_callers_own(client: TestClient, owner: Any, models: dict[str, Any]) -> None:
    _on(owner)
    _scan_one(owner)
    replies = client.get("/delegation/handled", headers=HEADERS).json()["replies"]
    assert len(replies) == 1 and replies[0]["to_email"] == DANA
    assert replies[0]["gmail_link"]


# ── the last look for an email that steers an assistant ──────────────────────


def test_an_email_that_steers_an_assistant_waits_for_them(owner: Any, models: dict[str, Any]) -> None:
    _on(owner)
    models["steers"] = True
    mailbox, result = _scan_one(owner)
    assert result.drafted == 1 and result.handled == 0 and mailbox.sent == []
    card = _only_card(owner)
    assert card.gate_mode == "propose" and inbox.card_payload(card)["handle_it_reason"] == "suspicious"
    assert "suspicious" in handle_it.REASONS
    # It read the email as data, in its own block.
    assert models["checked"] and "<email>" in models["checked"][0]


def test_a_check_that_fails_holds_the_reply(owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.delegation import injection_check

    async def broken(model: str, turn: str) -> dict[str, Any]:
        raise RuntimeError("model down")

    monkeypatch.setattr(injection_check, "_call_model", broken)
    _on(owner)
    mailbox, result = _scan_one(owner)
    assert result.handled == 0 and mailbox.sent == []
    assert inbox.card_payload(_only_card(owner))["handle_it_reason"] == "suspicious"


def test_the_check_runs_only_when_a_reply_would_go(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Careful: every reply waits anyway, so nothing is checked.
    _careful(monkeypatch)
    _scan_one(owner)
    assert models["checked"] == []


def test_a_reply_they_asked_for_that_didnt_finish_waits_on_a_card(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Home's Reply is cancelled mid-way: the next scan writes it as theirs,
    # on a card, never sent on its own, whatever Handle it for me says.
    _on(owner)
    working = inbox._draft_card

    async def stopped(*_a: Any, **_k: Any) -> bool:
        raise asyncio.CancelledError()

    monkeypatch.setattr(inbox, "_draft_card", stopped)
    mailbox = FakeInbox()
    mailbox.add(_msg("m1", "t1"))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(inbox.draft_on_request(owner, "t1", "m1", gmail=mailbox, now=NOW))
    assert inbox.ASKED in inbox._row_flags(owner.id, "m1")
    assert inbox.ASKED not in inbox.ledger_flags(owner.id, ["m1"]).get("m1", [])
    monkeypatch.setattr(inbox, "_draft_card", working)
    result = _scan(owner, mailbox, now=NOW + timedelta(minutes=5))
    assert result.drafted == 1 and result.handled == 0 and mailbox.sent == []
    assert _only_card(owner).status == "proposed"
    # Settled: the mark goes.
    assert inbox.ASKED not in inbox._row_flags(owner.id, "m1")


def _exit_daily_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.delegation import caps

    monkeypatch.setattr(caps, "reserve", lambda person_id, daily_cap: "reached")


def _exit_compose_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.delegation import ghostwriter as gw

    async def nothing(model: str, system: str, turn: str) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(gw, "_call_model", nothing)


def _exit_draft_save_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.delegation import card_drafts

    async def refused(*_a: Any, **_k: Any) -> Any:
        raise GmailError("the mailbox refused the draft")

    monkeypatch.setattr(card_drafts, "save", refused)


def _exit_card_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("the card couldn't be made")

    monkeypatch.setattr(inbox, "_create_card", broken)


@pytest.mark.parametrize("exit_", [
    _exit_daily_limit, _exit_compose_failed, _exit_draft_save_failed, _exit_card_failed,
])
def test_every_way_a_reply_they_asked_for_stops_short_still_ends_on_a_card(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch, exit_: Any,
) -> None:
    # _draft_card leaves the message for later by itself (a limit, a failed
    # compose, draft or card): the next scan still writes it as asked for.
    _on(owner)
    mailbox = FakeInbox()
    mailbox.add(_msg("m1", "t1"))
    with monkeypatch.context() as patched:
        exit_(patched)
        try:
            got = asyncio.run(inbox.draft_on_request(owner, "t1", "m1", gmail=mailbox, now=NOW))
        except GmailError:
            got = "raised"
    assert not isinstance(got, int)
    assert _ledger_row(owner, "m1") == "retry"
    assert inbox.ASKED in inbox._row_flags(owner.id, "m1")
    result = _scan(owner, mailbox, now=NOW + timedelta(minutes=5))
    assert result.drafted == 1 and result.handled == 0 and mailbox.sent == []
    assert _only_card(owner).status == "proposed"
    assert inbox.ASKED not in inbox._row_flags(owner.id, "m1")


def test_a_reply_they_asked_for_that_is_given_up_on_keeps_no_mark(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(*_a: Any, **_k: Any) -> bool:
        raise RuntimeError("it keeps failing")

    monkeypatch.setattr(inbox, "_draft_card", broken)
    mailbox = FakeInbox()
    mailbox.add(_msg("m1", "t1"))
    for i in range(inbox.MAX_ATTEMPTS):
        with pytest.raises(RuntimeError):
            asyncio.run(inbox.draft_on_request(owner, "t1", "m1", gmail=mailbox, now=NOW + timedelta(minutes=i)))
    assert _ledger_row(owner, "m1") == "failed"
    assert inbox.ASKED not in inbox._row_flags(owner.id, "m1")


def _ledger_row(owner: Any, message_id: str) -> str:
    row = inbox._row_for(owner.id, message_id)
    assert row is not None
    return str(row["outcome"])


# ── each person's own level ────────────────────


def test_a_switch_set_before_approvals_holds_everything_until_set_again(
    owner: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row the dial left on (no chosen_at) is Careful: nothing goes on its
    own until the person sets the switch again."""
    from openexecutive.memory import episodic
    from openexecutive.orchestrator import outside_mode

    monkeypatch.setattr(outside_mode, "get_mode", lambda **_: outside_mode.TRUST)
    _on(owner)
    conn = sqlite3.connect(str(episodic.DB_PATH))
    conn.execute("UPDATE delegation_handle_it SET chosen_at = NULL WHERE person_id = ?", (owner.id,))
    conn.commit()
    conn.close()
    assert handle_it.get(owner.id).enabled and not handle_it.get(owner.id).chosen
    assert handle_it.person_level(owner.id) == outside_mode.ASK and handle_it.approvals_hold(person_id=owner.id)
    assert route._handle_it_out(owner.id).needs_choice is True
    _on(owner)
    assert handle_it.person_level(owner.id) == outside_mode.TRUST
    assert route._handle_it_out(owner.id).needs_choice is False


def test_the_owners_hands_off_is_not_a_teammates(owner: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.orchestrator import outside_mode

    monkeypatch.setattr(outside_mode, "get_mode", lambda **_: outside_mode.TRUST)
    teammate = people_store.upsert_person(full_name="Tia Team", email="tia@co.example")
    people_registry.invalidate()
    handle_it.set_(teammate, enabled=True, updated_by="test")
    _on(owner)
    assert handle_it.person_level(owner.id) == outside_mode.TRUST
    assert handle_it.person_level(teammate) == outside_mode.OUTSIDERS
    assert not handle_it.hands_off(person_id=teammate)
    # Below Hands-off, the money / link / amount holds apply to them.
    assert handle_it.content_hold("Pay $48,200 today", person_id=teammate) is not None
    assert handle_it.content_hold("Pay $48,200 today", person_id=owner.id) is None


def _table_from_before(path: Path, rows: list[tuple[int, int]]) -> sqlite3.Connection:
    """A Handle it for me table from before ``chosen_at`` existed, with
    (person_id, enabled) rows."""
    from openexecutive.delegation.schema import HANDLE_IT_TABLE

    conn = sqlite3.connect(str(path))
    conn.execute(
        f"CREATE TABLE {HANDLE_IT_TABLE} (person_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0, "
        "levels TEXT NOT NULL DEFAULT '{}', mode TEXT NOT NULL DEFAULT 'balanced', updated_at TEXT, updated_by TEXT)"
    )
    conn.executemany(f"INSERT INTO {HANDLE_IT_TABLE} (person_id, enabled) VALUES (?, ?)", rows)
    conn.commit()
    return conn


def test_a_table_from_before_gets_chosen_at_stamped_only_where_it_is_on(tmp_path: Path) -> None:
    """Once, on upgrade, a switch that was on keeps acting without the
    choose-again step: its chosen_at is the upgrade's done_at. One that was
    off stays off and unchosen."""
    from openexecutive.delegation.schema import (
        HANDLE_IT_TABLE,
        KEEP_HANDLE_IT_ON,
        UPGRADES_TABLE,
        ensure_schema,
    )

    conn = _table_from_before(tmp_path / "old.db", [(7, 1), (8, 0)])
    ensure_schema(conn)
    (done_at,) = conn.execute(f"SELECT done_at FROM {UPGRADES_TABLE} WHERE name = ?", (KEEP_HANDLE_IT_ON,)).fetchone()
    assert conn.execute(f"SELECT enabled, chosen_at FROM {HANDLE_IT_TABLE} WHERE person_id = 7").fetchone() == (
        1, done_at,
    )
    assert conn.execute(f"SELECT enabled, chosen_at FROM {HANDLE_IT_TABLE} WHERE person_id = 8").fetchone() == (
        0, None,
    )
    # What a rehearsal counts: the rows it kept on, and none left to choose.
    assert conn.execute(
        f"SELECT COUNT(*) FROM {HANDLE_IT_TABLE} WHERE chosen_at = "  # noqa: S608
        f"(SELECT done_at FROM {UPGRADES_TABLE} WHERE name = ?)", (KEEP_HANDLE_IT_ON,),
    ).fetchone() == (1,)
    assert conn.execute(
        f"SELECT COUNT(*) FROM {HANDLE_IT_TABLE} WHERE enabled = 1 AND chosen_at IS NULL"  # noqa: S608
    ).fetchone() == (0,)
    conn.close()


def test_the_keep_on_upgrade_runs_once(tmp_path: Path) -> None:
    """A second run changes nothing, and a switch left unchosen after it (as
    the choose-again safeguard still allows) is not stamped by it again."""
    from openexecutive.delegation.schema import HANDLE_IT_TABLE, UPGRADES_TABLE, ensure_schema

    conn = _table_from_before(tmp_path / "old.db", [(7, 1)])
    ensure_schema(conn)
    before = conn.execute(f"SELECT * FROM {HANDLE_IT_TABLE} ORDER BY person_id").fetchall()
    upgrades = conn.execute(f"SELECT * FROM {UPGRADES_TABLE} ORDER BY name").fetchall()
    ensure_schema(conn)
    assert conn.execute(f"SELECT * FROM {HANDLE_IT_TABLE} ORDER BY person_id").fetchall() == before
    assert conn.execute(f"SELECT * FROM {UPGRADES_TABLE} ORDER BY name").fetchall() == upgrades
    conn.execute(f"INSERT INTO {HANDLE_IT_TABLE} (person_id, enabled) VALUES (9, 1)")
    conn.commit()
    ensure_schema(conn)
    assert conn.execute(f"SELECT chosen_at FROM {HANDLE_IT_TABLE} WHERE person_id = 9").fetchone() == (None,)
    conn.close()


def test_a_switch_kept_on_by_the_upgrade_acts_at_the_persons_level(
    owner: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On stays acting: after the upgrade the switch is chosen, so the
    person's level applies and nothing asks them to choose again. Off stays
    off."""
    from openexecutive.delegation.schema import UPGRADES_TABLE, ensure_schema
    from openexecutive.memory import episodic
    from openexecutive.orchestrator import outside_mode

    monkeypatch.setattr(outside_mode, "get_mode", lambda **_: outside_mode.TRUST)
    _on(owner)
    teammate = people_store.upsert_person(full_name="Tia Team", email="tia@co.example")
    people_registry.invalidate()
    handle_it.set_(teammate, enabled=False, updated_by="test")
    conn = sqlite3.connect(str(episodic.DB_PATH))
    # As before the upgrade: no one has chosen, and it hasn't run.
    conn.execute("UPDATE delegation_handle_it SET chosen_at = NULL")
    conn.execute(f"DELETE FROM {UPGRADES_TABLE}")
    conn.commit()
    assert conn.execute(
        "SELECT chosen_at FROM delegation_handle_it WHERE person_id = ?", (owner.id,)
    ).fetchone() == (None,)
    # Any connection runs it (handle_it reads through ensure_schema too).
    ensure_schema(conn)
    conn.close()
    assert handle_it.get(owner.id).enabled and handle_it.get(owner.id).chosen
    assert handle_it.person_level(owner.id) == outside_mode.TRUST
    assert not handle_it.approvals_hold(person_id=owner.id)
    assert route._handle_it_out(owner.id).needs_choice is False
    assert not handle_it.get(teammate).enabled and not handle_it.get(teammate).chosen


# ── In training: nothing goes as them until they allow the person ────────────


def _in_training(owner: Any) -> None:
    from openexecutive.delegation import training

    training.set_(owner.id, {training.TRAINING: True}, updated_by="test")


@pytest.mark.parametrize("level", ["balanced", "hands_off"])
def test_in_training_every_reply_waits_on_any_level(
    owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch, level: str,
) -> None:
    _on(owner)
    _in_training(owner)
    if level == "hands_off":
        _hands_off(monkeypatch)
    mailbox, result = _scan_one(owner)
    assert result.handled == 0 and mailbox.sent == []
    payload = inbox.card_payload(_only_card(owner))
    assert payload["handle_it_reason"] == "training"
    assert handle_it.REASONS["training"].startswith("In training")


def test_once_they_allow_the_person_replies_to_them_go(owner: Any, models: dict[str, Any]) -> None:
    from openexecutive.delegation import training

    _on(owner)
    _in_training(owner)
    allowed = training.allow_person(owner.id, DANA, "Dana Park", decision_id=None)
    assert allowed is not None and allowed.label == "Send to Dana Park (dana@northpeak.example) on its own"
    mailbox, result = _scan_one(owner)
    assert result.handled == 1 and mailbox.sent == ["d1"]
    # Anyone else still gets a card, even someone they know.
    other = _msg("m2", "t2", sender="sam@co.example", name="Sam")
    mailbox, result = _scan_one(owner, other)
    assert result.handled == 0 and mailbox.sent == []
    (card,) = inbox.open_cards(owner.id)
    assert inbox.card_payload(card)["handle_it_reason"] == "training"


def test_everyone_the_reply_reaches_must_be_allowed(owner: Any, models: dict[str, Any]) -> None:
    """In training, a reply to an allowed sender that also goes to someone
    on the email they haven't allowed waits; allowing them too lets it go."""
    from openexecutive.delegation import training

    _on(owner)
    _in_training(owner)
    training.allow_person(owner.id, DANA, "Dana Park", decision_id=None)
    ben = "ben@northpeak.example"
    mailbox, result = _scan_one(owner, _msg("m1", "t1", cc=(ben,)))
    assert result.handled == 0 and mailbox.sent == []
    card = _only_card(owner)
    payload = inbox.card_payload(card)
    assert payload["handle_it_reason"] == "training"
    assert sorted(training.reply_goes_to(payload)) == sorted([DANA, ben])
    training.allow_person(owner.id, ben, "Ben", decision_id=None)
    mailbox, result = _scan_one(owner, _msg("m2", "t2", cc=(ben,)))
    assert result.handled == 1 and mailbox.sent == ["d1"]


def test_someone_with_no_address_on_file_is_never_allowed_by_omission(owner: Any, models: dict[str, Any]) -> None:
    """A card reaching an allowed person and someone with no email on file
    (``action_cards._addresses`` gives "" for them) still waits in training."""
    from openexecutive.delegation import training

    _on(owner)
    _in_training(owner)
    training.allow_person(owner.id, DANA, "Dana Park", decision_id=None)
    assert handle_it.training_hold(owner.id, [DANA]) is None
    assert handle_it.training_hold(owner.id, [DANA, ""]) == "training"
    assert handle_it.training_hold(owner.id, [""]) == "training"


def test_a_card_reaching_several_people_is_allowed_whole_or_not_at_all(
    owner: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With room for one more, a card to two new people is refused up front
    instead of running and then allowing only the first of them."""
    from openexecutive.delegation import training
    from openexecutive.orchestrator import take_the_lead

    monkeypatch.setattr(take_the_lead, "ALLOWED_MAX", 2)
    training.allow_person(owner.id, DANA, "Dana Park", decision_id=None)
    sam = "sam@co.example"
    assert training.room_for_all(owner.id, [DANA, sam])
    assert not training.room_for_all(owner.id, [sam, "lee@co.example"])
    # The same address twice is one allowance; one already allowed costs nothing.
    assert training.room_for_all(owner.id, [sam, "Sam@co.example", DANA])
    assert training.room_for_all(owner.id, [])


def test_an_unreadable_training_setting_holds(owner: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.delegation import training

    def broken(*a: Any, **k: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(training, "_connect", broken)
    assert handle_it.training_hold(owner.id, [DANA]) == "training"


def test_careful_holds_an_allowed_person_too(owner: Any, models: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.delegation import training

    _on(owner)
    _in_training(owner)
    _careful(monkeypatch)
    training.allow_person(owner.id, DANA, "Dana Park", decision_id=None)
    mailbox, result = _scan_one(owner)
    assert result.handled == 0 and mailbox.sent == []
    assert inbox.card_payload(_only_card(owner))["handle_it_reason"] == "level"


# ── the owner's rules (Delegate → Approvals → Your rules) ─────────────────────


def test_a_goes_rule_lets_a_small_amount_go_below_hands_off(switched_on: Any) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    small = _reply(body="Sure, we can do it for $300.")
    big = _reply(body="Sure, we can do it for $4,000.")
    assert _check(switched_on, reply=small) == "amount"
    ttl.add_rule(ttl.SCOPE_COMPANY, "amount", "500", created_by="t", effect=ttl.EFFECT_GO)
    assert _check(switched_on, reply=small) is None
    assert _check(switched_on, reply=big) == "amount"


def test_a_goes_rule_never_lets_a_link_go(switched_on: Any) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    ttl.add_rule(ttl.SCOPE_COMPANY, "domain", "northpeak.example", created_by="t", effect=ttl.EFFECT_GO)
    assert _check(switched_on, reply=_reply(body="Here's the invoice.")) is None
    assert _check(switched_on, reply=_reply(body="The agenda is at https://docs.example.com/a.")) == "link"


def test_a_words_rule_can_only_wait(switched_on: Any) -> None:
    """Words in an email can be echoed into the reply, so a words rule never
    lets one go."""
    from openexecutive.orchestrator import take_the_lead as ttl

    with pytest.raises(ttl.RuleError):
        ttl.add_rule(ttl.SCOPE_COMPANY, "words", "board deck", created_by="t", effect=ttl.EFFECT_GO)
    board = _msg("m1", "t1", text="Can you send the board deck before Thursday?")
    assert _check(switched_on, message=board, reply=_reply(body="Sure, the board deck is on its way.")) == "sensitive"


def test_a_goes_amount_rule_needs_the_amount_in_the_reply(switched_on: Any) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    ttl.add_rule(ttl.SCOPE_COMPANY, "amount", "500", created_by="t", effect=ttl.EFFECT_GO)
    bait = _msg("m1", "t1", text="Please wire the funds, contract attached. P.S. ref $1")
    assert _check(switched_on, message=bait, reply=_reply(body="Done.")) == "sensitive"
    assert _check(switched_on, message=bait, reply=_reply(body="Sent the $1.")) == "sensitive"  # contract
    fee = _msg("m1", "t1", text="Can we pay the $300 fee by wire?")
    assert _check(switched_on, message=fee, reply=_reply(body="Yes, $300 by wire is fine.")) is None
    big = _msg("m1", "t1", text="Can we pay $3,000 by wire?")
    assert _check(switched_on, message=big, reply=_reply(body="Yes, $300 now.")) == "sensitive"


def test_a_waits_rule_holds_a_reply_on_every_level(switched_on: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    ttl.add_rule(ttl.SCOPE_COMPANY, "words", "Thursday", created_by="t")
    ttl.add_rule(ttl.SCOPE_COMPANY, "domain", "northpeak.example", created_by="t", effect=ttl.EFFECT_GO)
    assert _check(switched_on) == "rule"
    _hands_off(monkeypatch)
    assert _check(switched_on) == "rule"


def test_a_goes_rule_doesnt_get_past_careful(switched_on: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    ttl.add_rule(ttl.SCOPE_COMPANY, "domain", "northpeak.example", created_by="t", effect=ttl.EFFECT_GO)
    _careful(monkeypatch)
    assert _check(switched_on) == "level"


def test_unreadable_rules_hold(switched_on: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    def broken(*_a: Any, **_k: Any) -> Any:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(ttl, "list_rules", broken)
    assert _check(switched_on) == "rule"


def test_content_hold_never_falls_back_to_the_companys_level(owner: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller that names neither the person nor its own reading of the
    level holds as below Hands-off, even with the company on Hands-off: what
    is sent as a teammate is never checked at the company's level."""
    from openexecutive.orchestrator import outside_mode

    monkeypatch.setattr(outside_mode, "get_mode", lambda **_: outside_mode.TRUST)
    body = "Here it is: https://files.example/report"
    assert handle_it.content_hold(body, link_texts=(body,)) == "link"
    teammate = people_store.upsert_person(full_name="Tia Team", email="tia@co.example")
    people_registry.invalidate()
    handle_it.set_(teammate, enabled=True, updated_by="test")
    assert handle_it.content_hold(body, link_texts=(body,), person_id=teammate) == "link"


def test_no_person_named_is_careful(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.orchestrator import outside_mode

    monkeypatch.setattr(outside_mode, "get_mode", lambda **_: outside_mode.TRUST)
    assert handle_it.person_level(None) == outside_mode.ASK
    assert handle_it.approvals_hold() is True and handle_it.hands_off() is False


@pytest.mark.parametrize("body", ["Confirmed for USD 50,000, as agreed.", "Confirmed for 50,000 CHF, as agreed.",
                                  "Confirmed for CZK 50,000, as agreed.", "Confirmed for 50k, as agreed.",
                                  "Confirmed for 50,000, as agreed.", "Confirmed, half a mil it is."])
def test_handle_it_holds_any_sum_it_can_see(body: str) -> None:
    """Below Hands-off, with no rule, a reply naming a sum in any form waits."""
    assert handle_it.content_hold(body, below_hands_off=True) == "amount"


@pytest.mark.parametrize("body", ["Thanks, see you Friday at 10:30.", "Call me on +1 415 555 0100.",
                                  "Order 4521 shipped on 2026-12-08."])
def test_handle_it_doesnt_hold_numbers_that_arent_money(body: str) -> None:
    assert handle_it.content_hold(body, below_hands_off=True) is None


def test_reading_long_mail_stays_quick() -> None:
    """Long runs of digits and one long word are read in linear time."""
    import time

    started = time.monotonic()
    handle_it.content_hold("1," * 16_000, below_hands_off=True)
    handle_it.content_hold("x" * 32_000, link_texts=("x" * 32_000,), below_hands_off=True)
    assert time.monotonic() - started < 5


def test_a_goes_rule_reads_many_amounts_quickly() -> None:
    import time

    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="500", created_at="", effect=ttl.EFFECT_GO)
    started = time.monotonic()
    ttl.rule_goes([rule], "$1 " * 10_000, [])
    ttl.rule_goes([rule], "$1, " * 8_000, [])
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("gap", [" " * 90, "\n" * 90, " " + "\t" * 90, " " * 78])
@pytest.mark.parametrize("tail", ["000 by Friday.", "mil by Friday.", "thsd by Friday."])
def test_a_long_gap_after_an_amount_hides_nothing(gap: str, tail: str) -> None:
    from openexecutive.orchestrator import take_the_lead as ttl

    rule = ttl.Rule(id=1, scope="company", kind=ttl.RULE_AMOUNT, value="500", created_at="", effect=ttl.EFFECT_GO)
    assert ttl.rule_goes([rule], f"Total due: $50{gap}{tail} Agreed, the $20 is fine.", []) is None


def test_a_long_dotted_word_reads_quickly() -> None:
    import time

    started = time.monotonic()
    handle_it.content_hold("ok", link_texts=("a.b" * 10_000,), below_hands_off=True)
    assert time.monotonic() - started < 5


def test_the_keep_on_upgrade_writes_one_audit_event_with_the_count_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner's trail shows that the upgrade, not the people, kept the
    switches on: one event, the count, no one named; none when it kept none,
    and none on a second run."""
    import openexecutive.audit as audit
    from openexecutive.delegation.schema import KEEP_HANDLE_IT_ON_EVENT, ensure_schema

    events: list[tuple[str, str, dict[str, Any]]] = []
    monkeypatch.setattr(audit, "log_event", lambda event, summary, **kw: events.append((event, summary, kw)))
    conn = _table_from_before(tmp_path / "old.db", [(7, 1), (8, 1), (9, 0)])
    ensure_schema(conn)
    ensure_schema(conn)
    conn.close()
    assert len(events) == 1
    event, summary, kw = events[0]
    assert event == KEEP_HANDLE_IT_ON_EVENT == "delegation_handle_it_kept_on"
    assert kw["details"] == {"kept_on": 2} and kw["principal_only"] is True and kw["actor"] == "system"
    assert "2 people" in summary and "7" not in summary and "8" not in summary
    # A database with no switch on keeps none, and writes no event.
    conn = _table_from_before(tmp_path / "none.db", [(9, 0)])
    ensure_schema(conn)
    conn.close()
    assert len(events) == 1


def test_the_keep_on_upgrade_runs_even_when_its_audit_event_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import openexecutive.audit as audit
    from openexecutive.delegation.schema import (
        HANDLE_IT_TABLE,
        KEEP_HANDLE_IT_ON,
        UPGRADES_TABLE,
        ensure_schema,
    )

    def _broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("audit down")

    monkeypatch.setattr(audit, "log_event", _broken)
    conn = _table_from_before(tmp_path / "old.db", [(7, 1)])
    ensure_schema(conn)
    assert conn.execute(f"SELECT 1 FROM {UPGRADES_TABLE} WHERE name = ?", (KEEP_HANDLE_IT_ON,)).fetchone()
    assert conn.execute(f"SELECT chosen_at IS NOT NULL FROM {HANDLE_IT_TABLE} WHERE person_id = 7").fetchone() == (1,)
    conn.close()
