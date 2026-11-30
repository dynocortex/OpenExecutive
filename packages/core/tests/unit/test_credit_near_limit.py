"""A warning before a customer reaches its credit limit (P-02,
credit_near_limit): ERPNext's daily check, or a draft order's save with its
amount, names the same readers a credit hold does. Taken only in the shape
agreed with oe_connector; private, the named readers' and the principal's
alone; no evidence, nothing suggested."""
# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.alerts import store as alert_store
from openexecutive.alerts.models import PRIVATE_ALERT_TAG
from openexecutive.integrations import erpnext_events

from .test_credit_hold_named import roster  # noqa: F401
from .test_erpnext_events import _post, site  # noqa: F401

# PROVISIONAL: the shape agreed with oe_connector (erpnext, Nov 30); replaced
# by a byte copy of its tests/fixtures/openexecutive/credit_near_limit_vector.json
# once that exists.
DAILY = {
    "kind": "credit_near_limit",
    "key": "credit_near:0123456789abcdef01234567",
    "title": "Harbor Electric is at 91% of its credit limit",
    "text": "Harbor Electric's credit limit in Aurora Components is 50,000.00 EUR. ERPNext counts 45,500.00 EUR "
            "as owed, open orders and deliveries not yet billed: 91% of it, 4,500.00 EUR left. Someone with "
            "customer credit authority (Credit Controller) decides on its limit. As of 2026-11-30 07:00.",
    "for_users": ["sara@co.com"],
}
SAVE = {
    **DAILY,
    "key": "credit_near:0123456789abcdef01234567:SO-2026-01043",
    "title": "With SO-2026-01043, Harbor Electric would be at 91% of its credit limit",
}


@pytest.mark.parametrize("event", [DAILY, SAVE], ids=["daily", "save"])
def test_each_shape_is_taken_private_with_its_readers(site: SimpleNamespace, event: dict[str, Any]) -> None:
    assert _post(site, {"events": [event]}).json() == {"accepted": 1}
    (scheduled,) = site.scheduled
    assert scheduled.private is True
    [parsed] = erpnext_events.parse_events({"events": [event]})
    assert parsed["for_users"] == ["sara@co.com"]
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


def test_at_most_five_readers_and_only_for_this_kind_and_credit_hold() -> None:
    users = [f"u{i}@co.com" for i in range(8)]
    [parsed] = erpnext_events.parse_events({"events": [{**DAILY, "for_users": users}]})
    assert len(parsed["for_users"]) == erpnext_events.MAX_NAMED == 5
    assert {"credit_hold", "credit_near_limit"} == erpnext_events.NAMED_KINDS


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
