"""Alerts that keep up with their documents (integrations/erpnext_keep_up.py):
the shared vector, the update's exact shape, its order against the raising
event, closing, updating and reopening every row of a ref, a person's
Reopen holding, and the signed route."""
from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.alerts import store
from openexecutive.api.caller import JtiLedger
from openexecutive.integrations import erpnext_events
from openexecutive.integrations import erpnext_keep_up as ku
from openexecutive.integrations.erpnext_keep_up import ASSERTION_HEADER, PATH

from .test_delegation_tools import db, fresh_turn_state  # noqa: F401
from .test_erpnext_events import _Site
from .test_watch_jobs import alerts_db  # noqa: F401

VECTOR = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "erpnext" / "keep_up_vector.json").read_text(encoding="utf-8")
)
UPDATES = VECTOR["body"]["updates"]
ALL = frozenset(ku.KINDS)
INVOICE = "ACC-SINV-2026-00111"
REF = f"erpnext:overdue_receivable:{INVOICE}"


def _update(**over: Any) -> dict[str, Any]:
    out = copy.deepcopy(UPDATES[1])  # overdue_receivable, current, seq 42
    out.update(over)
    return out


def _alert(dedup_key: str, *, external: str | None = None) -> int:
    alert_id = store.insert_alert(
        source="erpnext", external_id=external or f"{dedup_key}:2026-12", severity="action",
        headline="Overdue invoice", body="b", dedup_key=dedup_key,
    )
    assert alert_id is not None
    return alert_id


def _parsed(raw: dict[str, Any]) -> ku.Update:
    update = ku.parse_update(raw, ALL)
    assert update is not None, raw
    return update


# --------------------------------------------------------------------------- #
# The contract
# --------------------------------------------------------------------------- #


def test_the_vector_is_the_routes_contract() -> None:
    assert (VECTOR["audience"], VECTOR["path"], VECTOR["max_updates"]) == (ku.AUDIENCE, PATH, ku.MAX_UPDATES)
    for kind, spec in VECTOR["kinds"].items():
        ours = ku.KINDS[kind]
        assert set(ours.reasons) == set(spec["cleared"]), kind
        assert set(ours.figures) == set(spec["figures"]), kind
        assert ours.by == frozenset(spec["by"]), kind
    assert set(ku.KINDS) == set(VECTOR["kinds"])
    parsed = [ku.parse_update(u, ALL) for u in UPDATES]
    assert all(p is not None for p in parsed)
    assert [(p.kind, p.state, p.seq) for p in parsed if p is not None] == [
        (u["kind"], u["state"], u["seq"]) for u in UPDATES
    ]
    for event in VECTOR["raised_figures"]:
        assert ku.parse_figures(event["kind"], event["figures"]) == event["figures"]


@pytest.mark.parametrize("bad", [
    {"kind": "budget_exceeded"},
    {"key": "ACC SINV\n1"},
    {"state": "gone"},
    {"state": "cleared", "reason": "paid"},  # figures must be null when cleared
    {"state": "cleared", "reason": "stolen", "figures": None},
    {"reason": "paid"},  # current carries no reason
    {"on": "2026-12-32"},
    {"on": "Dec 2"},
    {"seq": 0},
    {"seq": True},
    {"seq": 2**63},
    {"by": None},  # only credit_hold may name no document
    {"by": {"doctype": "Customer", "name": "Harbor"}},
    {"by": {"doctype": "Payment Entry", "name": "ACC PAY <b>"}},
    {"figures": {"outstanding": 0, "currency": "USD"}},
    {"figures": {"outstanding": float("inf"), "currency": "USD"}},
    {"figures": {"outstanding": 10.0, "currency": "usd"}},
    {"figures": {"outstanding": 10.0}},
    {"figures": {"outstanding": 10.0, "currency": "USD", "note": "pay now"}},
    {"extra": 1},
    {"key": "ACC-SINV-1:named:5"},
    {"key": "ACC-SINV-1:readers:5"},
    {"key": "ACC-SINV-1:readers:5,6"},
    {"by": {"doctype": ["Payment Entry"], "name": "ACC-PAY-1"}},
    {"state": "cleared", "reason": ["paid"], "figures": None},
    {"figures": {"outstanding": 10**400, "currency": "USD"}},
])
def test_an_update_outside_its_exact_shape_is_dropped(bad: dict[str, Any]) -> None:
    assert ku.parse_update(_update(**bad), ALL) is None


