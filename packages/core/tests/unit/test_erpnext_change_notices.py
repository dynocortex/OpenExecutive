"""Change notices from ERPNext (integrations/erpnext_change_notices.py)
and the watch jobs they wake early (watch.runner.start_on_notice)."""
from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.api.caller import JtiLedger
from openexecutive.integrations import erpnext_change_notices as notices
from openexecutive.integrations.erpnext_change_notices import ASSERTION_HEADER, PATH, Notice
from openexecutive.watch import registry, runner
from openexecutive.watch import settings as watch_settings
from openexecutive.watch.jobs import _example
from openexecutive.watch.registry import WatchJob

from .test_delegation_tools import db, fresh_turn_state  # noqa: F401
from .test_erpnext_drafts import FakeErpnext, erp, roster  # noqa: F401
from .test_erpnext_events import _Site
from .test_watch_jobs import (  # noqa: F401
    DAY,
    NOW,
    _ar,
    _audit_rows,
    _enable,
    _rows,
    alerts_db,
    example,
    model,
    triage,
)

INSERT = {
    "doctype": "Purchase Invoice", "name": "ACC-PINV-2026-00412", "company": "Aurora Components (Demo)",
    "events": ["insert", "status"], "status": "Draft", "modified": "2026-11-30 09:14:07.512000", "seq": 18233,
}
BANK = {
    "doctype": "Bank Transaction", "name": "ACC-BTN-2026-00031", "company": "Aurora Components (Demo)",
    "events": ["insert"], "status": None, "modified": "2026-11-30 09:20:00.000000", "seq": 18240,
}


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """The route on its own app, switched on, signed by a test site, with
    its subscribers recorded instead of run and the audit captured."""
    signer = _Site()
    monkeypatch.setenv("ERPNEXT_PANEL_PUBLIC_KEYS", signer.public_keys)
    monkeypatch.setenv("ERPNEXT_CHANGE_NOTICES", "true")
    monkeypatch.setattr(notices, "_ledger", JtiLedger())
    monkeypatch.setattr(notices, "_recent", notices.deque())
    handed: list[list[Notice]] = []

    async def handle(batch: Any, _now: datetime) -> dict[str, int]:
        handed.append(list(batch))
        return {"started": len(batch)}

    takes = frozenset({("Purchase Invoice", "insert"), ("Purchase Invoice", "submit"), ("Bank Transaction", "insert")})
    monkeypatch.setattr(notices, "SUBSCRIBERS", (notices.Subscriber("test", lambda: takes, handle),))
    audited: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "openexecutive.audit.log_event", lambda kind, _s, **k: audited.append((kind, k.get("details") or {})),
    )
    app = FastAPI()
    app.include_router(notices.router)
    yield SimpleNamespace(client=TestClient(app), signer=signer, handed=handed, audited=audited)


def _post(site: SimpleNamespace, payload: Any, *, aud: str = notices.AUDIENCE, raw: bytes | None = None) -> Any:
    body = raw if raw is not None else json.dumps(payload).encode()
    headers = {"content-type": "application/json", ASSERTION_HEADER: site.signer.sign(body, aud=aud)}
    return site.client.post(PATH, content=body, headers=headers)


# The shared vector: a byte copy of oe_connector's
# tests/fixtures/openexecutive/change_notices_vector.json.
VECTOR_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "erpnext" / "change_notices_vector.json"
VECTOR = json.loads(VECTOR_PATH.read_text(encoding="utf-8"))


