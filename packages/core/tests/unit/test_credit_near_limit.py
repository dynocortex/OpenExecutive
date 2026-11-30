"""A warning before a customer reaches its credit limit (P-02,
credit_near_limit): ERPNext's daily check, or a draft order's save with its
amount, names the same readers a credit hold does. Taken only in the shape
agreed with oe_connector; private, the named readers' and the principal's
alone; no evidence, nothing suggested."""
# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
from __future__ import annotations

import json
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


def test_a_title_too_long_to_check_whole_is_dropped_not_cut(site: SimpleNamespace) -> None:
    """Cut to 200 characters, a longer title could end in the shape with
    another percent: "<name ...> is at 5% of its credit limit" taken for a
    97% warning."""
    name = "N" * 166 + " is at 5% of its credit limit"
    event = {**DAILY, "title": f"{name} is at 97% of its credit limit"}
    assert len(name) < 200 < len(event["title"])
    assert _post(site, {"events": [event]}).json() == {"accepted": 0}


def test_evidence_on_a_named_kind_is_never_kept() -> None:
    table = {"heading": "Open orders", "currency": "USD", "columns": [], "rows": []}
    [parsed] = erpnext_events.parse_events({"events": [{**DAILY, "evidence": [table]}]})
    assert parsed["evidence"] is None