def test_an_update_keyed_as_a_copy_never_reaches_that_copy(alerts_db: Path) -> None:  # noqa: F811
    """An update whose key ends as a named or reader group's copy would read
    as that copy's own ref, and the copy as the principal's row: refused, so
    the copy is untouched; the principal's own key still closes it."""
    group = _alert(f"private:{REF}:readers:5")
    for suffix in (":readers:5", ":named:5"):
        assert ku.parse_update(_update(key=f"{INVOICE}{suffix}"), ALL) is None
    copy = store.get_alert(group)
    assert copy is not None and copy.status == "unread" and copy.review_note in (None, "")
    assert ku.apply(_parsed(_update(state="cleared", reason="paid", figures=None, seq=70))).closed == [group]


def test_a_kind_this_install_doesnt_keep_up_is_dropped() -> None:
    assert ku.parse_update(_update(), frozenset({"credit_hold"})) is None
    credit = next(u for u in UPDATES if u["kind"] == "credit_hold")
    assert ku.parse_update(credit, frozenset({"credit_hold"})) is not None
    assert ku.parse_update({**credit, "key": "no-company"}, ALL) is None
    stock = next(u for u in UPDATES if u["kind"] == "stock_below_reorder")
    assert ku.parse_update({**stock, "key": "DEMO-LED-40"}, ALL) is None


def test_the_figures_bounds_are_the_contracts() -> None:
    assert ku.parse_figures("credit_hold", {"over": 1.0, "limit": 0, "currency": "USD"}) is not None
    assert ku.parse_figures("credit_hold", {"over": 0, "limit": 10, "currency": "USD"}) is None
    assert ku.parse_figures("stock_below_reorder", {"projected": -4.0, "reorder_level": 50}) is not None
    assert ku.parse_figures("stock_below_reorder", {"projected": 4.0, "reorder_level": 0}) is None


# --------------------------------------------------------------------------- #
# Applying updates
# --------------------------------------------------------------------------- #


def test_cleared_closes_every_row_of_the_ref_with_the_reason(alerts_db: Path) -> None:  # noqa: F811
    own = _alert(f"private:{REF}")
    named = _alert(f"private:{REF}:named:3,7")
    group = _alert(f"private:{REF}:readers:5,6")
    shared = _alert(REF, external="demo")
    other = _alert(f"private:{REF}0")
    lookalike = _alert(f"private:{REF}:named:3,7x")
    group_lookalike = _alert(f"private:{REF}:readers:5x")
    done = ku.apply(_parsed(_update(state="cleared", reason="paid", figures=None, seq=50)))
    assert sorted(done.closed) == sorted([own, named, group, shared])
    for alert_id, note in ((own, "Paid on Dec 2 · ACC-PAY-2026-00043"), (named, "Paid on Dec 2"),
                           (group, "Paid on Dec 2"), (shared, "Paid on Dec 2")):
        alert = store.get_alert(alert_id)
        assert alert is not None
        assert (alert.status, alert.review_verdict, alert.review_note) == ("resolved", ku.VERDICT, note)
    for alert_id in (other, lookalike, group_lookalike):
        alert = store.get_alert(alert_id)
        assert alert is not None and alert.status == "unread"


def test_an_older_or_repeated_seq_does_nothing_and_the_raising_events_seq_counts(alerts_db: Path) -> None:  # noqa: F811
    own = _alert(f"private:{REF}")
    assert ku.apply(_parsed(_update(seq=42))).outcome == "done"
    assert ku.apply(_parsed(_update(seq=42))).outcome == "stale"
    cleared = _parsed(_update(state="cleared", reason="paid", figures=None, seq=41))
    assert ku.apply(cleared).outcome == "stale"
    alert = store.get_alert(own)
    assert alert is not None and alert.status == "unread"
    # Raised again after a check: a kept "cleared" from before it never closes it.
    ku.raised("overdue_receivable", INVOICE, 60, {"outstanding": 900.0, "currency": "USD"})
    assert ku.apply(_parsed(_update(state="cleared", reason="paid", figures=None, seq=55))).outcome == "stale"
    assert ku.apply(_parsed(_update(state="cleared", reason="paid", figures=None, seq=61))).closed == [own]


