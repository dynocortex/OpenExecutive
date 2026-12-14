"""Watchlist HTTP routes: research suggestions (approve / decline), decline
memory on delete, and the origin field on responses."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.alerts import store as alert_store
from openexecutive.api.routes import watchlist as watchlist_route
from openexecutive.audit import AuditLogger, set_audit_logger
from openexecutive.memory import episodic
from openexecutive.monitoring import store as ms


@pytest.fixture(autouse=True)
def _trusted_local_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """A call with no caller here is the owner's own on a fresh install (local
    login, or one that passed the shared secret), which may claim it
    (``chat._may_claim``); the claim rules have their own tests
    (``test_first_run_claim.py``)."""
    monkeypatch.setattr("openexecutive.utils.deployment.is_local_login", lambda: True)
    # And everyone these tests sign in as is on the API's ALLOWED_EMAILS, so
    # may set up an install nobody owns yet.
    monkeypatch.setenv("ALLOWED_EMAILS", 'jordan@acme.example,sam@acme.example')


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "watchlist.db"
    monkeypatch.setattr(alert_store, "DB_PATH", db_path)
    monkeypatch.setattr(episodic, "DB_PATH", db_path)
    alert_store.initialize_db(db_path)
    episodic.initialize_db(db_path)
    ms.initialize_db(db_path)
    audit = AuditLogger(db_path=db_path)
    audit.initialize_db()
    set_audit_logger(audit)
    return db_path


@pytest.fixture()
def client(db: Path) -> TestClient:
    app = FastAPI()
    app.include_router(watchlist_route.router)
    return TestClient(app)


def _suggest(db: Path, slug: str = "rss-initech", target: str = "https://initech.com/feed") -> int:
    return ms.insert_watchlist_item(
        slug=slug, signal_type="rss", target=target, mode="dry_run",
        origin="research_proposed", notes="Adjacent competitor blog",
        config={"_policy": {"entity": "Initech", "grounding_kind": "", "specialist": "cso"}},
        db_path=db,
    )


def test_list_carries_origin(client: TestClient, db: Path) -> None:
    ms.insert_watchlist_item(slug="stock-aapl", signal_type="stock", target="AAPL", db_path=db)
    _suggest(db)
    rows = {r["slug"]: r for r in client.get("/watchlist").json()}
    assert rows["stock-aapl"]["origin"] == "manual"
    assert rows["rss-initech"]["origin"] == "research_proposed" and rows["rss-initech"]["mode"] == "dry_run"


def test_approve_turns_suggestion_live_and_records_outcome(client: TestClient, db: Path) -> None:
    _suggest(db)
    res = client.post("/watchlist/rss-initech/approve")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["origin"] == "research" and body["mode"] == "active" and body["enabled"] is True
    assert ms.list_pending_suggestions(db_path=db) == []
    assert ms.policy_outcome_counts(db_path=db) == {("rss", ""): {"approved": 1}}
    assert ms.specialist_outcome_counts(db_path=db) == {"cso": {"approved": 1}}
    # Not a pending suggestion any more → 409; unknown → 404.
    assert client.post("/watchlist/rss-initech/approve").status_code == 409
    assert client.post("/watchlist/nope/approve").status_code == 404


def test_approve_rejects_manual_rows(client: TestClient, db: Path) -> None:
    ms.insert_watchlist_item(slug="stock-aapl", signal_type="stock", target="AAPL", db_path=db)
    assert client.post("/watchlist/stock-aapl/approve").status_code == 409


def test_decline_not_relevant_removes_and_remembers(client: TestClient, db: Path) -> None:
    _suggest(db)
    res = client.post("/watchlist/rss-initech/decline", json={"reason": "not_relevant"})
    assert res.status_code == 200, res.text
    assert res.json() == {"slug": "rss-initech", "reason": "not_relevant", "result": "removed"}
    assert ms.get_watchlist_item_by_slug("rss-initech", db_path=db) is None
    declines = ms.list_declines(db_path=db)
    assert declines[0].normalized_target == "https://initech.com/feed"
    assert declines[0].kind == "declined_explicit" and declines[0].entity == "Initech"
    assert ms.is_declined("https://initech.com/feed", db_path=db)
    assert ms.policy_outcome_counts(db_path=db) == {("rss", ""): {"declined": 1}}


def test_decline_defaults_to_not_relevant_without_a_body(client: TestClient, db: Path) -> None:
    _suggest(db)
    res = client.post("/watchlist/rss-initech/decline")
    assert res.status_code == 200 and res.json()["reason"] == "not_relevant"


def test_decline_too_noisy_keeps_it_live_for_big_changes_only(client: TestClient, db: Path) -> None:
    _suggest(db)
    res = client.post("/watchlist/rss-initech/decline", json={"reason": "too_noisy"})
    assert res.status_code == 200 and res.json()["result"] == "kept_high_floor"
    row = ms.get_watchlist_item_by_slug("rss-initech", db_path=db)
    assert row is not None
    assert row.mode == "active" and row.origin == "research"
    assert row.trigger_json.get("only_big") is True and row.severity_floor.value == "low"
    assert ms.list_declines(db_path=db) == []
    # For calibration it is a decline: the principal objected to the guess.
    assert ms.policy_outcome_counts(db_path=db) == {("rss", ""): {"declined": 1}}
    # A second decline / approve now 409s: no longer pending.
    assert client.post("/watchlist/rss-initech/decline", json={"reason": "too_noisy"}).status_code == 409


def test_decline_validates_reason_and_state(client: TestClient, db: Path) -> None:
    _suggest(db)
    assert client.post("/watchlist/rss-initech/decline", json={"reason": "meh"}).status_code == 400
    ms.insert_watchlist_item(slug="stock-aapl", signal_type="stock", target="AAPL", db_path=db)
    assert client.post("/watchlist/stock-aapl/decline", json={"reason": "not_relevant"}).status_code == 409
    assert client.post("/watchlist/nope/decline").status_code == 404


def test_delete_research_row_records_decline_with_reason(client: TestClient, db: Path) -> None:
    ms.insert_watchlist_item(
        slug="stock-acme", signal_type="stock", target="acme", origin="research", db_path=db,
    )
    ms.insert_watchlist_item(slug="stock-mine", signal_type="stock", target="MINE", db_path=db)
    assert client.delete("/watchlist/stock-acme?reason=wrong_source").status_code == 204
    declines = ms.list_declines(db_path=db)
    assert [(d.normalized_target, d.reason) for d in declines] == [("ACME", "wrong_source")]
    assert client.delete("/watchlist/stock-mine").status_code == 204
    assert len(ms.list_declines(db_path=db)) == 1  # manual rows are not declines
    assert client.delete("/watchlist/stock-mine?reason=bogus").status_code == 404


def test_delete_rejects_unknown_reason(client: TestClient, db: Path) -> None:
    ms.insert_watchlist_item(slug="stock-acme", signal_type="stock", target="ACME", origin="research", db_path=db)
    assert client.delete("/watchlist/stock-acme?reason=bogus").status_code == 400
    assert ms.get_watchlist_item_by_slug("stock-acme", db_path=db) is not None


def test_delete_and_decline_work_after_the_watch_recorded_signals(client: TestClient, db: Path) -> None:
    from openexecutive.monitoring.models import Signal

    wid = ms.insert_watchlist_item(
        slug="stock-acme", signal_type="stock", target="ACME", origin="research", db_path=db,
    )
    sid = _suggest(db)
    for w, key in ((wid, "k1"), (sid, "k2")):
        ms.insert_signal(Signal(
            watchlist_id=w, source_kind="stock", source_external_id=key,
            captured_at="2026-09-12T00:00:00+00:00", normalized_summary="s",
            provenance_url="https://x/1", dedup_key=key,
        ), db_path=db)
    assert client.delete("/watchlist/stock-acme?reason=not_relevant").status_code == 204
    assert client.post("/watchlist/rss-initech/decline", json={"reason": "wrong_source"}).status_code == 200
    assert ms.list_watchlist(db_path=db) == []
    assert ms.list_signals_for_watchlist(wid, db_path=db) == []


# --------------------------------------------------------------------- #
# What each watch says about itself, and who it is for
# --------------------------------------------------------------------- #


def _told(db: Path, watch_id: int, key: str, summary: str, outcome: str = "alerted") -> None:
    from datetime import UTC, datetime

    from openexecutive.monitoring.models import Signal

    signal_id = ms.insert_signal(Signal(
        watchlist_id=watch_id, source_kind="stock", source_external_id=key,
        captured_at=datetime.now(UTC).isoformat(), normalized_summary=summary,
        provenance_url="https://example.com/q", dedup_key=f"stock:{key}",
    ), db_path=db)
    assert signal_id is not None
    ms.mark_signal_processed(signal_id, outcome, db_path=db)


def test_a_watch_says_what_it_is_and_what_it_last_said(client: TestClient, db: Path) -> None:
    watch_id = ms.insert_watchlist_item(
        slug="tesla-stock", signal_type="stock", target="TSLA",
        config={"display_name": "Tesla"}, cadence="15min", db_path=db,
    )
    ms.set_last_check_note(watch_id, "Down 1.1% today. Under 5%, so it stayed quiet.", db_path=db)
    row = client.get("/watchlist/tesla-stock").json()
    assert row["title"] == "Tesla (TSLA) stock"
    assert row["tells_you_when"] == "It moves 5% or more in a day, up or down"
    assert row["checks"] == "It checks every 15 minutes."
    assert row["last_told"] is None
    assert row["last_check_note"] == "Down 1.1% today. Under 5%, so it stayed quiet."

    _told(db, watch_id, "held", "[Tesla] down 2% today", outcome="suppressed_dry_run")
    _told(db, watch_id, "told", "[Tesla] down 6.2% today")
    (listed,) = client.get("/watchlist").json()
    assert listed["last_told"]["summary"] == "Down 6.2% today"
    assert listed["last_told"]["url"] == "https://example.com/q"

    # "What it told you" lists what reached the person, not what was held.
    told = client.get("/watchlist/tesla-stock/signals?told=true").json()
    assert [s["normalized_summary"] for s in told] == ["[Tesla] down 6.2% today"]
    assert len(client.get("/watchlist/tesla-stock/signals").json()) == 2


def test_a_watch_can_be_for_a_goal_and_a_person(
    client: TestClient, db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.departments import store as departments
    from openexecutive.people import store as people

    monkeypatch.setattr(departments, "DB_PATH", db)
    monkeypatch.setattr(people, "DB_PATH", db)
    people.initialize_db(db)
    departments.initialize_db(db)
    goal_id = departments.insert_goal(
        None, period_value="2031-Q1", key_result="Open the second roastery", target="by March", db_path=db,
    )
    people.upsert_person(full_name="Jordan Avery", email="jordan@acme.example", is_principal=True, db_path=db)
    sam_id = people.upsert_person(full_name="Sam Okafor", role="Operations", email="sam@acme.example", db_path=db)
    ms.insert_watchlist_item(slug="rss-acme", signal_type="rss", target="https://acme.example/feed", db_path=db)

    res = client.patch("/watchlist/rss-acme", json={"goal_id": goal_id, "person_id": sam_id})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["goal_title"] == "Open the second roastery"
    assert (body["person_name"], body["person_role"]) == ("Sam Okafor", "Operations")
    row = ms.get_watchlist_item_by_slug("rss-acme", db_path=db)
    assert row is not None and row.goal_id == goal_id and row.route_to_person_id == sam_id
    assert [w.slug for w in ms.watches_for_goals(db_path=db)[goal_id]] == ["rss-acme"]

    # Unknown goal or person: refused, nothing saved.
    assert client.patch("/watchlist/rss-acme", json={"goal_id": 9999}).status_code == 422
    assert client.patch("/watchlist/rss-acme", json={"person_id": 9999}).status_code == 422

    cleared = client.patch("/watchlist/rss-acme", json={"goal_id": None, "person_id": None}).json()
    assert cleared["goal_title"] == "" and cleared["person_name"] == ""


def test_big_changes_only_is_part_of_tells_you_when(client: TestClient, db: Path) -> None:
    ms.insert_watchlist_item(slug="rss-acme", signal_type="rss", target="https://acme.example/feed", db_path=db)
    res = client.patch("/watchlist/rss-acme", json={"trigger": {"keywords": ["pricing"], "only_big": True}})
    assert res.status_code == 200, res.text
    assert res.json()["tells_you_when"] == (
        "There's a new post that mentions “pricing”, and only when it is a big change"
    )


def _owner_and_teammate(db: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[int, int]:
    from openexecutive.departments import store as departments
    from openexecutive.people import store as people

    monkeypatch.setattr(departments, "DB_PATH", db)
    monkeypatch.setattr(people, "DB_PATH", db)
    people.initialize_db(db)
    departments.initialize_db(db)
    people.upsert_person(full_name="Jordan Avery", email="jordan@acme.example", is_principal=True, db_path=db)
    sam_id = people.upsert_person(full_name="Sam Okafor", email="sam@acme.example", db_path=db)
    goal_id = departments.insert_goal(
        None, period_value="2031-Q1", key_result="Open the second roastery", target="by March", db_path=db,
    )
    ms.insert_watchlist_item(slug="rss-acme", signal_type="rss", target="https://acme.example/feed", db_path=db)
    return sam_id, goal_id


def _audit_rows(db: Path) -> list[dict[str, object]]:
    import json
    import sqlite3

    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT details_json FROM audit_log WHERE details_json LIKE '%watchlist.patch%'"
        ).fetchall()
    return [json.loads(r[0]) for r in rows]


@pytest.mark.parametrize("field", ["person_id", "goal_id"])
def test_only_the_account_owner_says_what_a_watch_is_for(
    client: TestClient, db: Path, monkeypatch: pytest.MonkeyPatch, field: str,
) -> None:
    sam_id, goal_id = _owner_and_teammate(db, monkeypatch)
    value = sam_id if field == "person_id" else goal_id

    as_sam = {"x-caller-email": "sam@acme.example"}
    res = client.patch("/watchlist/rss-acme", json={field: value, "notes": "ours"}, headers=as_sam)
    assert res.status_code == 403 and res.json()["detail"]["code"] == "not_yours"
    row = ms.get_watchlist_item_by_slug("rss-acme", db_path=db)
    # Refused before anything is applied: the notes in the same call too.
    assert row is not None and row.route_to_person_id is None and row.goal_id is None and row.notes != "ours"
    assert any(d.get("refused") == "not_yours" for d in _audit_rows(db))
    # A teammate can still change the rest.
    assert client.patch("/watchlist/rss-acme", json={"notes": "ours"}, headers=as_sam).status_code == 200

    as_owner = {"x-caller-email": "jordan@acme.example"}
    assert client.patch("/watchlist/rss-acme", json={field: value}, headers=as_owner).status_code == 200
    changed = [d for d in _audit_rows(db) if d.get("ok") and d.get("changes") != ["notes updated"]]
    word = "person" if field == "person_id" else "goal"
    assert changed[-1]["changes"] == [f"{word} set to {value}"]
    # Clearing it is the owner's call too.
    assert client.patch("/watchlist/rss-acme", json={field: None}, headers=as_sam).status_code == 403
    assert client.patch("/watchlist/rss-acme", json={field: None}, headers=as_owner).status_code == 200


def test_an_unsigned_owner_is_asked_to_sign_in(
    client: TestClient, db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off local login and with signing off, the API can't tell who is
    calling, so the owner's name in a header isn't enough."""
    sam_id, _ = _owner_and_teammate(db, monkeypatch)
    monkeypatch.setattr("openexecutive.utils.deployment.is_local_login", lambda: False)
    res = client.patch(
        "/watchlist/rss-acme", json={"person_id": sam_id}, headers={"x-caller-email": "jordan@acme.example"},
    )
    assert res.status_code == 409 and res.json()["detail"]["code"] == "caller_signing_required"
    row = ms.get_watchlist_item_by_slug("rss-acme", db_path=db)
    assert row is not None and row.route_to_person_id is None