def test_the_vector_is_the_routes_contract() -> None:
    assert (VECTOR["audience"], VECTOR["path"]) == (notices.AUDIENCE, PATH)
    # Each DocType the site notifies lists the statuses we take, exactly.
    assert VECTOR["statuses"]
    for doctype, statuses in VECTOR["statuses"].items():
        # An empty list: the DocType is sent with no status of its own.
        assert notices.STATUSES.get(doctype, frozenset()) == frozenset(statuses), doctype
    assert {d: frozenset(e) for d, e in VECTOR["events_by_doctype"].items()} == notices.EVENTS_BY_DOCTYPE
    assert set(VECTOR["statuses"]) == set(notices.EVENTS_BY_DOCTYPE)
    # Every DocType the vector lists, and the bank line it doesn't list yet.
    assert set(notices.EVENTS_BY_DOCTYPE) | {"Bank Transaction"} == notices.DOCTYPES
    assert set().union(*notices.EVENTS_BY_DOCTYPE.values()) == notices.EVENTS
    # A DocType sending "status" has a list to check it against, and only those.
    for doctype, events in notices.EVENTS_BY_DOCTYPE.items():
        assert ("status" in events) == bool(notices.STATUSES.get(doctype)), doctype
    parsed = [notices.parse_notice(n) for n in VECTOR["body"]["notices"]]
    assert all(p is not None for p in parsed)
    assert [(p.doctype, p.events, p.status, p.seq) for p in parsed if p is not None] == [
        ("Purchase Invoice", ("status", "submit"), "Unpaid", 18232),
        ("Purchase Invoice", ("insert",), None, 18233),
        ("Bank Transaction", ("insert",), None, 18234),
        ("Sales Order", ("workflow",), None, 18235),
        ("Workflow Action", ("insert",), None, 18236),
    ]


@pytest.mark.parametrize(("doctype", "event"), [
    ("Purchase Order", "insert"), ("Purchase Invoice", "update_after_submit"), ("Workflow Action", "workflow"),
    ("Dunning", "submit"), ("Payment Entry", "status"), ("Stock Entry", "workflow"), ("Quotation", "insert"),
])
def test_an_event_its_doctype_doesnt_send_is_dropped(doctype: str, event: str) -> None:
    raw = {**VECTOR["body"]["notices"][3], "doctype": doctype, "events": [event]}
    if event == "status":
        raw["status"] = "Submitted"
    assert notices.parse_notice(raw) is None


@pytest.mark.parametrize(("doctype", "status"), [
    ("Sales Invoice", "Overdue and Discounted"), ("Material Request", "Partially Ordered"),
])
def test_a_status_from_its_doctypes_list_is_taken(doctype: str, status: str) -> None:
    raw = {**VECTOR["body"]["notices"][3], "doctype": doctype, "events": ["status"], "status": status}
    parsed = notices.parse_notice(raw)
    assert parsed is not None and parsed.status == status
    # Another DocType's status isn't.
    assert notices.parse_notice({**raw, "status": "To Bill"}) is None


def test_the_vectors_batch_through_the_route(site: SimpleNamespace) -> None:
    reply = _post(site, VECTOR["body"])
    assert reply.status_code == 200
    assert reply.json() == {"accepted": 5, "repeats": 0, "dropped": 0}
    # The subscriber takes the submit, the insert and the bank line.
    [batch] = site.handed
    assert [(n.doctype, n.events) for n in batch] == [
        ("Purchase Invoice", ("submit",)), ("Purchase Invoice", ("insert",)), ("Bank Transaction", ("insert",)),
    ]


def test_events_come_in_any_order_and_are_kept_in_one(site: SimpleNamespace) -> None:
    either = [notices.parse_notice({**INSERT, "events": order}) for order in (["insert", "status"], ["status", "insert"])]
    assert either[0] == either[1] and either[0] is not None and either[0].events == ("insert", "status")


# --------------------------------------------------------------------------- #
# The route
# --------------------------------------------------------------------------- #


