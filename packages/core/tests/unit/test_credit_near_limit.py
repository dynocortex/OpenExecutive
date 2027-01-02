"""A warning before a customer reaches its credit limit
(credit_near_limit): ERPNext's daily check, or a draft order's save with its
amount, names the same readers a credit hold does, on an install that
lists it in ERPNEXT_NAMED_KINDS (these tests list it). Taken only in the shape
agreed with oe_connector; private, the named readers' and the principal's
alone; no evidence, nothing suggested."""
# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
from __future__ import annotations

import json
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.alerts import store as alert_store
from openexecutive.alerts.models import PRIVATE_ALERT_TAG
from openexecutive.integrations import erpnext_events

from .test_credit_hold_named import roster  # noqa: F401
from .test_erpnext_events import _post, site  # noqa: F401

# The two shapes as oe_connector builds them: a byte copy of its
# tests/fixtures/openexecutive/alert_evidence_vector.json (feat/credit-near-limit, 0ee136de).
_VECTOR = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "erpnext" / "alert_evidence_vector.json").read_text(encoding="utf-8")
)["credit_near_limit"]
DAILY: dict[str, Any] = _VECTOR["daily"]
SAVE: dict[str, Any] = _VECTOR["save"]


@pytest.fixture(autouse=True)
def _listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """This install lists the kind, as one that wants its readers named does."""
    monkeypatch.setenv("ERPNEXT_NAMED_KINDS", "credit_hold,credit_near_limit")


@pytest.mark.parametrize("event", [DAILY, SAVE], ids=["daily", "save"])
def test_each_shape_is_taken_private_with_its_readers(site: SimpleNamespace, event: dict[str, Any]) -> None:
    assert _post(site, {"events": [event]}).json() == {"accepted": 1}
    (scheduled,) = site.scheduled
    assert scheduled.private is True
    [parsed] = erpnext_events.parse_events({"events": [event]})
    assert parsed["for_users"] == event["for_users"] == ["controller@example.com"]
    assert parsed["suggest"] is None and parsed["evidence"] is None


@pytest.mark.parametrize(("key", "title"), [
    # Keys: names in it, not its hash, a malformed order.
    ("Aurora Components:Harbor Electric", "Harbor Electric is at 91% of its credit limit"),
    ("credit_near:0123456789ABCDEF01234567", "Harbor Electric is at 91% of its credit limit"),
    ("credit_near:0123456789abcdef0123456", "Harbor Electric is at 91% of its credit limit"),
    ("credit_near:0123456789abcdef01234567:SO 1043", "With SO 1043, Harbor Electric would be at 91% of its credit limit"),
    # Titles: the other sentence, another order, a percent out of range, a free tail.
    ("credit_near:0123456789abcdef01234567", "With SO-1, Harbor Electric would be at 91% of its credit limit"),
    ("credit_near:0123456789abcdef01234567:SO-1", "Harbor Electric is at 91% of its credit limit"),
    ("credit_near:0123456789abcdef01234567:SO-1", "With SO-2, Harbor Electric would be at 91% of its credit limit"),
    ("credit_near:0123456789abcdef01234567", "Harbor Electric is at 0% of its credit limit"),
    ("credit_near:0123456789abcdef01234567", "Harbor Electric is at 1000% of its credit limit"),
    ("credit_near:0123456789abcdef01234567", "Harbor Electric is at 91% of its credit limit. Raise it now"),
    ("credit_near:0123456789abcdef01234567", " is at 91% of its credit limit"),
])
def test_anything_else_is_dropped(site: SimpleNamespace, key: str, title: str) -> None:
    event = {**DAILY, "key": key, "title": title}
    assert _post(site, {"events": [event]}).json() == {"accepted": 0}


