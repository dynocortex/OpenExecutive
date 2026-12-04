# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""Change notices from the ERP flag open promises
(integrations/erpnext_promises.flag_notices, the change notices receiver's
``promises`` subscriber), and the owner's next look checks what is
flagged; the breaker on a check's closes."""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.api.caller import JtiLedger
from openexecutive.integrations import erpnext_change_notices as notices
from openexecutive.integrations import erpnext_promises as ep
from openexecutive.integrations.erpnext_change_notices import ASSERTION_HEADER, PATH, Notice
from openexecutive.watch import runner

from .test_delegation_tools import OWNER, db, fresh_turn_state  # noqa: F401
from .test_erpnext_drafts import FakeErpnext, erp, extension, roster  # noqa: F401
from .test_erpnext_events import _Site
from .test_erpnext_promises import (  # noqa: F401
    COMPANY,
    INV,
    PO,
    _check,
    _invoice,
    _pay,
    _record,
    _seed,
    audited,
    clock,
    on,
)
from .test_watch_collections import signing  # noqa: F401

OTHER_COMPANY = "Borealis Parts Ltd"
VECTOR_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "erpnext" / "change_notices_vector.json"
# The shared contract's git blob, which this side copies byte for byte.
VECTOR_BLOB = "5b005c2eb101c6ce29d423b91297c05bcd6c976a"
NOW = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
# Section "the notices" of the design: every DocType a promise listens to.
PROMISE_DOCTYPES = {
    "Sales Invoice", "Payment Entry", "Journal Entry", "Purchase Order", "Purchase Receipt", "Purchase Invoice",
}


def _notice(doctype: str, event: str, *, name: str = "X-1", company: str = COMPANY, seq: int = 100) -> Notice:
    return Notice(
        doctype=doctype, name=name, company=company, events=(event,), status="Paid" if event == "status" else None,
        modified="2026-12-02 09:00:00.000000", seq=seq,
    )


def _dispatch(*batch: Notice) -> dict[str, dict[str, int]]:
    return asyncio.run(notices.dispatch(list(batch), NOW))


def _flags() -> dict[str, int]:
    with ep._conn() as conn:
        return {f"{r['owner']}:{r['name']}": int(r["flag_seq"]) for r in conn.execute(
            f"SELECT owner, name, flag_seq FROM {ep.PROMISES_TABLE}"
        )}


def _set(pid: int, **values: Any) -> None:
    sets = ", ".join(f"{k} = ?" for k in values)
    with ep._conn(immediate=True) as conn:
        conn.execute(f"UPDATE {ep.PROMISES_TABLE} SET {sets} WHERE id = ?", (*values.values(), pid))


