# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""The viewer's own promises on Home (GET /today's ``promises`` and
``promises_total``), their count in Needs you and GET /badges, the closes in
Done for you, GET /workspace's ``promises_on``, the outstanding a check
keeps, and the agreed shape in the API's description."""
from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.api.caller import HOST_SURFACE, Caller
from openexecutive.api.routes import badges as badges_route
from openexecutive.api.routes import promises as promises_route
from openexecutive.api.routes import today as today_route
from openexecutive.api.routes import workspace as workspace_route
from openexecutive.integrations import erpnext_promises as ep
from openexecutive.memory import workspace_settings as ws
from openexecutive.people import store as people_store

from .test_delegation_tools import OWNER, TEAM, db, fresh_turn_state  # noqa: F401
from .test_erpnext_drafts import erp, extension, roster  # noqa: F401
from .test_erpnext_promises import (  # noqa: F401
    _check,
    _invoice,
    _pay,
    _record,
    audited,
    clock,
    on,
)
from .test_today_home_rules_route import _as, board  # noqa: F401
from .test_watch_collections import signing  # noqa: F401

TODAY = date(2026, 12, 2)  # a Wednesday
PAT = "pat@example.com"
DANA = "dana@example.com"


# --------------------------------------------------------------------------- #
# How Home shows an open promise
# --------------------------------------------------------------------------- #


def _p(by: str, *, state: str = "open", checked_at: str | None = None, closed_at: str | None = None) -> ep.Promise:
    return ep.Promise(
        id=1, owner=1, owner_email=PAT, maker="customer", party="P", doctype="Sales Invoice", name="I",
        company="C", currency="USD", amount=1.0, outstanding_when_made=1.0, lines=(), by=by,
        made_on="2026-11-20", source="speaker", quote=None, message_id=None, state=state, reason="",
        outcome_day=None, outcome_doc=None, outcome_doc_type=None, note="", closed_by=None, replaced_by=None,
        flag_seq=0, checked_seq=0, checked_at=checked_at, read_at=None, held=False,
        created_at="2026-11-20T09:00:00+00:00", closed_at=closed_at,
    )


@pytest.fixture
def utc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ws, "_configured_timezone", lambda: ws.ZoneInfo("UTC"))


def test_home_state_missed_due_and_open(utc: None) -> None:
    wed = TODAY
    # Before or on its date: open.
    assert ep.home_state(_p("2026-12-02"), wed, 1) == "open"
    assert ep.home_state(_p("2026-12-09"), wed, 1) == "open"
    # A check found it unkept past its grace: missed.
    missed = _p("2026-11-25", state="missed", checked_at="2026-11-30T09:00:00+00:00")
    assert ep.home_state(missed, wed, 1) == "missed"
    # Past its date, within the grace: due until a check reads it after its date.
    assert ep.home_state(_p("2026-12-01"), wed, 2) == "due"
    assert ep.home_state(_p("2026-12-01", checked_at="2026-12-01T18:00:00+00:00"), wed, 2) == "due"
    assert ep.home_state(_p("2026-12-01", checked_at="2026-12-02T08:00:00+00:00"), wed, 2) == "open"
    # Its grace has come and the last check was before it: due again, so a
    # check can call it missed.
    assert ep.home_state(_p("2026-11-27", checked_at="2026-11-28T08:00:00+00:00"), wed, 1) == "due"
    assert ep.home_state(_p("2026-11-27", checked_at="2026-11-30T08:00:00+00:00"), wed, 1) == "open"
    # No grace: due from the day after its date until a check on or after that day.
    assert ep.home_state(_p("2026-12-01", checked_at="2026-12-01T10:00:00+00:00"), wed, 0) == "due"
    assert ep.home_state(_p("2026-12-01", checked_at="2026-12-02T10:00:00+00:00"), wed, 0) == "open"
    # Closed: not on Home.
    assert ep.home_state(_p("2026-11-25", state="kept", closed_at="2026-12-01T00:00:00+00:00"), wed, 1) is None