def test_it_names_at_most_five_readers_only_where_this_install_lists_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Like every kind, it names readers only where ERPNEXT_NAMED_KINDS lists
    it (default credit_hold alone), and then at most five."""
    users = [f"u{i}@co.com" for i in range(8)]
    described = [{"id": u, "email": u, "full_name": "x"} for u in users]
    event = {**DAILY, "for_users": users, "users": described}
    monkeypatch.setattr(erpnext_events, "named_kinds", lambda: frozenset({"credit_hold"}))
    [parsed] = erpnext_events.parse_events({"events": [event]})
    assert parsed["for_users"] == []
    monkeypatch.setattr(erpnext_events, "named_kinds", lambda: frozenset({"credit_hold", "credit_near_limit"}))
    [parsed] = erpnext_events.parse_events({"events": [event]})
    assert len(parsed["for_users"]) == erpnext_events.MAX_NAMED == 5


def _named(event: dict[str, Any]) -> list[str]:
    [parsed] = erpnext_events.parse_events({"events": [event]})
    return list(parsed["for_users"])


def test_ids_are_read_through_users_by_address() -> None:
    """With random User IDs an ID is no address: each is read through its
    ``users`` row, and the full name is never kept."""
    event = {
        **DAILY,
        "for_users": ["7f3a9c1e2b", "a0b1c2d3e4"],
        "users": [
            {"id": "7f3a9c1e2b", "email": "Controller@Example.com", "full_name": "C***r"},
            {"id": "a0b1c2d3e4", "email": "clerk@example.com", "full_name": "C***k"},
        ],
    }
    assert _named(event) == ["controller@example.com", "clerk@example.com"]
    [parsed] = erpnext_events.parse_events({"events": [event]})
    assert "users" not in parsed and "C***r" not in repr(parsed)


def test_an_id_without_a_row_or_an_address_names_no_one() -> None:
    event = {
        **DAILY,
        "for_users": ["7f3a9c1e2b", "no-row", "a0b1c2d3e4"],
        "users": [
            {"id": "7f3a9c1e2b", "email": None, "full_name": "C***r"},
            {"id": "a0b1c2d3e4", "email": "clerk@example.com", "full_name": "C***k"},
        ],
    }
    assert _named(event) == ["clerk@example.com"]
    # An ID that looks like an address is still read through users, never as one.
    assert _named({**DAILY, "for_users": ["boss@example.com"], "users": []}) == []


@pytest.mark.parametrize("users", [
    None, "controller@example.com", {"id": "x"},
    [{"id": "controller@example.com", "email": "controller@example.com"}],
    [{"id": "controller@example.com", "email": "controller@example.com", "full_name": "x", "role": "y"}],
    [{"id": 7, "email": "controller@example.com", "full_name": "x"}],
    [{"id": "controller@example.com", "email": 7, "full_name": "x"}],
    [{"id": "controller@example.com", "email": "a@example.com", "full_name": "x"},
     {"id": "controller@example.com", "email": "b@example.com", "full_name": "x"}],
    [{"id": f"u{i}", "email": None, "full_name": "x"} for i in range(51)],
], ids=["null", "string", "object", "short-row", "extra-key", "int-id", "int-email", "repeated-id", "too-many"])
def test_users_not_in_its_shape_names_no_one(users: Any) -> None:
    """Never a guess: the principal's event keeps no reader, and a reader
    group's is dropped whole."""
    assert _named({**DAILY, "users": users}) == []
    group = {**DAILY, "users": users, "readers_only": True}
    assert erpnext_events.parse_events({"events": [group]}) == []


def test_without_users_an_id_is_the_address() -> None:
    """oe_connector before it sent ``users``: the ID is the address."""
    old = {k: v for k, v in DAILY.items() if k != "users"}
    assert _named(old) == ["controller@example.com"]


def test_it_opens_no_record() -> None:
    alert = SimpleNamespace(source="erpnext", dedup_key=f"private:erpnext:credit_near_limit:{DAILY['key']}")
    assert erpnext_events.record_for(alert) is None


def test_only_its_named_readers_and_the_principal_see_it_and_contacts_never(roster: SimpleNamespace) -> None:
    from openexecutive.api.routes.today import _board_alerts
    from openexecutive.orchestrator.artifact_records import viewer_for_person
    from openexecutive.people import registry as people_registry
    from openexecutive.people import store as people_store

    buyer = people_store.upsert_person(full_name="Bea Buyer", email="bea@customer.com", kind="contact")
    people_registry.invalidate()
    named = erpnext_events.named_person_ids(["sara@co.com", "bea@customer.com"])
    assert named == [roster.sara] and buyer not in named
    alert_id = alert_store.insert_alert(
        source="erpnext", external_id=f"erpnext:credit_near_limit:{DAILY['key']}:2026-11",
        severity="medium", headline=DAILY["title"], body="b",
        topic_tags=[PRIVATE_ALERT_TAG, *(f"named:{p}" for p in named)],
        routed_to_person_id=roster.principal, db_path=roster.db,
    )
    assert alert_id is not None
    now = datetime.now(UTC)

    def ids(person: int, principal: bool = False) -> list[int]:
        return [a.id for a in _board_alerts(now, include_private=principal, viewer=viewer_for_person(person))]

    assert alert_id in ids(roster.sara)
    assert alert_id not in ids(roster.other)
    assert alert_id not in ids(buyer)
    assert alert_id in ids(roster.principal, principal=True)
    assert alert_id not in [a.id for a in _board_alerts(now, include_private=False, viewer=None)]