def test_signed_callers_on_the_owner_alone_says_what_a_watch_is_for(
    client: TestClient, db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.api import caller as api_caller

    sam_id, goal_id = _owner_and_teammate(db, monkeypatch)
    monkeypatch.setattr(api_caller, "signing_on", lambda: True)
    monkeypatch.setattr("openexecutive.utils.deployment.is_local_login", lambda: False)
    signed_as: dict[str, str] = {}
    monkeypatch.setattr(
        api_caller, "caller",
        lambda request: api_caller.Caller(kind="user", email=signed_as["email"]),
    )
    signed_as["email"] = "sam@acme.example"
    res = client.patch("/watchlist/rss-acme", json={"goal_id": goal_id})
    assert res.status_code == 403 and res.json()["detail"]["code"] == "not_yours"
    signed_as["email"] = "jordan@acme.example"
    assert client.patch("/watchlist/rss-acme", json={"goal_id": goal_id, "person_id": sam_id}).status_code == 200


def test_on_an_install_nobody_owns_no_one_says_what_a_watch_is_for(
    client: TestClient, db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As the watch-job routes: no owner yet, nobody chooses who hears it."""
    from openexecutive.people import store as people

    monkeypatch.setattr(people, "DB_PATH", db)
    people.initialize_db(db)
    sam_id = people.upsert_person(full_name="Sam Okafor", email="sam@acme.example", db_path=db)
    ms.insert_watchlist_item(slug="rss-acme", signal_type="rss", target="https://acme.example/feed", db_path=db)
    res = client.patch("/watchlist/rss-acme", json={"person_id": sam_id})
    assert res.status_code == 409 and res.json()["detail"]["code"] == "no_principal"


def test_a_demo_caller_cannot_say_what_a_watch_is_for(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The app's demo gate refuses a demo account's write before the route."""
    from openexecutive.api.demo_gate import DEMO_REFUSED, demo_write_gate

    from openexecutive.people import store as people

    sam_id, _ = _owner_and_teammate(db, monkeypatch)
    demo_id = people.upsert_person(full_name="Dee Prospect", email="dee@acme.example", db_path=db)
    people.link_directory(demo_id, "kc-dee", db_path=db)
    assert people.set_directory_demo(demo_id, True, db_path=db)
    app = FastAPI()
    app.include_router(watchlist_route.router)
    app.middleware("http")(demo_write_gate)
    res = TestClient(app).patch(
        "/watchlist/rss-acme", json={"person_id": sam_id}, headers={"x-caller-email": "dee@acme.example"},
    )
    assert res.status_code == 403 and res.json()["detail"] == DEMO_REFUSED
    row = ms.get_watchlist_item_by_slug("rss-acme", db_path=db)
    assert row is not None and row.route_to_person_id is None


def test_a_link_that_is_not_a_web_address_is_not_passed_on(client: TestClient, db: Path) -> None:
    from datetime import UTC, datetime

    from openexecutive.monitoring.models import Signal

    watch_id = ms.insert_watchlist_item(slug="rss-acme", signal_type="rss", target="https://acme.example/feed", db_path=db)
    signal_id = ms.insert_signal(Signal(
        watchlist_id=watch_id, source_kind="rss", source_external_id="1",
        captured_at=datetime.now(UTC).isoformat(), normalized_summary="[Acme] new post",
        provenance_url="javascript:alert(1)", dedup_key="rss:1",
    ), db_path=db)
    assert signal_id is not None
    ms.mark_signal_processed(signal_id, "alerted", db_path=db)
    assert client.get("/watchlist/rss-acme").json()["last_told"]["url"] == ""
    assert client.get("/watchlist/rss-acme/signals").json()[0]["provenance_url"] == ""