@pytest.mark.parametrize(("state", "reason", "doctype", "title"), [
    ("kept", "paid", "Sales Invoice", "Kept: paid Dec 4"),
    ("kept", "received", "Purchase Order", "Kept: received Dec 4"),
    ("kept_late", "paid_late", "Sales Invoice", "Kept late: paid Dec 4, after Nov 30"),
    ("credited", "credited", "Sales Invoice", "Credited on Dec 4"),
    ("canceled", "canceled", "Sales Invoice", "Invoice canceled on Dec 4"),
    ("canceled", "order_closed", "Purchase Order", "Order closed on Dec 4"),
    ("gone", "not_found", "Sales Invoice", "No longer in the ERP"),
    ("gone", "no_access", "Sales Invoice", "You can no longer see it in the ERP"),
    ("gone", "changed", "Purchase Order", "Changed in the ERP"),
    ("missed", "expired_unkept", "Sales Invoice", "Not kept by Nov 30"),
    ("expired", "never_checked", "Sales Invoice", "Ended without a check, 30 days after Nov 30"),
])
def test_a_close_reads_in_the_codes_words(state: str, reason: str, doctype: str, title: str) -> None:
    day = "2026-12-04" if state not in ("gone", "missed", "expired") else None
    promise = replace(_p("2026-11-30", state=state, closed_at="2026-12-04T10:00:00+00:00"), reason=reason,
                      doctype=doctype, outcome_day=day)
    assert ep.closed_title(promise) == title


# --------------------------------------------------------------------------- #
# GET /today, GET /badges
# --------------------------------------------------------------------------- #


def _client() -> TestClient:
    app = FastAPI()
    for module in (today_route, badges_route, promises_route):
        app.include_router(module.router)
    return TestClient(app)


def _seed(owner: int, email: str, name: str, *, by: str, state: str = "open", checked_at: str | None = None,
          closed_at: str | None = None, closed_by: str | None = None, doctype: str = "Sales Invoice",
          outcome_day: str | None = None, outstanding: float | None = None, note: str = "") -> int:
    pay = doctype == "Sales Invoice"
    lines = None if pay else '[{"item": "BOLT-M8", "qty": 100}, {"item": "NUT-M8", "qty": 50}]'
    with ep._conn(immediate=True) as conn:
        cursor = conn.execute(
            f"INSERT INTO {ep.PROMISES_TABLE} (owner, owner_email, maker, party, doctype, name, company, currency,"
            " amount, outstanding_when_made, lines, by_day, made_on, source, state, reason, checked_at, closed_at,"
            " closed_by, outcome_day, outstanding_checked, note, created_at)"
            " VALUES (?, ?, ?, 'Metro Transit Works', ?, ?, 'Aurora', 'USD', ?, ?, ?, ?, '2026-11-20', 'speaker',"
            " ?, ?, ?, ?, ?, ?, ?, ?, '2026-11-20T09:00:00.000000+00:00')",
            (owner, email, "customer" if pay else "supplier", doctype, name, 8320.0 if pay else None,
             8320.0 if pay else None, lines, by, state, "paid" if state == "kept" else "", checked_at, closed_at,
             closed_by, outcome_day, outstanding, note),
        )
        return int(cursor.lastrowid or 0)


@pytest.fixture
def home(board: dict[str, Any], monkeypatch: pytest.MonkeyPatch, utc: None) -> dict[str, Any]:
    monkeypatch.setenv("ERPNEXT_PROMISES", "principal")
    monkeypatch.delenv("ERPNEXT_PROMISE_GRACE_DAYS", raising=False)
    monkeypatch.setattr(ep, "_today", lambda: TODAY)
    # Local login: a request naming no one, or the principal's email, is the
    # principal, verified (delegation.verified.caller_refusal).
    monkeypatch.setenv("OE_LOCAL_LOGIN", "1")
    monkeypatch.delenv("OE_PUBLIC_DEPLOYMENT", raising=False)
    ep.initialize_db()
    return board


def _ids(body: dict[str, Any]) -> list[int]:
    return [p["id"] for p in body["promises"]]


def _dump(path: Path) -> list[Any]:
    conn = sqlite3.connect(str(path))
    try:
        return [tuple(r) for r in conn.execute(f"SELECT * FROM {ep.PROMISES_TABLE} ORDER BY id")]
    finally:
        conn.close()