@pytest.fixture
def board(on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Promises to pay and to deliver: the principal's on INV and PO, another
    document of each in the company, one in another company, and the
    teammate's on another invoice. A watch job a notice wakes only counts."""

    async def start(_job: Any, _now: datetime) -> str:
        return "started"

    monkeypatch.setattr(runner, "start_on_notice", start)
    on.inv = _seed(on.principal, INV)
    on.inv2 = _seed(on.principal, "ACC-SINV-2026-00108")
    on.po = _seed(on.principal, PO, doctype="Purchase Order")
    on.po2 = _seed(on.principal, "PUR-ORD-2026-00032", doctype="Purchase Order")
    on.far = _seed(on.principal, "ACC-SINV-2026-00900")
    _set(on.far, company=OTHER_COMPANY)
    on.mates = _seed(on.teammate, "ACC-SINV-2026-00109")
    return on


# --------------------------------------------------------------------------- #
# The table: which notices flag which promises
# --------------------------------------------------------------------------- #


def test_every_pair_is_one_the_erp_sends() -> None:
    sent = {(d, e) for d, events in notices.EVENTS_BY_DOCTYPE.items() for e in events}
    assert set(ep.NOTICE_FLAGS) <= sent
    assert {d for d, _ in ep.NOTICE_FLAGS} == PROMISE_DOCTYPES
    assert set(ep.NOTICE_FLAGS) == {
        ("Sales Invoice", "cancel"), ("Sales Invoice", "status"), ("Sales Invoice", "submit"),
        ("Payment Entry", "submit"), ("Payment Entry", "cancel"),
        ("Journal Entry", "submit"), ("Journal Entry", "cancel"),
        ("Purchase Order", "cancel"), ("Purchase Order", "update_after_submit"), ("Purchase Order", "status"),
        ("Purchase Receipt", "submit"), ("Purchase Receipt", "cancel"), ("Purchase Invoice", "submit"),
    }


def test_the_vector_stays_byte_identical() -> None:
    # As git stores it: a Windows checkout may have turned its line ends to CRLF.
    raw = VECTOR_PATH.read_bytes().replace(b"\r\n", b"\n")
    assert hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest() == VECTOR_BLOB  # noqa: S324 - git's blob id


@pytest.mark.parametrize(("doctype", "event"), sorted(ep.NOTICE_FLAGS))
def test_each_notice_flags_the_right_promises(board: SimpleNamespace, doctype: str, event: str) -> None:
    target, by = ep.NOTICE_FLAGS[(doctype, event)]
    named = INV if target == ep.INVOICE else PO
    before = _flags()
    done = _dispatch(_notice(doctype, event, name=named if by == "document" else "X-1"))
    after = _flags()
    changed = {k for k in after if after[k] != before[k]}
    p, t = board.principal, board.teammate
    if target == ep.INVOICE:
        expected = {f"{p}:{INV}"} if by == "document" else {f"{p}:{INV}", f"{p}:ACC-SINV-2026-00108",
                                                            f"{t}:ACC-SINV-2026-00109"}
    else:
        expected = {f"{p}:{PO}"} if by == "document" else {f"{p}:{PO}", f"{p}:PUR-ORD-2026-00032"}
    assert changed == expected
    assert all(after[k] == 100 for k in changed)
    assert done["promises"] == {"taken": 1}
    # Never another company's.
    assert after[f"{p}:ACC-SINV-2026-00900"] == 0


def test_a_document_notice_flags_every_owners_promise_on_it_and_no_other(board: SimpleNamespace) -> None:
    _seed(board.teammate, INV)
    _dispatch(_notice("Sales Invoice", "cancel", name=INV))
    flags = _flags()
    # Each owner's promise on the document: each checks theirs, as them.
    assert flags[f"{board.principal}:{INV}"] == 100 and flags[f"{board.teammate}:{INV}"] == 100
    assert flags[f"{board.teammate}:ACC-SINV-2026-00109"] == 0


def test_an_older_or_equal_seq_changes_nothing(board: SimpleNamespace) -> None:
    _dispatch(_notice("Sales Invoice", "status", name=INV, seq=100))
    for seq in (100, 99, 1):
        assert _dispatch(_notice("Sales Invoice", "status", name=INV, seq=seq))["promises"] == {"taken": 1}
    assert _flags()[f"{board.principal}:{INV}"] == 100
    # A batch takes each document's largest seq.
    _dispatch(_notice("Sales Invoice", "status", name=INV, seq=120), _notice("Sales Invoice", "cancel", name=INV,
                                                                              seq=110))
    assert _flags()[f"{board.principal}:{INV}"] == 120


def test_a_closed_promise_is_untouched_but_this_codes_own_kept_close_is_flagged(board: SimpleNamespace) -> None:
    stamp = ep._iso(board.clock.t)
    _set(board.inv, state="closed_by_owner", closed_by="owner", held=1, closed_at=stamp)
    _set(board.inv2, state="credited", closed_by="code", closed_at=stamp)
    _set(board.mates, state="expired", closed_by="expiry", closed_at=stamp)
    _dispatch(_notice("Payment Entry", "submit"))
    flags = _flags()
    assert flags[f"{board.principal}:{INV}"] == 0
    assert flags[f"{board.principal}:ACC-SINV-2026-00108"] == 0
    assert flags[f"{board.teammate}:ACC-SINV-2026-00109"] == 0
    # A promise this code closed as kept: a canceled payment may reopen it.
    _set(board.inv2, state="kept")
    _dispatch(_notice("Payment Entry", "cancel", seq=101))
    assert _flags()[f"{board.principal}:ACC-SINV-2026-00108"] == 101


def test_a_notice_for_an_unknown_document_is_a_no_op(board: SimpleNamespace) -> None:
    before = _flags()
    assert ep.flag_notices([_notice("Sales Invoice", "cancel", name="ACC-SINV-2026-99999")]) == {"flagged": 0}
    assert ep.flag_notices([_notice("Payment Entry", "submit", company="Nobody Ltd")]) == {"flagged": 0}
    _dispatch(_notice("Sales Invoice", "cancel", name="ACC-SINV-2026-99999", seq=200))
    # A pair it doesn't take never reaches it.
    assert "promises" not in _dispatch(_notice("Sales Invoice", "workflow", name=INV))
    assert _flags() == before


def test_the_subscriber_never_reads_the_erp_or_calls_a_model(
    board: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no read, model or message")

    monkeypatch.setattr(ep, "_read", never)
    monkeypatch.setattr("anthropic.AsyncAnthropic", never)
    for (doctype, event), (target, by) in ep.NOTICE_FLAGS.items():
        named = INV if target == ep.INVOICE else PO
        done = _dispatch(_notice(doctype, event, name=named if by == "document" else "X-1", seq=500))
        assert "failed" not in done["promises"]
    assert board.erp.calls == [] and board.erp.session.call_tool.await_count == 0
    # No audit row of its own: the receiver's batch row counts it.
    assert board.audited == []


def test_off_flags_nothing(board: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ERPNEXT_PROMISES", "off")
    assert ep.notice_pairs() == frozenset()
    assert "promises" not in _dispatch(_notice("Payment Entry", "submit"))
    assert set(_flags().values()) == {0}


# --------------------------------------------------------------------------- #
# The registry
# --------------------------------------------------------------------------- #


def test_both_subscribers_are_registered() -> None:
    assert [s.name for s in notices.SUBSCRIBERS] == ["watch_jobs", "promises"]


def test_one_failing_subscriber_doesnt_stop_the_other(board: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*_a: Any) -> str:
        raise RuntimeError("x")

    # A Purchase Order's status wakes the late-deliveries job and flags promises.
    monkeypatch.setattr(runner, "start_on_notice", boom)
    done = _dispatch(_notice("Purchase Order", "status", name=PO))
    assert done == {"watch_jobs": {"failed": 1}, "promises": {"taken": 1}}
    assert _flags()[f"{board.principal}:{PO}"] == 100
    started: list[str] = []

    async def start(job: Any, _now: datetime) -> str:
        started.append(job.id)
        return "started"

    def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("y")

    monkeypatch.setattr(runner, "start_on_notice", start)
    monkeypatch.setattr(ep, "flag_notices", broken)
    done = _dispatch(_notice("Purchase Order", "status", name=PO, seq=101))
    assert done["promises"] == {"failed": 1} and done["watch_jobs"]["started"] >= 1 and started
    assert _flags()[f"{board.principal}:{PO}"] == 100


# --------------------------------------------------------------------------- #
# Through the route
# --------------------------------------------------------------------------- #


def test_a_signed_payment_notice_flags_through_the_route(board: SimpleNamespace,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    signer = _Site()
    monkeypatch.setenv("ERPNEXT_PANEL_PUBLIC_KEYS", signer.public_keys)
    monkeypatch.setenv("ERPNEXT_CHANGE_NOTICES", "true")
    monkeypatch.setattr(notices, "_ledger", JtiLedger())
    monkeypatch.setattr(notices, "_recent", notices.deque())
    app = FastAPI()
    app.include_router(notices.router)
    client = TestClient(app)
    payment = {"doctype": "Payment Entry", "name": "ACC-PAY-2026-00042", "company": COMPANY, "events": ["submit"],
               "status": None, "modified": "2026-12-02 09:10:00.000000", "seq": 18342}

    def post(body: dict[str, Any]) -> Any:
        raw = json.dumps(body).encode()
        return client.post(PATH, content=raw, headers={
            "content-type": "application/json", ASSERTION_HEADER: signer.sign(raw, aud=notices.AUDIENCE),
        })

    assert post({"notices": [payment]}).status_code == 200
    flags = _flags()
    assert flags[f"{board.principal}:{INV}"] == 18342 and flags[f"{board.principal}:{PO}"] == 0
    # One audit row, the receiver's, with counts only.
    [(kind, _summary, kw)] = board.audited
    assert kind == "integration_inbound"
    # How many notices it took, never how many promises (whose they are).
    assert kw["details"]["subscribers"] == {"promises": {"taken": 1}}
    assert "ACC-PAY" not in json.dumps(kw["details"]) and "Aurora" not in json.dumps(kw["details"])
    # The same notice again is a repeat: no subscriber sees it.
    assert post({"notices": [payment]}).json()["repeats"] == 1
    assert board.audited[-1][2]["details"]["subscribers"] == {}


# --------------------------------------------------------------------------- #
# The owner's next look
# --------------------------------------------------------------------------- #


def test_a_payment_notice_then_the_owners_look_closes_the_promise(on: SimpleNamespace) -> None:
    promise = _record(on, _invoice())
    # Past its date, in another company: not flagged, so read second.
    later = _seed(on.principal, "ACC-SINV-2026-00120", by="2026-11-28")
    _set(later, company=OTHER_COMPANY)
    on.clock.t += timedelta(minutes=2)
    _dispatch(_notice("Payment Entry", "submit", seq=18342))
    result = _check(on, _invoice(outstanding=0, payments=[_pay("2026-12-02", 8320.0)]),
                    _invoice("ACC-SINV-2026-00120", company=OTHER_COMPANY))
    assert [s["name"] for _t, s in on.erp.calls[-2:]] == [INV, "ACC-SINV-2026-00120"]
    assert result.applied[promise.id] == "closed"
    kept = ep.get(promise.id, on.principal, OWNER)
    assert kept is not None and (kept.state, kept.checked_seq, kept.flag_seq) == ("kept", 18342, 18342)
    assert later in result.applied


def test_a_notice_mid_check_leaves_the_promise_flagged(on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    pid = _record(on, _invoice()).id
    on.clock.t += timedelta(minutes=2)
    _dispatch(_notice("Sales Invoice", "status", name=INV, seq=10))
    real = ep._read

    async def read_then_notice(*args: Any, **kw: Any) -> ep.Read:
        await notices.dispatch([_notice("Payment Entry", "submit", seq=11)], NOW)
        return await real(*args, **kw)

    monkeypatch.setattr(ep, "_read", read_then_notice)
    _check(on, _invoice(outstanding=8320.0))
    found = ep.get(pid, on.principal, OWNER)
    assert found is not None and (found.flag_seq, found.checked_seq) == (11, 10)
    monkeypatch.setattr(ep, "_read", real)
    on.clock.t += timedelta(minutes=2)
    # Still flagged, so the next look reads it again.
    assert _check(on, _invoice(outstanding=8320.0)).reads == 1


def test_company_wide_flags_reach_every_promise_in_turn(on: SimpleNamespace) -> None:
    names = [f"ACC-SINV-2026-0050{i}" for i in range(5)]
    for name in names:
        _seed(on.principal, name, by="2026-12-20")
    read: list[str] = []
    for seq in (1, 2):
        _dispatch(_notice("Payment Entry", "submit", seq=seq))
        on.erp.calls.clear()
        on.erp.replies.extend(_invoice(n, outstanding=100.0) for n in names)
        asyncio.run(ep.check(on.owner, on.caller))
        on.erp.replies.clear()
        read += [s["name"] for _t, s in on.erp.calls]
        on.clock.t += timedelta(minutes=2)
    # The first look reads three; the next, the two it hadn't, first.
    assert read[:3] == names[:3] and read[3:5] == names[3:]
    assert all(p.state == "open" for p in ep.open_promises(on.principal, OWNER))


# --------------------------------------------------------------------------- #
# The breaker
# --------------------------------------------------------------------------- #


def test_the_breaker_leaves_promises_open_past_the_hours_closes(on: SimpleNamespace) -> None:
    stamp = ep._iso(on.clock.t)
    for i in range(ep.BREAKER_CLOSES):
        pid = _seed(on.principal, f"ACC-SINV-2026-{i:05d}X")
        _set(pid, state="kept", closed_by="code", closed_at=stamp)
    promise = _record(on, _invoice())
    on.clock.t += timedelta(minutes=2)
    _dispatch(_notice("Sales Invoice", "status", name=INV, seq=7))
    result = _check(on, _invoice(outstanding=0, payments=[_pay("2026-12-02", 8320.0)]))
    assert result.applied == {promise.id: "breaker"}
    held_back = ep.get(promise.id, on.principal, OWNER)
    assert held_back is not None and held_back.state == "open" and held_back.flag_seq > held_back.checked_seq
    # An hour on, the closes are counted afresh.
    on.clock.t += ep.BREAKER_WINDOW + timedelta(minutes=1)
    assert _check(on, _invoice(outstanding=0, payments=[_pay("2026-12-02", 8320.0)])).applied == {
        promise.id: "closed"}