def test_an_event_from_before_seqs_counts_as_zero_and_a_resend_never_lowers_it(alerts_db: Path) -> None:  # noqa: F811
    ku.raised("overdue_receivable", INVOICE, None, None)
    ku.raised("overdue_receivable", INVOICE, 30, None)
    ku.raised("overdue_receivable", INVOICE, 20, None)
    assert ku.apply(_parsed(_update(state="cleared", reason="paid", figures=None, seq=25))).outcome == "stale"
    assert ku.apply(_parsed(_update(state="cleared", reason="paid", figures=None, seq=31))).outcome == "none"
    # A raise an event can't lower nor make go wrong.
    ku.raised("overdue_receivable", INVOICE, 10**400, {"outstanding": 10**400, "currency": "USD"})
    ku.raised("overdue_receivable", INVOICE, "x", ["no"])


def test_current_notes_the_figures_on_the_principals_row_only_and_restarts_its_ttl(alerts_db: Path) -> None:  # noqa: F811
    ku.raised("overdue_receivable", INVOICE, 12, {"outstanding": 8320.0, "currency": "USD"})
    own = _alert(f"private:{REF}")
    named = _alert(f"private:{REF}:named:3")
    group = _alert(f"private:{REF}:readers:5")
    before = store.get_alert(own)
    done = ku.apply(_parsed(_update()))
    assert sorted(done.updated) == sorted([own, named, group])
    mine, theirs, groups = store.get_alert(own), store.get_alert(named), store.get_alert(group)
    assert mine is not None and theirs is not None and groups is not None and before is not None
    assert mine.review_note == "Now 3,200.00 USD outstanding, was 8,320.00 USD (Dec 2)"
    # A reader group's copy, like a named one, gets no figures and no document.
    assert theirs.review_note == groups.review_note == "Still applies; changed on Dec 2"
    assert mine.status == "unread" and mine.last_seen_at != before.last_seen_at
    # The same figures again: nothing changes.
    assert ku.apply(_parsed(_update(seq=43))).updated == []


def test_the_credit_and_stock_lines() -> None:
    credit = _parsed(next(u for u in UPDATES if u["kind"] == "credit_hold"))
    assert ku.reason_line(credit, own=True) == "Within its credit limit since Dec 2"
    current_credit = _parsed({**UPDATES[2], "state": "current", "reason": None,
                              "figures": {"over": 1200.0, "limit": 25000.0, "currency": "USD"}})
    was = {"over": 4000.0, "limit": 25000.0, "currency": "USD"}
    assert ku.figures_line(current_credit, was, own=True) == (
        "Now 1,200.00 USD over its limit of 25,000.00 USD, was 4,000.00 USD over (Dec 2)")
    stock = _parsed(UPDATES[4])
    assert ku.figures_line(stock, {"projected": 12.0, "reorder_level": 50.0}, own=True) == (
        "Projected now 40, was 12 (reorder level 50) (Dec 2)")
    assert ku.reason_line(_parsed(UPDATES[3]), own=True) == "Ordered on Dec 2 · PUR-ORD-2026-00922"


def test_current_reopens_only_what_keep_up_closed(alerts_db: Path) -> None:  # noqa: F811
    ours = _alert(f"private:{REF}")
    ku.apply(_parsed(_update(state="cleared", reason="cancelled", figures=None, seq=50)))
    dismissed = _alert(f"private:{REF}:named:9")
    store.set_status(dismissed, "dismissed")
    done = ku.apply(_parsed(_update(seq=51)))
    assert done.reopened == [ours]
    alert = store.get_alert(ours)
    assert alert is not None and (alert.status, alert.review_note) == ("unread", "Applies again since Dec 2")
    gone = store.get_alert(dismissed)
    assert gone is not None and gone.status == "dismissed"