def test_home_shows_the_viewers_own_missed_due_then_open_and_counts_them(home: dict[str, Any]) -> None:
    pat = home["principal"]
    later = _seed(pat, PAT, "ACC-SINV-3", by="2026-12-10")
    deliver = _seed(pat, PAT, "PUR-ORD-1", by="2026-12-08", doctype="Purchase Order")
    due = _seed(pat, PAT, "ACC-SINV-2", by="2026-12-01")
    missed = _seed(pat, PAT, "ACC-SINV-1", by="2026-11-25", state="missed", checked_at="2026-11-30T09:14:00+00:00",
                   outstanding=8320.0, note="Not kept by 2026-11-25.")
    # Someone else's, the principal looking: never shown nor counted.
    _seed(home["dana"], DANA, "ACC-SINV-9", by="2026-11-20")
    # Under an email that is no longer theirs: hidden.
    _seed(pat, "old@example.com", "ACC-SINV-8", by="2026-11-20")
    before = _dump(home["db"])
    client = _client()
    body = client.get("/today", headers=_as(PAT)).json()
    assert _ids(body) == [missed, due, deliver, later]
    assert body["promises_total"] == 4
    assert [p["state"] for p in body["promises"]] == ["missed", "due", "open", "open"]
    # The board's one unrouted card, and the missed and due promises.
    assert body["needs_you_count"] == 3
    assert client.get("/badges", headers=_as(PAT)).json()["counts"]["home"] == 3
    first, _, po, _ = body["promises"]
    assert first == {
        "id": missed, "state": "missed", "kind": "pay", "party": "Metro Transit Works", "doctype": "Sales Invoice",
        "name": "ACC-SINV-1", "amount": 8320.0, "currency": "USD", "lines": None, "by": "2026-11-25",
        "outstanding": 8320.0, "checked_at": "2026-11-30T09:14:00+00:00", "note": "Not kept by 2026-11-25.",
        "href": f"/promises?id={missed}",
    }
    assert (po["kind"], po["amount"], po["currency"], po["lines"], po["outstanding"], po["note"]) == (
        "deliver", None, None, 2, None, None)
    # No GET writes: the rows are as they were.
    assert _dump(home["db"]) == before


def test_at_most_ten_and_the_total_counts_the_rest(home: dict[str, Any]) -> None:
    pat = home["principal"]
    for i in range(12):
        _seed(pat, PAT, f"ACC-SINV-{i:02d}", by=f"2026-12-{10 + i:02d}")
    body = _client().get("/today", headers=_as(PAT)).json()
    assert len(body["promises"]) == 10 and body["promises_total"] == 12
    assert [p["name"] for p in body["promises"]] == [f"ACC-SINV-{i:02d}" for i in range(10)]
    # Open ones wait on nobody: only the board's card counts.
    assert body["needs_you_count"] == 1