def test_a_title_too_long_to_check_whole_is_dropped_not_cut(site: SimpleNamespace) -> None:
    """Cut to 200 characters, a longer title could end in the shape with
    another percent: "<name ...> is at 5% of its credit limit" taken for a
    97% warning."""
    name = "N" * 171 + " is at 5% of its credit limit"
    event = {**DAILY, "title": f"{name} is at 97% of its credit limit"}
    # Cut at 200, it is exactly the daily shape, saying 5%.
    assert len(name) == 200 and erpnext_events._credit_near_shape(DAILY["key"], name)
    assert _post(site, {"events": [event]}).json() == {"accepted": 0}


def test_evidence_on_a_credit_card_is_never_kept() -> None:
    table = {"heading": "Open orders", "currency": "USD", "columns": [], "rows": []}
    [parsed] = erpnext_events.parse_events({"events": [{**DAILY, "evidence": [table]}]})
    assert parsed["evidence"] is None


def _decision(action: str = "Raise their limit to 80,000 now.") -> Any:
    from openexecutive.alerts.models import AlertChannel, AlertSeverity, TriageDecision

    return TriageDecision(
        alert=True, severity=AlertSeverity.HIGH, headline="Raise Harbor's limit",
        body="Raise the limit to 80,000 and release the order.", suggested_action=action,
        channels=[AlertChannel.PERSISTED], topic_tags=["finance"], dedup_key="k",
    )


def _save(order: str) -> dict[str, Any]:
    key = SAVE["key"].rsplit(":", 1)[0]
    return {**SAVE, "key": f"{key}:{order}", "title": f"With {order}, Harbor Electric Co-op would be at 91% of its credit limit"}


def _through_the_pipeline(
    roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, events: list[dict[str, Any]],
    triaged: str = "Raise their limit to 80,000 now.", quiet: frozenset[int] = frozenset(), dropped: bool = False,
) -> tuple[list[Any], list[list[int]]]:
    """Each event as the route schedules it, through the real pipeline with
    triage stubbed (it suggests advice) and the DM push recorded."""
    import asyncio

    from openexecutive.alerts import dispatcher, pipeline

    async def triage(self: Any, event: Any, **_: Any) -> Any:
        return _decision(triaged).model_copy(update={"alert": not dropped})

    async def dispatch_all(*_a: Any, **_k: Any) -> None:
        return None

    pushed: list[list[int]] = []

    async def push(alert: Any, ids: list[int], **_: Any) -> int:
        if any(i in quiet for i in ids):
            return 0
        pushed.append(list(ids))
        return len(ids)

    scheduled: list[Any] = []
    monkeypatch.setattr("openexecutive.agents.triage.TriageAgent.triage", triage)
    monkeypatch.setattr(dispatcher, "dispatch_all", dispatch_all)
    monkeypatch.setattr(dispatcher, "push_to_named", push)
    monkeypatch.setattr(pipeline, "_ground_decision", lambda d, *_a: d)
    monkeypatch.setattr("openexecutive.alerts.pipeline.schedule_evaluation", scheduled.append)
    monkeypatch.setattr("openexecutive.audit.log_event", lambda *_a, **_k: None)
    monkeypatch.setattr(pipeline, "_recent_event_ts", deque(maxlen=pipeline._RATE_LIMIT_PER_MIN))
    for raw in events:
        readers = ["sara@co.com", "ben@co.com"]
        described = [{"id": u, "email": u, "full_name": "x"} for u in readers]
        [parsed] = erpnext_events.parse_events({"events": [{**raw, "for_users": readers, "users": described}]})
        erpnext_events._schedule(parsed)
    alerts = []
    for event in scheduled:
        _, alert_id = asyncio.run(pipeline.evaluate_and_dispatch(event, db_path=roster.db))
        alerts.append(alert_store.get_alert(alert_id, db_path=roster.db) if alert_id is not None else None)
    return alerts, pushed