def test_a_batch_is_recorded_and_handed_to_its_subscriber(site: SimpleNamespace) -> None:
    reply = _post(site, {"notices": [INSERT, BANK]})
    assert reply.status_code == 200
    assert reply.json() == {"accepted": 2, "repeats": 0, "dropped": 0}
    # Only the events the subscriber takes: insert, never the status.
    [[pi, bank]] = site.handed
    assert (pi.doctype, pi.events, bank.events) == ("Purchase Invoice", ("insert",), ("insert",))
    [(kind, details)] = site.audited
    assert kind == "integration_inbound" and details["kind"] == "erpnext_changes"
    assert details["by_doctype"] == {"Bank Transaction": 1, "Purchase Invoice": 1}
    assert details["subscribers"] == {"test": {"started": 2}}
    # The audit names DocTypes and counts, never a document or a company.
    assert "ACC-PINV" not in json.dumps(details) and "Aurora" not in json.dumps(details)


def test_off_by_default_answers_503_with_retry_after(site: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ERPNEXT_CHANGE_NOTICES")
    reply = _post(site, {"notices": [INSERT]})
    assert reply.status_code == 503 and reply.json()["error"] == "not_enabled"
    assert reply.headers["retry-after"] == str(notices.RETRY_AFTER_OFF_S)
    assert site.handed == [] and notices.last_seq("Purchase Invoice", INSERT["name"]) is None


def test_no_panel_keys_answers_503_as_off(site: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ERPNEXT_PANEL_PUBLIC_KEYS")
    reply = _post(site, {"notices": [INSERT]})
    # The same answer as switched off: nothing about the install's set-up.
    assert (reply.status_code, reply.json()["error"]) == (503, "not_enabled")


def test_the_app_lets_the_site_reach_the_route_past_the_shared_secret(
    site: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route checks its own caller: with BACKEND_SHARED_SECRET set, an
    unsigned request is refused by the route (its 401), and a signed one
    gets through without the API's secret."""
    from openexecutive.api import main as api_main

    monkeypatch.setenv("BACKEND_SHARED_SECRET", "s" * 40)
    client = TestClient(api_main.create_app())
    body = json.dumps({"notices": [BANK]}).encode()
    unsigned = client.post(PATH, content=body, headers={"content-type": "application/json"})
    assert unsigned.status_code == 401 and unsigned.json()["error"] == "unauthorized"
    assert unsigned.json()["message"] == "This request was not signed by the ERPNext site."
    signed = client.post(
        PATH, content=body,
        headers={"content-type": "application/json", ASSERTION_HEADER: site.signer.sign(body, aud=notices.AUDIENCE)},
    )
    assert signed.status_code == 200, signed.text


def test_a_full_table_refuses_the_batch(site: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notices, "MAX_ROWS", 3)
    assert _post(site, {"notices": [INSERT]}).status_code == 200
    # Two more events would make four.
    reply = _post(site, {"notices": [{**INSERT, "events": ["submit"], "status": None, "seq": 18300},
                                     {**BANK}]})
    assert reply.status_code == 503 and reply.headers["retry-after"]
    assert len(site.handed) == 1
    # Within the bound, it is taken; resent, all repeats, it still is.
    assert _post(site, {"notices": [BANK]}).status_code == 200
    assert _post(site, {"notices": [INSERT, BANK]}).json()["repeats"] == 3


def test_an_alerts_assertion_is_no_good_here(site: SimpleNamespace) -> None:
    assert _post(site, {"notices": [INSERT]}, aud="openexecutive-erpnext-events").status_code == 401
    body = json.dumps({"notices": [INSERT]}).encode()
    unsigned = site.client.post(PATH, content=body, headers={"content-type": "application/json"})
    assert unsigned.status_code == 401
    other = _Site()
    forged = site.client.post(PATH, content=body, headers={ASSERTION_HEADER: other.sign(body, aud=notices.AUDIENCE)})
    assert forged.status_code == 401
    assert site.handed == []


def test_a_replayed_request_is_refused(site: SimpleNamespace) -> None:
    body = json.dumps({"notices": [INSERT]}).encode()
    headers = {ASSERTION_HEADER: site.signer.sign(body, aud=notices.AUDIENCE)}
    assert site.client.post(PATH, content=body, headers=headers).status_code == 200
    assert site.client.post(PATH, content=body, headers=headers).status_code == 401


def test_too_large_and_bad_envelopes(site: SimpleNamespace) -> None:
    assert _post(site, None, raw=b" " * (notices.MAX_BODY_BYTES + 1)).status_code == 413
    for bad in ([INSERT], {"notices": INSERT}, {"notices": [INSERT], "more": 1}, {"events": [INSERT]}):
        assert _post(site, bad).status_code == 400, bad
    assert _post(site, None, raw=b"{not json").status_code == 400
    assert _post(site, {"notices": [INSERT] * (notices.MAX_NOTICES + 1)}).status_code == 400
    assert site.handed == []


@pytest.mark.parametrize("bad", [
    {**INSERT, "doctype": "Customer"},
    {**INSERT, "doctype": "Supplier"},
    {**INSERT, "name": "../../etc"},
    {**INSERT, "name": "x" * 141},
    {**INSERT, "company": ""},
    {**INSERT, "company": "A\nB"},
    {**INSERT, "company": "C" * 141},
    {**INSERT, "events": []},
    {**INSERT, "events": ["insert", "insert"]},
    {**INSERT, "events": ["delete"]},
    {**INSERT, "events": ["insert"]},
    {**INSERT, "status": "Bribed"},
    {**INSERT, "modified": "2026-11-30T09:14:07"},
    {**INSERT, "modified": "2026-13-30 09:14:07.000000"},
    {**INSERT, "seq": 0},
    {**INSERT, "seq": True},
    {**INSERT, "seq": "18233"},
    {**INSERT, "amount": 4100},
    {k: v for k, v in INSERT.items() if k != "seq"},
    "a notice",
])
def test_a_malformed_notice_is_dropped_and_the_batch_kept(site: SimpleNamespace, bad: Any) -> None:
    reply = _post(site, {"notices": [bad, BANK]})
    assert reply.status_code == 200
    assert reply.json() == {"accepted": 1, "repeats": 0, "dropped": 1}
    [[only]] = site.handed
    assert only.doctype == "Bank Transaction"
    [(_, details)] = site.audited
    assert set(details["dropped"]) <= {"Purchase Invoice", "other"}


def test_repeats_are_dropped_across_a_restart(site: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _post(site, {"notices": [INSERT]}).status_code == 200
    # A new process: an empty jti store and rate room; the table remembers.
    monkeypatch.setattr(notices, "_ledger", JtiLedger())
    monkeypatch.setattr(notices, "_recent", notices.deque())
    reply = _post(site, {"notices": [INSERT]})
    assert reply.json() == {"accepted": 1, "repeats": 2, "dropped": 0}
    assert len(site.handed) == 1


def test_a_whole_second_is_the_same_modified(site: SimpleNamespace) -> None:
    whole = {**BANK, "modified": "2026-11-30 09:20:00"}
    _post(site, {"notices": [whole]})
    assert _post(site, {"notices": [BANK]}).json()["repeats"] == 1
    assert len(site.handed) == 1


def test_only_a_notices_new_events_go_on(site: SimpleNamespace) -> None:
    """A submit and the status it sets share one ``modified``: each is its
    own repeat key, and only the event not seen before is handed on."""
    _post(site, {"notices": [INSERT]})
    later = {**INSERT, "events": ["status", "submit"], "status": "Unpaid", "seq": 18300}
    assert _post(site, {"notices": [later]}).json()["repeats"] == 1
    assert [n.events for n in site.handed[-1]] == [("submit",)]


def test_seq_is_kept_and_read_by_document(site: SimpleNamespace) -> None:
    _post(site, {"notices": [INSERT]})
    _post(site, {"notices": [{**INSERT, "events": ["submit"], "status": None, "modified": "2026-11-30 10:00:00.000000",
                              "seq": 18301}]})
    assert notices.last_seq("Purchase Invoice", INSERT["name"]) == 18301
    assert notices.last_seq("Purchase Invoice", "ACC-PINV-2026-99999") is None


def test_rows_are_kept_seven_days(db: Path) -> None:  # noqa: F811
    old = datetime(2026, 11, 1, tzinfo=UTC)
    notices.record([notices.parse_notice(INSERT)], old)  # type: ignore[list-item]
    fresh, _ = notices.record([notices.parse_notice(INSERT)], old + timedelta(days=6))  # type: ignore[list-item]
    assert fresh == []
    fresh, _ = notices.record([notices.parse_notice(BANK)], old + timedelta(days=8))  # type: ignore[list-item]
    assert notices.last_seq("Purchase Invoice", INSERT["name"]) is None


def test_a_store_failure_is_a_503_and_wakes_nothing(site: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: Any, **_k: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(notices, "record", broken)
    reply = _post(site, {"notices": [INSERT]})
    assert reply.status_code == 503 and "retry-after" in reply.headers
    assert site.handed == []


def test_a_failing_subscriber_doesnt_fail_the_batch(site: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any) -> Any:
        raise RuntimeError("x")

    takes = frozenset({("Purchase Invoice", "insert")})
    monkeypatch.setattr(notices, "SUBSCRIBERS", (notices.Subscriber("bad", lambda: takes, boom),))
    reply = _post(site, {"notices": [INSERT]})
    assert reply.status_code == 200
    assert site.audited[-1][1]["subscribers"] == {"bad": {"failed": 1}}


def test_over_the_rate_answers_429_with_retry_after(site: SimpleNamespace) -> None:
    for i in range(notices.POSTS_PER_MINUTE):
        assert _post(site, {"notices": [{**BANK, "seq": 20000 + i}]}).status_code == 200
    reply = _post(site, {"notices": [BANK]})
    assert reply.status_code == 429
    assert 1 <= int(reply.headers["retry-after"]) <= 61


def test_the_hour_holds_2000(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notices, "_recent", notices.deque())
    # Spread over the hour, a minute's room each time.
    for i in range(notices.POSTS_PER_HOUR):
        assert notices._room(i * 1.7) == 0
    assert notices._room(notices.POSTS_PER_HOUR * 1.7) > 0
    assert notices._room(3600 + 5) == 0


# --------------------------------------------------------------------------- #
# The jobs it wakes
# --------------------------------------------------------------------------- #


def test_the_jobs_and_what_wakes_them() -> None:
    """The plan's section 3: four jobs, each on a DocType it reads, and
    orders at risk, whose report reads Purchase Orders (its plan, section 5)."""
    woken = {job.id: job.wakes for job in registry.JOBS.values() if job.wakes}
    assert woken == {
        "invoice-capture": frozenset({("Purchase Invoice", "insert")}),
        "payment-checks": frozenset({("Purchase Invoice", "submit")}),
        "bank-matching": frozenset({("Bank Transaction", "insert")}),
        "late-deliveries": frozenset({("Purchase Order", "status"), ("Purchase Order", "update_after_submit")}),
        "orders-at-risk": frozenset({("Purchase Order", "status"), ("Purchase Order", "update_after_submit")}),
        # An approval opening, and each approval DocType's workflow moving or
        # its cancelling: the read names no DocType, so they are declared.
        "stalled-approvals": frozenset(
            {("Workflow Action", "insert")}
            | {(d, e) for d in notices.APPROVAL_DOCTYPES for e in ("workflow", "cancel")}
        ),
    }


def test_only_the_declared_pairs_reach_the_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every DocType and event the site may send, through the real
    subscriber: a pair no job declares wakes nothing, and each job is
    handed only the pair it declares."""
    started: list[str] = []

    async def start(job: WatchJob, _now: datetime) -> str:
        started.append(job.id)
        return "started"

    monkeypatch.setattr(runner, "start_on_notice", start)
    declared = {pair for job in registry.JOBS.values() for pair in job.wakes}
    for doctype, events in notices.EVENTS_BY_DOCTYPE.items():
        for event in sorted(events):
            started.clear()
            notice = Notice(
                doctype=doctype, name="X-1", company="Aurora Components (Demo)", events=(event,),
                status=None, modified="2026-11-30 09:00:00.000000", seq=1,
            )
            asyncio.run(notices.dispatch([notice], NOW))
            woken = sorted(job.id for job in registry.JOBS.values() if (doctype, event) in job.wakes)
            assert sorted(started) == woken, (doctype, event)
            assert bool(woken) == ((doctype, event) in declared)
    # Only stalled approvals takes the workflow events, and the DocTypes
    # past the first three are its own: Payment Entry and the other
    # postings wake no job.
    assert {doctype for doctype, event in declared if event == "workflow"} == notices.APPROVAL_DOCTYPES
    assert {doctype for doctype, _ in declared} == (
        {"Purchase Invoice", "Purchase Order", "Bank Transaction", notices.WORKFLOW_ACTION}
        | notices.APPROVAL_DOCTYPES
    )


@pytest.mark.parametrize("pair", [
    ("Customer", "insert"), ("Purchase Invoice", "delete"), ("Purchase Order", "insert"), ("Workflow Action", "workflow"),
])
def test_a_job_cant_declare_a_wake_outside_the_lists(pair: tuple[str, str]) -> None:
    with pytest.raises(ValueError, match="woken"):
        dataclasses.replace(_example.JOB, wakes=frozenset({pair}))


@pytest.fixture
def wakeable(example: WatchJob, monkeypatch: pytest.MonkeyPatch) -> WatchJob:  # noqa: F811
    """The test job, woken by a Purchase Invoice's insert."""
    job = dataclasses.replace(example, wakes=frozenset({("Purchase Invoice", "insert")}))
    monkeypatch.setitem(registry._JOBS, job.id, job)
    return job


def _wake(job: WatchJob, now: datetime = NOW) -> str:
    async def go() -> str:
        outcome = await runner.start_on_notice(job, now)
        task = runner._tasks.get(job.id)
        if outcome == "started" and task is not None:
            await task
        return outcome

    return asyncio.run(go())


def test_a_woken_run_makes_its_listed_reads_only(
    wakeable: WatchJob, erp: FakeErpnext, triage: list[Any], model: SimpleNamespace,  # noqa: F811
) -> None:
    erp.replies.append(_ar(("Acme Retail", 10.0)))
    assert _wake(wakeable) == "started"
    claims = erp.claims()
    assert (claims["kind"], claims["sub"], claims["tool"]) == ("watch", "example", "run_report")
    assert _rows() == [(DAY, "notice@08:00:00", "done", "")]
    [row] = _audit_rows("watch_job_run_notice")
    assert row.details == {"job": "example", "outcome": "started", "day": DAY, "slot": "notice@08:00:00"}


def test_the_subscriber_wakes_only_the_jobs_that_declare_the_notice(
    wakeable: WatchJob, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[str] = []
    async def start(job: WatchJob, _now: datetime) -> str:
        started.append(job.id)
        return "started"

    monkeypatch.setattr(runner, "start_on_notice", start)
    pi = notices.parse_notice(INSERT)
    bank = notices.parse_notice(BANK)
    assert pi is not None and bank is not None
    # Two notices for one job: each job woken once.
    assert asyncio.run(notices._wake_jobs([pi, dataclasses.replace(pi, name="ACC-PINV-2026-00413")], NOW)) == {
        "started": 2,
    }
    assert sorted(started) == ["example", "invoice-capture"]
    started.clear()
    # A status alone wakes nobody here; a bank line wakes bank matching only.
    asyncio.run(notices.dispatch([dataclasses.replace(pi, events=("status",))], NOW))
    assert started == []
    asyncio.run(notices.dispatch([bank], NOW))
    assert started == ["bank-matching"]


def test_woken_runs_are_capped_and_spaced(wakeable: WatchJob, monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(job: WatchJob, day: str, *, slot: str = "", path: Any = None) -> runner.RunOutcome:
        runner._finish(job.id, day, runner.RunOutcome("done"), [], path=None, slot=slot)
        return runner.RunOutcome("done")

    monkeypatch.setattr(runner, "run_job", instant)
    assert _wake(wakeable) == "started"
    assert _wake(wakeable, NOW + timedelta(minutes=9)) == "too_soon"
    for i in range(1, runner.NOTICE_RUNS_CAP_DAY):
        assert _wake(wakeable, NOW + timedelta(minutes=10 * i)) == "started"
    assert _wake(wakeable, NOW + timedelta(minutes=10 * runner.NOTICE_RUNS_CAP_DAY)) == "notice_cap"
    # The next company day has its own room.
    assert _wake(wakeable, NOW + timedelta(days=1)) == "started"
    # The principal's run-now cap is apart: all three still there that day.
    for i in range(runner.RUN_NOW_CAP_DAY):
        runner.claim_now("example", DAY, f"now@20:0{i}:00", NOW + timedelta(hours=12, minutes=i))
        runner._finish("example", DAY, runner.RunOutcome("done"), [], path=None, slot=f"now@20:0{i}:00")


@pytest.mark.parametrize("_round", range(250))  # TEMPORARY: stability run, removed before merge
def test_two_wakes_racing_for_one_job_start_one_run(_round: int, wakeable: WatchJob, monkeypatch: pytest.MonkeyPatch) -> None:
    # The run doesn't end until both wakes have answered. With a timed run
    # instead, a slow host could end it before the second wake's claim, which
    # then (rightly) sees a finished run inside the gap: "too_soon".
    both_answered: list[asyncio.Event] = []

    async def held(job: WatchJob, day: str, *, slot: str = "", path: Any = None) -> runner.RunOutcome:
        await both_answered[0].wait()
        runner._finish(job.id, day, runner.RunOutcome("done"), [], path=None, slot=slot)
        return runner.RunOutcome("done")

    monkeypatch.setattr(runner, "run_job", held)

    async def go() -> list[str]:
        both_answered.append(asyncio.Event())
        outcomes = await asyncio.gather(
            runner.start_on_notice(wakeable, NOW), runner.start_on_notice(wakeable, NOW + timedelta(seconds=1)),
        )
        both_answered[0].set()
        await runner._tasks[wakeable.id]
        return sorted(outcomes)

    assert asyncio.run(go()) == ["already_running", "started"]
    [row] = _rows()
    assert row[1].startswith(runner.NOTICE_PREFIX) and row[2] == "done"


def test_a_scheduled_run_doesnt_hold_a_wake_back(wakeable: WatchJob, monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(job: WatchJob, day: str, *, slot: str = "", path: Any = None) -> runner.RunOutcome:
        runner._finish(job.id, day, runner.RunOutcome("done"), [], path=None, slot=slot)
        return runner.RunOutcome("done")

    monkeypatch.setattr(runner, "run_job", instant)
    assert runner.claim("example", DAY, NOW) == "run"
    runner._finish("example", DAY, runner.RunOutcome("done"), [], path=None)
    assert _wake(wakeable, NOW + timedelta(minutes=2)) == "started"


def test_a_fresh_woken_run_holds_the_slots(wakeable: WatchJob) -> None:
    runner.claim_now("example", DAY, "notice@08:00:00", NOW, prefix=runner.NOTICE_PREFIX, cap=12)
    assert runner.claim("example", DAY, NOW + timedelta(minutes=1)) is None
    with pytest.raises(runner.RunNowRefused) as refused:
        runner.claim_now("example", DAY, "now@08:01:00", NOW + timedelta(minutes=1))
    assert refused.value.code == "already_running"
    # Once stale it's failed, never retried, and the slot runs.
    assert runner.claim("example", DAY, NOW + runner.STALE_AFTER) == "run"
    assert ("notice@08:00:00", "failed", "run_stalled") in [r[1:] for r in _rows()]


def test_a_wake_is_refused_when_the_job_may_not_run(
    wakeable: WatchJob, monkeypatch: pytest.MonkeyPatch, roster: SimpleNamespace,  # noqa: F811
) -> None:
    monkeypatch.setattr("openexecutive.scheduler.pause.is_paused", lambda: True)
    assert _wake(wakeable) == "paused"
    monkeypatch.setattr("openexecutive.scheduler.pause.is_paused", lambda: False)
    monkeypatch.setattr(runner, "in_quiet_hours", lambda _t: True)
    assert _wake(wakeable) == "quiet_hours"
    monkeypatch.setattr(runner, "in_quiet_hours", lambda _t: False)
    weekdays_only = dataclasses.replace(wakeable, weekdays=frozenset({0}))
    monkeypatch.setitem(registry._JOBS, wakeable.id, weekdays_only)
    assert _wake(weekdays_only) == "not_today"  # NOW is a Tuesday
    monkeypatch.setitem(registry._JOBS, wakeable.id, wakeable)
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    assert _wake(wakeable) == "held"
    monkeypatch.delenv("SCHEDULER_ENABLED")
    watch_settings.save(
        wakeable, enabled=False, settings={"company": "Acme", "limit": 200}, reviewer_person_id=None,
        set_reviewer=False, configured_by_person_id=roster.principal, now=datetime.now(UTC),
    )
    assert _wake(wakeable) == "job_off"
    _enable(wakeable, roster.principal)
    monkeypatch.delenv("ERPNEXT_WATCH_JOBS_ENABLED")
    assert _wake(wakeable) == "job_off"
    assert _rows() == []
    # Refusals are counted on the batch's row, never a row each.
    assert _audit_rows("watch_job_run_notice") == []


def test_settings_shows_a_woken_run_as_one(wakeable: WatchJob, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.api.routes import watch_jobs as watch_route

    async def instant(job: WatchJob, day: str, *, slot: str = "", path: Any = None) -> runner.RunOutcome:
        runner._finish(job.id, day, runner.RunOutcome("done"), [], path=None, slot=slot)
        return runner.RunOutcome("done")

    monkeypatch.setattr(runner, "run_job", instant)
    assert _wake(wakeable) == "started"
    last = watch_route._last_run("example")
    assert last is not None and (last.woken, last.run_now, last.slot) == (True, False, "")


def test_the_usage_report_counts_woken_runs_apart(
    wakeable: WatchJob, erp: FakeErpnext, triage: list[Any], model: SimpleNamespace,  # noqa: F811
) -> None:
    from openexecutive.audit.logger import get_audit_logger

    erp.replies.extend([_ar(("Acme Retail", 10.0))] * 2)
    assert _wake(wakeable) == "started"
    assert runner.claim("example", "2026-11-11", datetime(2026, 11, 11, 9, tzinfo=UTC)) == "run"
    asyncio.run(runner.run_job(wakeable, "2026-11-11"))
    # The scheduled run the next day isn't counted with it.
    kinds = {k["kind"]: k for k in get_audit_logger().erpnext_usage()["kinds"]}
    assert kinds["watch_run_woken"]["count"] == 1


def test_a_woken_run_without_a_model_call_still_counts(wakeable: WatchJob, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.audit.logger import get_audit_logger

    async def instant(job: WatchJob, day: str, *, slot: str = "", path: Any = None) -> runner.RunOutcome:
        from openexecutive.audit.context import set_turn

        with set_turn(turn_id=f"watch:{job.id}:{day}:{slot}"):
            runner._audit(job, day, runner.RunOutcome("done"), reads=1, slot=slot)
        runner._finish(job.id, day, runner.RunOutcome("done"), [], path=None, slot=slot)
        return runner.RunOutcome("done")

    monkeypatch.setattr(runner, "run_job", instant)
    assert _wake(wakeable) == "started"
    kinds = {k["kind"]: k for k in get_audit_logger().erpnext_usage()["kinds"]}
    assert (kinds["watch_run_woken"]["count"], kinds["watch_run_woken"]["calls"]) == (1, 0)