def test_none_when_the_switch_doesnt_cover_the_viewer(home: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    pat, dana = home["principal"], home["dana"]
    _seed(pat, PAT, "ACC-SINV-1", by="2026-11-25", state="missed")
    _seed(dana, DANA, "ACC-SINV-2", by="2026-11-25", state="missed")
    client = _client()
    # "principal": a teammate gets none of theirs.
    body = client.get("/today", headers=_as(DANA)).json()
    assert (body["promises"], body["promises_total"]) == ([], 0)
    # Off: nobody, and the count is the board's alone.
    monkeypatch.setenv("ERPNEXT_PROMISES", "off")
    body = client.get("/today", headers=_as(PAT)).json()
    assert (body["promises"], body["promises_total"], body["needs_you_count"]) == ([], 0, 1)
    assert client.get("/badges", headers=_as(PAT)).json()["counts"]["home"] == 1
    # "all" without signed sign-ins: still not a teammate's (the request's word only).
    monkeypatch.setenv("ERPNEXT_PROMISES", "all")
    assert client.get("/today", headers=_as(DANA)).json()["promises"] == []
    # Signed: a teammate's own as their own signed user, never the principal's.
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    view = promises_route.home_for(people_store.get_person(dana), Caller("user", DANA))
    assert [p["name"] for p in (i.model_dump() for i in today_route.promise_items(view))] == ["ACC-SINV-2"]
    assert promises_route.home_for(people_store.get_person(dana), Caller("user", PAT)) is None


def test_only_a_request_verified_as_the_owner(home: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    pat = home["principal"]
    _seed(pat, PAT, "ACC-SINV-1", by="2026-11-25", state="missed")
    person = people_store.get_person(pat)
    assert promises_route.home_viewer(person, Caller("open", PAT)) is True
    # A host origin's page signed in as them: the ERP's own Home shows these
    # read-only rows, so it gets them and their count; never for anyone else.
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    assert promises_route.home_viewer(person, Caller("user", PAT, HOST_SURFACE)) is True
    assert promises_route.needs_you_promises(pat, Caller("user", PAT, HOST_SURFACE)) == 1
    assert promises_route.home_viewer(person, Caller("user", DANA, HOST_SURFACE)) is False
    assert promises_route.needs_you_promises(pat, Caller("user", DANA, HOST_SURFACE)) == 0
    assert promises_route.needs_you_promises(pat, Caller("user", PAT)) == 1
    # Shared secret only (no signing, no local login): not verified, so no
    # promises and no count, on Home and its badge alike.
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: False)
    monkeypatch.delenv("OE_LOCAL_LOGIN")
    client = _client()
    body = client.get("/today", headers=_as(PAT)).json()
    assert (body["promises"], body["needs_you_count"]) == ([], 1)
    assert client.get("/badges", headers=_as(PAT)).json()["counts"]["home"] == 1


def test_the_host_surface_gets_the_owners_promises_in_today_and_the_count(
    home: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    pat = home["principal"]
    missed = _seed(pat, PAT, "ACC-SINV-1", by="2026-11-25", state="missed")
    _seed(home["dana"], DANA, "ACC-SINV-2", by="2026-11-25", state="missed")
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    app = FastAPI()

    @app.middleware("http")
    async def signed(request: Any, call_next: Any) -> Any:
        raw = request.headers.get("x-test-caller")
        if raw:
            kind, email, surface = (raw.split("|") + ["", ""])[:3]
            request.state.caller = Caller(kind, email, surface)  # type: ignore[arg-type]
        return await call_next(request)

    for module in (today_route, badges_route, promises_route):
        app.include_router(module.router)
    client = TestClient(app)
    host = {"x-test-caller": f"user|{PAT}|{HOST_SURFACE}", **_as(PAT)}
    body = client.get("/today", headers=host).json()
    assert _ids(body) == [missed] and body["promises_total"] == 1
    # The board's one unrouted card and the missed promise.
    assert body["needs_you_count"] == 2
    assert client.get("/badges", headers=host).json()["counts"]["home"] == 2
    # The promise routes themselves still refuse a host origin's page.
    assert client.get("/promises", headers=host).status_code == 404
    assert client.post("/promises/check", json={}, headers=host).status_code == 404


def test_a_demo_person_a_contact_or_someone_inactive_gets_none(home: dict[str, Any]) -> None:
    person = people_store.get_person(home["principal"])
    me = Caller("open", PAT)
    assert promises_route.home_viewer(person, me) is True
    for change in ({"demo": True}, {"kind": "contact"}, {"suspended": True}, {"email": None}):
        assert promises_route.home_viewer(person.model_copy(update=change), me) is False


def test_a_row_that_doesnt_fit_is_an_empty_block_not_a_broken_home(
    home: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging

    from openexecutive.api.routes import today as today_route

    # Captured on the module's own logger: a worker where an app was built
    # earlier has logging set up so that caplog may see nothing.
    seen: list[str] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record.getMessage())

    keep = _Keep(level=logging.WARNING)
    today_route.logger.addHandler(keep)
    monkeypatch.setattr(today_route.logger, "disabled", False)
    pat = home["principal"]
    _seed(pat, PAT, "ACC-SINV-1", by="2026-11-25", state="missed")
    # A row Home can't show (a doctype outside the agreed shape).
    with ep._conn(immediate=True) as conn:
        conn.execute(f"UPDATE {ep.PROMISES_TABLE} SET doctype = 'Journal Entry'")
    try:
        got = _client().get("/today", headers=_as(PAT))
    finally:
        today_route.logger.removeHandler(keep)
    assert got.status_code == 200
    body = got.json()
    assert (body["promises"], body["promises_total"], body["needs_you_count"]) == ([], 0, 1)
    assert any("reading the caller's promises failed" in m for m in seen)


def test_no_database_yet_is_no_promises_and_no_file(tmp_path: Path) -> None:
    path = tmp_path / "none.db"
    view = ep.home(1, PAT, today=TODAY, db_path=path)
    assert (view.shown, view.total, view.needs_you) == ((), 0, 0)
    assert ep.closed_since(1, PAT, datetime.now(UTC), db_path=path) == []
    assert not path.exists()


def test_a_close_in_the_last_day_is_done_for_you(home: dict[str, Any]) -> None:
    pat = home["principal"]
    hour_ago = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    kept = _seed(pat, PAT, "ACC-SINV-1", by="2026-12-05", state="kept", closed_at=hour_ago, closed_by="code",
                 outcome_day="2026-12-04")
    # By their own hand, by the demo reset, or two days ago: not done for them.
    _seed(pat, PAT, "ACC-SINV-2", by="2026-12-05", state="closed_by_owner", closed_at=hour_ago, closed_by="owner")
    _seed(pat, PAT, "ACC-SINV-3", by="2026-12-05", state="gone", closed_at=hour_ago, closed_by="reset")
    _seed(pat, PAT, "ACC-SINV-4", by="2026-12-05", state="kept", closed_by="code", outcome_day="2026-11-29",
          closed_at=(datetime.now(UTC) - timedelta(days=2)).isoformat())
    # Someone else's.
    _seed(home["dana"], DANA, "ACC-SINV-5", by="2026-12-05", state="kept", closed_at=hour_ago, closed_by="code",
          outcome_day="2026-12-04")
    rows = [r for r in _client().get("/today", headers=_as(PAT)).json()["done_for_you"] if r["kind"] == "promise"]
    assert rows == [{
        "key": f"promise:{kept}", "kind": "promise", "title": "Kept: paid Dec 4", "detail": "Promise on ACC-SINV-1",
        "status": "done", "at": hour_ago, "session_id": None, "alert_id": None, "approval_id": None,
        "artifact_id": None,
    }]
    assert "Metro" not in str(rows)


# --------------------------------------------------------------------------- #
# The outstanding a check keeps, and GET /workspace's promises_on
# --------------------------------------------------------------------------- #


def test_a_check_keeps_the_outstanding_it_read(on: SimpleNamespace, db: Path) -> None:
    promise = _record(on, _invoice())
    assert promise.outstanding_checked is None
    on.clock.t += timedelta(minutes=2)
    _check(on, _invoice(outstanding=4000.0, payments=[_pay("2026-12-02", 4320.0)]), promise_id=promise.id)
    got = ep.get(promise.id, on.principal, OWNER)
    assert got is not None and got.outstanding_checked == 4000.0
    assert promises_route._out(got).outstanding == 4000.0
    # A read that tells nothing keeps what the last one found.
    on.clock.t += timedelta(minutes=2)
    _check(on, '{"error": "timeout"}', promise_id=promise.id)
    got = ep.get(promise.id, on.principal, OWNER)
    assert got is not None and got.outstanding_checked == 4000.0


def test_workspace_says_whether_the_page_answers_the_caller(on: SimpleNamespace, db: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.include_router(workspace_route.router)
    client = TestClient(app)
    assert client.get("/workspace", headers={"x-caller-email": OWNER}).json()["promises_on"] is True
    # A teammate on local login is the request's word only.
    assert client.get("/workspace", headers={"x-caller-email": TEAM}).json()["promises_on"] is False
    monkeypatch.setenv("ERPNEXT_PROMISES", "off")
    assert client.get("/workspace", headers={"x-caller-email": OWNER}).json()["promises_on"] is False


# --------------------------------------------------------------------------- #
# The agreed shape
# --------------------------------------------------------------------------- #


def _types(prop: dict[str, Any]) -> set[str]:
    return {t["type"] for t in prop["anyOf"]} if "anyOf" in prop else {prop["type"]}


def test_the_openapi_description_shows_the_agreed_shape() -> None:
    from openexecutive.api.main import create_app

    schemas = create_app().openapi()["components"]["schemas"]
    today = schemas["TodayResponse"]["properties"]
    assert today["promises"]["type"] == "array"
    assert today["promises"]["items"] == {"$ref": "#/components/schemas/PromiseItem"}
    assert today["promises_total"]["type"] == "integer"
    item = schemas["PromiseItem"]
    props = item["properties"]
    assert list(props) == [
        "id", "state", "kind", "party", "doctype", "name", "amount", "currency", "lines", "by", "outstanding",
        "checked_at", "note", "href",
    ]
    assert set(item["required"]) == set(props)
    assert props["state"]["enum"] == ["open", "due", "missed"]
    assert props["kind"]["enum"] == ["pay", "deliver"]
    assert props["doctype"]["enum"] == ["Sales Invoice", "Purchase Order"]
    expected = {
        "id": {"integer"}, "party": {"string"}, "name": {"string"}, "by": {"string"}, "href": {"string"},
        "amount": {"number", "null"}, "currency": {"string", "null"}, "lines": {"integer", "null"},
        "outstanding": {"number", "null"}, "checked_at": {"string", "null"}, "note": {"string", "null"},
    }
    for name, types in expected.items():
        assert _types(props[name]) == types, name