def test_an_event_folded_into_a_closed_row_never_makes_a_later_current_stale(alerts_db: Path) -> None:  # noqa: F811
    own = _alert(f"private:{REF}")
    ku.apply(_parsed(_update(state="cleared", reason="paid", figures=None, seq=200)))
    # The rule raises again the same month: triage folds it into the closed row.
    ku.raised("overdue_receivable", INVOICE, 400, {"outstanding": 900.0, "currency": "USD"})
    assert ku.apply(_parsed(_update(seq=300))).reopened == [own]
    # Older than the raising event: it notes nothing and keeps the newer figures.
    alert = store.get_alert(own)
    assert alert is not None and alert.review_note == "Applies again since Dec 2"
    assert ku.apply(_parsed(_update(seq=401, figures={"outstanding": 950.0, "currency": "USD"}))).updated == [own]
    alert = store.get_alert(own)
    assert alert is not None and alert.review_note == (
        "Now 950.00 USD outstanding, was 900.00 USD (Dec 2)")


def test_an_event_key_that_reads_as_a_named_copy_is_dropped() -> None:
    assert erpnext_events.parse_events({"events": [{
        "kind": "overdue_receivable", "key": "ACC-SINV-1:named:5", "title": "Overdue", "text": "t"}]}) == []


def test_current_reopens_only_each_copys_newest_row_that_keep_up_closed(alerts_db: Path) -> None:  # noqa: F811
    november = _alert(f"private:{REF}", external=f"{REF}:2026-11")
    december = _alert(f"private:{REF}", external=f"{REF}:2026-12")
    assert sorted(ku.apply(_parsed(_update(state="cleared", reason="paid", figures=None, seq=50))).closed) == [
        november, december]
    assert ku.apply(_parsed(_update(seq=51))).reopened == [december]