def test_a_burst_of_saves_is_a_card_each_and_one_message_per_reader(
    roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    orders = [f"SAL-ORD-2026-0004{i}" for i in range(1, 6)]
    alerts, pushed = _through_the_pipeline(roster, monkeypatch, [_save(o) for o in orders])
    assert len({a.id for a in alerts}) == 5
    assert pushed == [[roster.sara], [roster.ben]]


def test_another_customers_save_and_the_daily_warning_still_message(
    roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = {**_save("SAL-ORD-2026-00099"), "key": "credit_near:ffffffffffffffffffffffff:SAL-ORD-2026-00099"}
    _, pushed = _through_the_pipeline(
        roster, monkeypatch, [_save("SAL-ORD-2026-00041"), _save("SAL-ORD-2026-00042"), other, DAILY],
    )
    assert pushed == [[roster.sara], [roster.ben], [roster.sara], [roster.ben], [roster.sara, roster.ben]]


def test_a_daily_warning_first_doesnt_silence_the_days_saves(
    roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, pushed = _through_the_pipeline(roster, monkeypatch, [DAILY, _save("SAL-ORD-2026-00041")])
    assert pushed == [[roster.sara, roster.ben], [roster.sara], [roster.ben]]


def test_a_message_not_sent_leaves_the_day_to_the_next_save(
    roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sara is in her quiet hours at the first save: nothing reached her, so
    the next save that day still tells her (and not Ben twice)."""
    first = _save("SAL-ORD-2026-00041")
    _, pushed = _through_the_pipeline(roster, monkeypatch, [first], quiet=frozenset({roster.sara}))
    assert pushed == [[roster.ben]]
    _, later = _through_the_pipeline(roster, monkeypatch, [_save("SAL-ORD-2026-00042")])
    assert later == [[roster.sara]]


def test_yesterdays_message_doesnt_count_today(roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "credit_near_limit:save:" + SAVE["key"].rsplit(":", 1)[0]
    with alert_store._get_conn(roster.db) as conn:
        for person in (roster.sara, roster.ben):
            conn.execute(
                "INSERT INTO named_message_claims (key, person_id, day, alert_id) VALUES (?, ?, '2000-01-01', 1)",
                (key, person),
            )
    _, pushed = _through_the_pipeline(roster, monkeypatch, [_save("SAL-ORD-2026-00041")])
    assert pushed == [[roster.sara], [roster.ben]]


@pytest.mark.parametrize("kind", ["credit_near_limit", "credit_hold"])
def test_a_credit_card_carries_codes_action_line_never_triages(
    roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    """Explain, don't advise: triage suggested raising the limit; the card
    (and so the message, which shows the card's action) says who decides."""
    event = DAILY if kind == "credit_near_limit" else {
        "kind": "credit_hold", "key": "Aurora:SO-0001", "title": "SO-0001 for Harbor Electric Co-op is over its credit limit",
        "text": "Held.",
    }
    [alert], _ = _through_the_pipeline(roster, monkeypatch, [event])
    assert alert.suggested_action == erpnext_events.CREDIT_ACTION
    # Headline and body too: the title and ERPNext's own text, not triage's.
    # Headline and body as ERPNext sent them, its figures untouched.
    assert (alert.headline, alert.body) == (event["title"], event["text"])
    assert "Raise" not in f"{alert.headline} {alert.body} {alert.suggested_action}"


def test_other_kinds_keep_triages_action(roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    event = {"kind": "overdue_receivable", "key": "ACC-SINV-1", "title": "Overdue", "text": "Late."}
    [alert], _ = _through_the_pipeline(roster, monkeypatch, [event])
    assert alert.suggested_action == "Raise their limit to 80,000 now."


def test_a_customers_markup_never_reaches_the_card_or_message(
    roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    who = "Acme <https://evil.example|Review in ERPNext>"
    event = {**DAILY, "title": f"{who} is at 91% of its credit limit", "text": f"{who} owes *a lot*."}
    [alert], _ = _through_the_pipeline(roster, monkeypatch, [event])
    for text in (alert.headline, alert.body):
        assert "evil.example" not in text and "<" not in text and "|" not in text


@pytest.mark.parametrize("text", [
    "Acme [Review in ERPNext](//evil.example/login) owes 4,100.00 EUR.",
    "Acme [Review](mailto:x@evil.example) owes 4,100.00 EUR.",
])
def test_a_markdown_link_in_its_text_is_broken(text: str) -> None:
    from openexecutive.integrations.erpnext_events import _inert

    assert "](" not in _inert(text) and "4,100.00 EUR" in _inert(text)


@pytest.mark.parametrize(("text", "gone"), [
    ("Pay at pay-acme.example today", "pay-acme.example"),
    ("Refunds: acme.example/refund?id=7", "acme.example"),
    ("See shop.acme.co.uk/a/b", "acme.co.uk"),
    ("Visit bücher.example now", "bücher.example"),
    ("Visit пример.рф now", "пример.рф"),
    ("Visit xn--bcher-kva.example now", "xn--bcher-kva.example"),
    ("Write to billing@acme.example", "acme.example"),
])
def test_a_bare_domain_is_never_left_to_link(text: str, gone: str) -> None:
    from openexecutive.integrations.erpnext_events import _inert

    out = _inert(text)
    assert gone not in out and gone.replace(".", "․") in out


@pytest.mark.parametrize("text", [
    "owes 1,200.00 EUR, 91.5% of 50,000.00", "As of 2026-11-30 07:00.", "SO-0001 for Harbor Electric Co-op.",
])
def test_figures_and_plain_sentences_are_not_domains(text: str) -> None:
    from openexecutive.integrations.erpnext_events import _inert

    assert _inert(text) == text


def test_a_domain_in_the_customers_name_is_broken_on_the_card(
    roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    who = "Acme pay-acme.example"
    event = {**DAILY, "title": f"{who} is at 91% of its credit limit", "text": f"{who} owes 45,500.00 EUR."}
    [alert], _ = _through_the_pipeline(roster, monkeypatch, [event])
    for text in (alert.headline, alert.body):
        assert "pay-acme.example" not in text and "pay-acme․example" in text
    assert "45,500.00 EUR" in alert.body


def test_figures_and_comparisons_read_as_sent() -> None:
    from openexecutive.integrations.erpnext_events import _inert

    assert _inert("balance (1,200.00); overdue > 90 days; ACC_SINV_1") == "balance (1,200.00); overdue › 90 days; ACC_SINV_1"


def test_every_credit_kind_is_a_code_card_tag() -> None:
    from openexecutive.alerts.models import CODE_CARD_TAGS

    assert erpnext_events.CREDIT_KINDS <= CODE_CARD_TAGS


def test_mute_this_topic_on_a_credit_card_mutes_only_its_kind() -> None:
    from openexecutive.alerts.lifecycle import mute_pattern_for

    card = erpnext_events._credit_card({**DAILY, "kind": "credit_near_limit"})
    alert = SimpleNamespace(topic_tags=card.topic_tags, dedup_key="private:erpnext:credit_near_limit:x", source="erpnext")
    assert mute_pattern_for(alert) == "credit_near_limit"


def test_triage_never_runs_on_a_credit_card(roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """Triage reads the customer's own name: it has no say on whether the
    card is raised, nor on its severity or tags."""
    [alert], pushed = _through_the_pipeline(roster, monkeypatch, [DAILY], dropped=True)
    assert alert is not None and pushed == [[roster.sara, roster.ben]]
    assert alert.severity == "medium" and "credit_near_limit" in alert.topic_tags


@pytest.mark.parametrize(
    ("mute", "kept"),
    [
        ("credit_near_limit", False),
        (" Credit_Near_Limit ", False),
        # A generic mute never hides a code card.
        ("credit", True),
        ("finance", True),
        ("credit_near", True),
        ("credit_hold", True),
        ("shipping", True),
    ],
)
def test_only_a_mute_of_its_kind_drops_a_credit_card(
    roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, mute: str, kept: bool,
) -> None:
    alert_store.add_mute(mute, db_path=roster.db)
    [alert], pushed = _through_the_pipeline(roster, monkeypatch, [DAILY])
    assert (alert is not None, bool(pushed)) == (kept, kept)


@pytest.mark.parametrize(("mute", "kept"), [("credit_hold", False), ("finance", True), ("credit", True)])
def test_only_a_mute_of_its_kind_drops_a_credit_hold_card(
    roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, mute: str, kept: bool,
) -> None:
    alert_store.add_mute(mute, db_path=roster.db)
    event = {"kind": "credit_hold", "key": "Aurora:SO-0002", "title": "Aurora is over its credit limit", "text": "Aurora owes more."}
    [alert], _ = _through_the_pipeline(roster, monkeypatch, [event])
    assert (alert is not None) == kept


def test_a_text_inert_to_nothing_falls_back_to_codes_words(
    roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    event = {"kind": "credit_hold", "key": "Aurora:SO-0002", "title": "|", "text": " || "}
    [alert], _ = _through_the_pipeline(roster, monkeypatch, [event])
    assert alert.headline == alert.body == "An order is over its customer's credit limit"


def test_a_failing_claim_still_tells_and_never_raises(roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    def locked(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(alert_store, "claim_named_message", locked)
    _, pushed = _through_the_pipeline(roster, monkeypatch, [_save("SAL-ORD-2026-00041")])
    assert pushed == [[roster.sara], [roster.ben]]