def test_the_hours_cap_counts_every_row_an_update_would_close(
    alerts_db: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setattr(ku, "_closes", ku.deque([ku.time.monotonic()] * (ku.CLOSES_PER_HOUR - 1)))
    _alert(f"private:{REF}")
    _alert(f"private:{REF}:named:3")
    assert ku.apply(_parsed(_update(state="cleared", reason="paid", figures=None, seq=50))).outcome == "capped"


def test_current_with_the_figures_it_was_raised_with_still_reopens_what_keep_up_closed(
    alerts_db: Path,  # noqa: F811
) -> None:
    ku.raised("overdue_receivable", INVOICE, 12, {"outstanding": 3200.0, "currency": "USD"})
    own = _alert(f"private:{REF}")
    assert ku.apply(_parsed(_update(seq=41))).updated == []
    ku.apply(_parsed(_update(state="cleared", reason="paid", figures=None, seq=50)))
    assert ku.apply(_parsed(_update(seq=51))).reopened == [own]


def test_a_person_s_reopen_holds_and_a_later_cleared_only_adds_a_note(alerts_db: Path) -> None:  # noqa: F811
    own = _alert(f"private:{REF}")
    ku.apply(_parsed(_update(state="cleared", reason="paid", figures=None, seq=50)))
    assert store.reopen_alert(own)
    ku.reopened_by_hand(own)
    done = ku.apply(_parsed(_update(state="cleared", reason="paid", figures=None, seq=52)))
    assert (done.closed, done.noted) == ([], [own])
    alert = store.get_alert(own)
    assert alert is not None and (alert.status, alert.review_note) == ("unread", "Paid on Dec 2 · ACC-PAY-2026-00043")


def test_past_the_hours_closes_closing_waits_and_the_seq_isnt_kept(
    alerts_db: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setattr(ku, "_closes", ku.deque([ku.time.monotonic()] * ku.CLOSES_PER_HOUR))
    own = _alert(f"private:{REF}")
    cleared = _parsed(_update(state="cleared", reason="paid", figures=None, seq=50))
    assert ku.apply(cleared).outcome == "capped"
    monkeypatch.setattr(ku, "_closes", ku.deque())
    assert ku.apply(cleared).closed == [own]


# --------------------------------------------------------------------------- #
# The route
# --------------------------------------------------------------------------- #


@pytest.fixture
def site(alerts_db: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:  # noqa: F811
    signer = _Site()
    monkeypatch.setenv("ERPNEXT_PANEL_PUBLIC_KEYS", signer.public_keys)
    monkeypatch.setenv("ERPNEXT_KEEP_UP", "overdue_receivable,credit_hold,stock_below_reorder")
    monkeypatch.setattr(ku, "_ledger", JtiLedger())
    for name in ("_posts", "_updates", "_closes"):
        monkeypatch.setattr(ku, name, ku.deque())
    audited: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "openexecutive.audit.log_event", lambda kind, _s, **k: audited.append((kind, k.get("details") or {})),
    )
    app = FastAPI()
    app.include_router(ku.router)
    yield SimpleNamespace(client=TestClient(app), signer=signer, audited=audited)


def _post(site: SimpleNamespace, payload: Any, *, aud: str = ku.AUDIENCE, raw: bytes | None = None) -> Any:
    body = raw if raw is not None else json.dumps(payload).encode()
    headers = {"content-type": "application/json", ASSERTION_HEADER: site.signer.sign(body, aud=aud)}
    return site.client.post(PATH, content=body, headers=headers)


def test_the_vectors_batch_through_the_route(site: SimpleNamespace) -> None:
    own = _alert(f"private:{REF}")
    reply = _post(site, VECTOR["body"])
    assert (reply.status_code, reply.json()) == (200, {"received": 5})
    alert = store.get_alert(own)
    assert alert is not None and alert.review_note == "Now 3,200.00 USD outstanding (Dec 2)"
    kinds = [k for k, _d in site.audited]
    assert kinds.count("integration_inbound") == 1 and kinds.count("erpnext_alert_kept_up") == 1
    inbound = next(d for k, d in site.audited if k == "integration_inbound")
    assert inbound["kind"] == "erpnext_alert_updates"


def test_the_route_refuses_what_it_should(site: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _post(site, VECTOR["body"], aud=erpnext_events.AUDIENCE).status_code == 401
    body = json.dumps(VECTOR["body"]).encode()
    assert site.client.post(PATH, content=body, headers={"content-type": "application/json"}).status_code == 401
    assert _post(site, {"updates": [UPDATES[0]] * 51}).status_code == 400
    assert _post(site, {"updates": [], "extra": 1}).status_code == 400
    assert _post(site, None, raw=b"x" * (ku.MAX_BODY_BYTES + 1)).status_code == 413
    # A malformed update is dropped and the rest applied: still 200.
    reply = _post(site, {"updates": [{"kind": "overdue_receivable"}, UPDATES[0]]})
    assert reply.status_code == 200
    monkeypatch.setenv("ERPNEXT_KEEP_UP", "")
    assert _post(site, VECTOR["body"]).status_code == 503


def test_the_route_is_rate_limited(site: SimpleNamespace) -> None:
    for n in range(ku.POSTS_PER_MINUTE):
        assert _post(site, {"updates": [_update(seq=100 + n)]}).status_code == 200
    reply = _post(site, {"updates": [_update(seq=999)]})
    assert reply.status_code == 429 and reply.headers["Retry-After"] == "60"


def test_an_event_keeps_its_seq_and_figures_for_keep_up(alerts_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    [event] = erpnext_events.parse_events({"events": [{
        "kind": "overdue_receivable", "key": INVOICE, "title": "Overdue invoice", "text": "t",
        "seq": 12, "figures": {"outstanding": 8320.0, "currency": "USD"},
    }]})
    assert (event["seq"], event["figures"]) == (12, {"outstanding": 8320.0, "currency": "USD"})
    ku.raised("overdue_receivable", INVOICE, event["seq"], event["figures"])
    assert ku.apply(_parsed(_update(state="cleared", reason="paid", figures=None, seq=12))).outcome == "stale"
    own = _alert(f"private:{REF}")
    ku.apply(_parsed(_update(seq=13)))
    alert = store.get_alert(own)
    assert alert is not None and alert.review_note == "Now 3,200.00 USD outstanding, was 8,320.00 USD (Dec 2)"
