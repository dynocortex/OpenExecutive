# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""A person's own file of ERP rows: the ``erp_file`` tool
(orchestrator/erp_file_tools.py), where it is offered, the ``export_run``
marker and ``purpose: "export"`` in orchestrator/erpnext_caller.py, the
gateway's branch, refusal and hiding of ``erpnext__export_rows``, and its pin
gate. The store and the routes are tests/unit/test_erp_files.py. The
contract with oe_connector is the shared vector
tests/fixtures/erpnext/export_rows_vector.json."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.api.caller import Caller
from openexecutive.delegation import lockdown
from openexecutive.delegation.settings import pin_turn_delegation
from openexecutive.orchestrator import (
    erp_file_tools,
    erp_files,
    erpnext_caller,
    erpnext_tool_pin,
    mcp_gateway,
)
from openexecutive.orchestrator import outside_content as oc
from openexecutive.orchestrator.erpnext_caller import (
    ASSERTION_ARG,
    EXPORT_TOOL,
    PURPOSE_EXPORT,
    ErpnextCaller,
)
from openexecutive.orchestrator.schedule_tools import (
    MCP_CLIENT_WITHHELD_TOOLS,
    PRIVATE_TURN_WITHHELD_TOOLS,
    UNATTENDED_WITHHELD_TOOLS,
    erpnext_panel_withholds,
    set_session,
)
from openexecutive.orchestrator.session import Session
from openexecutive.people import store as people_store
from openexecutive.prompts import connected_systems as cs

from .test_delegation_tools import OWNER, TEAM, db, fresh_turn_state  # noqa: F401
from .test_erpnext_caller import VECTOR_PRIVATE_KEY, _claims
from .test_erpnext_drafts import (  # noqa: F401
    FakeErpnext,
    _owner_turn,
    _teammate_turn,
    erp,
    extension,
    roster,
)

VECTOR_FILE = Path(__file__).resolve().parent.parent / "fixtures" / "erpnext" / "export_rows_vector.json"
VECTOR: dict[str, Any] = json.loads(VECTOR_FILE.read_text(encoding="utf-8"))
FIELDS = [c["field"] for c in VECTOR["manifest"]["columns"]]
ARGS: dict[str, Any] = {
    "doctype": "Sales Invoice", "fields": FIELDS,
    "filters": {"company": "Example Company", "posting_date": ["between", ["2025-12-01", "2026-11-30"]]},
}
EXPORT_ID = VECTOR["manifest"]["export_id"]
# Cell values no log line or audit row may ever carry.
CELLS = ("ACC-SINV-2026-00042", "Metro Transit Works", "98765.43", "=HYPERLINK(evil)")


def _csv() -> bytes:
    lines = [",".join(FIELDS), f"{CELLS[0]},2026-01-05,{CELLS[1]},{CELLS[2]}", f"ACC-SINV-2026-00043,2026-01-06,'{CELLS[3]},10"]
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def _now_iso(**shift: float) -> str:
    when = datetime.now(UTC) + timedelta(**shift)
    return when.astimezone(timezone(timedelta(hours=-5))).isoformat(timespec="seconds")


def _manifest(data: bytes, **changes: Any) -> dict[str, Any]:
    size = erpnext_caller.EXPORT_CHUNK_BYTES
    return {
        **VECTOR["manifest"], "bytes": len(data), "rows": 2, "sha256": hashlib.sha256(data).hexdigest(),
        "chunks": -(-len(data) // size), "as_of": _now_iso(), **changes,
    }


def _chunks(data: bytes, export_id: str = EXPORT_ID) -> list[str]:
    size = erpnext_caller.EXPORT_CHUNK_BYTES
    parts = [data[i:i + size] for i in range(0, len(data), size)]
    return [
        json.dumps({
            "export_id": export_id, "chunk": i, "chunks": len(parts), "data": base64.b64encode(p).decode("ascii"),
            "chunk_sha256": hashlib.sha256(p).hexdigest(), "last": i == len(parts) - 1,
        })
        for i, p in enumerate(parts)
    ]


def _serve(erp: FakeErpnext, data: bytes | None = None, **changes: Any) -> bytes:
    data = _csv() if data is None else data
    manifest = _manifest(data, **changes)
    erp.replies.append(json.dumps(manifest))
    erp.replies.extend(_chunks(data, manifest["export_id"]))
    return data


def _refused(words: str) -> str:
    return json.dumps({"error": f"Tool error: {words}"})


@pytest.fixture(autouse=True)
def audit_rows(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Every audit row written, kept here (and out of any shared database)."""
    rows: list[tuple[str, dict[str, Any]]] = []

    def log_event(event: str, summary: str, **kw: Any) -> None:
        rows.append((event, {**dict(kw.get("details") or {}), "_to": kw.get("private_to_person"),
                             "_private": kw.get("private")}))

    monkeypatch.setattr("openexecutive.audit.log_event", log_event)
    return rows


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The company folder in the test's own directory, and no sweep yet."""
    monkeypatch.setenv("COMPANY_PROFILE_PATH", str(tmp_path / "company" / "profile.yaml"))
    monkeypatch.setattr(erp_files, "_last_sweep", None)
    return tmp_path / "company" / "erp_files"


@pytest.fixture
def files(erp: FakeErpnext, store: Path, monkeypatch: pytest.MonkeyPatch) -> FakeErpnext:
    """Files on for everyone, and the pin pair landed: export_rows pinned."""
    monkeypatch.setenv("ERPNEXT_FILES", "all")
    monkeypatch.setattr(erpnext_tool_pin, "TOOL_DIGESTS", {**erpnext_tool_pin.TOOL_DIGESTS, "export_rows": "e" * 64})
    return erp


def _make(session: Session | None, tool_input: dict[str, Any] | None = None) -> str:
    async def go() -> str:
        with set_session(session):
            return await erp_file_tools.handle_erp_file(dict(ARGS if tool_input is None else tool_input))

    return asyncio.run(go())


def _error(out: str) -> str:
    parsed = json.loads(out)
    assert isinstance(parsed, dict) and "error" in parsed, out
    return str(parsed["error"])


def _person(pid: int) -> Any:
    return people_store.get_person(pid)


def _keep(owner: int, *, as_of: str | None = None, data: bytes | None = None, name: str = "f.csv") -> erp_files.ErpFile:
    payload = _csv() if data is None else data
    label = {"source": {"kind": "doctype", "name": "Sales Invoice"}, "rows": 2, "columns": []}
    return erp_files.keep(owner, erp_files._current_email(owner), name, label, payload,
                          hashlib.sha256(payload).hexdigest(), as_of or _now_iso())


# --------------------------------------------------------------------------- #
# The contract
# --------------------------------------------------------------------------- #


def test_the_vector_is_the_agreed_copy() -> None:
    plain = VECTOR_FILE.read_bytes().replace(b"\r\n", b"\n")
    blob = hashlib.sha1(b"blob %d\0" % len(plain) + plain).hexdigest()  # noqa: S324 — git's id
    assert blob == "431ea0143a341680e742625e0191b78ab95ba110"


def test_this_side_holds_the_shared_contract() -> None:
    assert f"erpnext__{VECTOR['tool']}" == EXPORT_TOOL
    assert (VECTOR["caller"]["kind"], VECTOR["caller"]["purpose"]) == ("user", PURPOSE_EXPORT)
    assert tuple(VECTOR["sources"]["doctypes"]) == erp_file_tools.EXPORT_DOCTYPES
    assert tuple(VECTOR["sources"]["reports"]) == erp_file_tools.EXPORT_REPORTS
    assert VECTOR["max_bytes"] == erpnext_caller.EXPORT_MAX_BYTES
    assert VECTOR["chunk_bytes"] == erpnext_caller.EXPORT_CHUNK_BYTES
    # One flat object schema; the three shapes are named beside it, and this
    # side's own checks hold them.
    schema = VECTOR["arguments"]
    assert schema["type"] == "object" and schema["additionalProperties"] is False
    assert not {"oneOf", "anyOf", "allOf", "required"} & set(schema)
    props = schema["properties"]
    doctype, report, chunk = VECTOR["shapes"]
    for shape, keys in (
        (doctype, erpnext_caller._EXPORT_DOCTYPE_KEYS),
        (report, erpnext_caller._EXPORT_REPORT_KEYS),
        (chunk, erpnext_caller._EXPORT_CHUNK_KEYS),
    ):
        assert set(shape["required"]) | set(shape["optional"]) == keys
    assert set(props) == (
        erpnext_caller._EXPORT_DOCTYPE_KEYS | erpnext_caller._EXPORT_REPORT_KEYS | erpnext_caller._EXPORT_CHUNK_KEYS
    )
    assert props["fields"]["maxItems"] == erpnext_caller.EXPORT_FIELDS_MAX
    assert props["columns"]["maxItems"] == erpnext_caller.EXPORT_FIELDS_MAX
    assert props["doctype"]["maxLength"] == erpnext_caller.EXPORT_TEXT_MAX
    assert props["export_id"]["pattern"] == f"^{erpnext_caller.EXPORT_ID.pattern}$"
    for refusal in VECTOR["refusals"]:
        assert erp_file_tools.REFUSAL_WORDS[refusal["case"]] == refusal["words"]
        filled = refusal["words"].replace("{", "").replace("}", "")
        assert erp_file_tools.refusal_code(f"Tool error: {filled}") == refusal["case"]
    assert set(erp_file_tools.REFUSAL_WORDS) == {r["case"] for r in VECTOR["refusals"]}


def test_the_vectors_shapes_fit_and_nothing_else() -> None:
    assert erpnext_caller.export_start_fits(ARGS)
    assert erpnext_caller.export_start_fits({"report_name": "General Ledger", "filters": {"company": "X"}})
    assert erpnext_caller.export_chunk_fits({"export_id": EXPORT_ID, "chunk": 0})
    for wrong in (
        {**ARGS, "group_by": "customer"}, {**ARGS, "aggregates": []}, {**ARGS, "fields": []},
        {**ARGS, "fields": ["x"] * 31}, {"doctype": "Sales Invoice"}, {"report_name": "General Ledger"},
        {"report_name": "General Ledger", "filters": []},
    ):
        assert not erpnext_caller.export_start_fits(wrong), wrong
    for wrong in ({"export_id": "short", "chunk": 0}, {"export_id": EXPORT_ID, "chunk": -1},
                  {"export_id": EXPORT_ID, "chunk": True}, {"export_id": EXPORT_ID, "chunk": 0, "x": 1}):
        assert not erpnext_caller.export_chunk_fits(wrong), wrong


def test_the_vectors_manifest_reads_with_its_per_column_mask_and_offset() -> None:
    manifest = erp_file_tools._manifest(dict(VECTOR["manifest"]), ARGS)
    label = erp_file_tools.label_of(manifest, ARGS)
    assert label["grain"] == "one row per Sales Invoice" and label["grain_doctype"] is None
    assert [c["masked"] for c in label["columns"]] == [False] * 4
    assert label["as_of"] == "2026-12-02T09:14:07-05:00" and label["time_zone"] == "America/New_York"
    lines = {**VECTOR["manifest"], **VECTOR["line_grain_example"]}
    line_args = {**ARGS, "fields": [c["field"] for c in lines["columns"]]}
    line_label = erp_file_tools.label_of(erp_file_tools._manifest(lines, line_args), line_args)
    assert line_label["grain"] == "one row per Sales Invoice Item"
    # Anything else in the manifest's place is no file.
    for wrong in (
        {"chunks": 2}, {"export_id": "x"}, {"sha256": "nope"}, {"grain": "line"}, {"as_of": "2026-12-02T09:14:07"},
        {"source": {"kind": "report", "name": "Sales Invoice"}}, {"columns": [{"field": "x"}]},
        {"bytes": erpnext_caller.EXPORT_MAX_BYTES + 1},
    ):
        with pytest.raises(erp_file_tools._Failed):
            erp_file_tools._manifest({**VECTOR["manifest"], **wrong}, ARGS)


def test_the_erps_filters_in_a_label_are_bounded_whatever_their_shape() -> None:
    base = erp_file_tools._manifest(dict(VECTOR["manifest"]), ARGS)
    for applied in ({"company": "X"}, "text", None, [["x", "=", "y" * 5000]]):
        label = erp_file_tools.label_of({**base, "filters_applied": applied}, ARGS)
        assert label["filters"] == [] and label["filters_shown"] is False
    many = [["f", "=", str(i)] for i in range(40)]
    cut = erp_file_tools.label_of({**base, "filters_applied": many}, ARGS)
    assert len(cut["filters"]) == 30 and cut["filters_shown"] is False
    shown = erp_file_tools.label_of({**base, "filters_applied": [["company", "=", "X"]]}, ARGS)
    assert shown["filters_shown"] is True


def test_a_label_whose_filters_were_dropped_never_reads_as_unfiltered(
    roster: SimpleNamespace, store: Path,
) -> None:
    base = erp_file_tools._manifest(dict(VECTOR["manifest"]), ARGS)
    row = erp_files.unkept(1, "f.csv", erp_file_tools.label_of({**base, "filters_applied": {"x": 1}}, ARGS),
                           b"x", "0" * 64, _now_iso())
    out = erp_file_tools.render(row)
    assert "never read it as unfiltered" in out and '"filters": "not shown"' in out
    plain = erp_files.unkept(1, "f.csv", erp_file_tools.label_of(base, ARGS), b"x", "0" * 64, _now_iso())
    assert "unfiltered" not in erp_file_tools.render(plain)


def test_an_oversized_chunk_is_refused_before_it_is_decoded() -> None:
    huge = {"export_id": EXPORT_ID, "chunk": 0, "chunks": 1, "last": True, "chunk_sha256": "0" * 64,
            "data": "A" * (4 * (erpnext_caller.EXPORT_CHUNK_BYTES // 3 + 2))}
    with pytest.raises(erp_file_tools._Failed, match="erp-file-bad-chunk"):
        erp_file_tools._chunk(huge, EXPORT_ID, 0, 1)


def test_the_tool_offers_exactly_the_vectors_sources() -> None:
    schema = erp_file_tools.ERP_FILE_TOOL["input_schema"]["properties"]
    assert schema["doctype"]["enum"] == VECTOR["sources"]["doctypes"]
    assert schema["report_name"]["enum"] == VECTOR["sources"]["reports"]
    for never in ("group_by", "aggregates", "export_id", "chunk", ASSERTION_ARG):
        assert never not in schema
    assert erp_file_tools.start_arguments({**ARGS, "name": "x"}) == ARGS
    assert isinstance(erp_file_tools.start_arguments({**ARGS, "doctype": "Address"}), str)
    assert isinstance(erp_file_tools.start_arguments({**ARGS, "group_by": "customer"}), str)
    assert isinstance(erp_file_tools.start_arguments({**ARGS, "report_name": "General Ledger"}), str)


# --------------------------------------------------------------------------- #
# The pin
# --------------------------------------------------------------------------- #


def _unpin(monkeypatch: pytest.MonkeyPatch) -> None:
    """As before its pin pair: no digest, and on the awaiting list."""
    pins = {k: v for k, v in erpnext_tool_pin.TOOL_DIGESTS.items() if k != "export_rows"}
    monkeypatch.setattr(erpnext_tool_pin, "TOOL_DIGESTS", pins)
    monkeypatch.setattr(cs, "ERPNEXT_WITHHELD_AWAITING_PIN", cs.ERPNEXT_WITHHELD_AWAITING_PIN | {EXPORT_TOOL})


def test_export_rows_is_pinned_at_oe_connectors_definition() -> None:
    # Withheld, off the awaiting list, and pinned: the pair took both together.
    assert erpnext_tool_pin.TOOL_DIGESTS["export_rows"] == (
        "8d9d6387329d9427bae78f4e2d49a79dea1f005035082ed2a77eaefca109bca1"
    )
    assert EXPORT_TOOL in cs.ERPNEXT_WITHHELD_TOOLS and EXPORT_TOOL not in cs.ERPNEXT_WITHHELD_AWAITING_PIN
    assert not erpnext_caller.export_awaiting_pin()
    # In the digest of every pin since (a later pair moves the digest).
    assert erpnext_tool_pin.tools_digest(erpnext_tool_pin.TOOL_DIGESTS) == erpnext_tool_pin.TOOLS_DIGEST


def test_the_gate_holds_without_the_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    _unpin(monkeypatch)
    assert erpnext_caller.export_awaiting_pin()


def test_before_the_pin_pair_nothing_is_offered_or_reaches_the_erp(
    erp: FakeErpnext, roster: SimpleNamespace, store: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _unpin(monkeypatch)
    monkeypatch.setenv("ERPNEXT_FILES", "all")
    session = _owner_turn(roster)
    assert not erp_file_tools.offered(session)
    with pytest.raises(erpnext_caller.ExportRefused, match="export-awaiting-pin"), set_session(session), \
            erpnext_caller.export_run(ARGS, _person(roster.principal)):
        pass
    assert "private conversation" in _error(_make(session))

    async def go() -> str:
        with set_session(session):
            return await mcp_gateway.get_active_gateway().call_tool(  # type: ignore[union-attr]
                {"name": EXPORT_TOOL, "arguments": dict(ARGS)},
            )

    assert "not available here" in _error(asyncio.run(go()))
    assert erp.calls == []


# --------------------------------------------------------------------------- #
# Where it is offered
# --------------------------------------------------------------------------- #


def test_the_principal_is_offered_it_in_their_own_chat(files: FakeErpnext, roster: SimpleNamespace) -> None:
    assert erp_file_tools.offered(_owner_turn(roster))


@pytest.mark.parametrize("session_id", ["slack:dm:D0123", "discord:dm:42", "telegram:123456789"])
def test_the_principal_is_offered_it_in_a_chat_apps_private_message(
    files: FakeErpnext, roster: SimpleNamespace, session_id: str,
) -> None:
    dm = Session(
        session_id=session_id, origin_channel=session_id.split(":")[0], caller_person_id=roster.principal,
        origin_channel_ref=session_id.split(":")[-1], speaker_verified=True,
    )
    pin_turn_delegation(dm, "a file of this month's sales invoices")
    assert erp_file_tools.offered(dm)


def test_a_verified_teammate_in_a_private_chat_is_offered_it_under_all_only(
    files: FakeErpnext, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _teammate_turn(roster, monkeypatch)
    assert erp_file_tools.offered(session)
    monkeypatch.setenv("ERPNEXT_FILES", "principal")
    assert not erp_file_tools.offered(session)
    assert erp_file_tools.offered(_owner_turn(roster))
    monkeypatch.setenv("ERPNEXT_FILES", "off")
    assert not erp_file_tools.offered(_owner_turn(roster))


def test_a_teammate_without_a_signed_sign_in_is_not_offered_it(files: FakeErpnext, roster: SimpleNamespace) -> None:
    assert not erp_file_tools.offered(Session(from_web_chat=True, caller_person_id=roster.teammate))


def _refused_turn(files: FakeErpnext, session: Session, marker: Any = contextlib.nullcontext) -> None:
    with marker():
        assert not erp_file_tools.offered(session)
        assert "error" in json.loads(_make(session))
    assert files.calls == []


def test_refused_on_the_desk(files: FakeErpnext, roster: SimpleNamespace) -> None:
    desk = Session(from_web_chat=True, from_host=True, web_caller_signed_in=True, caller_person_id=roster.principal)
    _refused_turn(files, desk)
    _refused_turn(files, _owner_turn(roster), lambda: erpnext_caller.route_turn(erpnext_caller.ROUTE_HOST))


def test_refused_on_the_erp_panel(files: FakeErpnext, roster: SimpleNamespace) -> None:
    _refused_turn(files, Session(origin_channel="erpnext", erpnext_panel_email=OWNER, read_erpnext=True))
    _refused_turn(files, _owner_turn(roster), lambda: erpnext_caller.route_turn(erpnext_caller.ROUTE_PANEL))
    assert erpnext_panel_withholds(erp_file_tools.ERP_FILE, {})


@pytest.mark.parametrize(
    "session_id",
    ["slack:channel:C0123", "slack:thread:C0123:1700000000.1", "discord:channel:42", "telegram:-1001234567890"],
)
def test_refused_in_a_chat_apps_shared_space(files: FakeErpnext, roster: SimpleNamespace, session_id: str) -> None:
    shared = Session(session_id=session_id, origin_channel=session_id.split(":")[0], caller_person_id=roster.principal)
    _refused_turn(files, shared)
    _refused_turn(files, Session(from_web_chat=True, caller_person_id=roster.principal, shared_chat=True))


def test_refused_on_a_demo_turn(files: FakeErpnext, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    _refused_turn(files, Session(from_web_chat=True, caller_person_id=roster.principal, demo_caller=True))
    monkeypatch.setattr("openexecutive.people.demo.is_demo_person", lambda person_id: True)
    _refused_turn(files, _owner_turn(roster))


def test_refused_unattended_queued_or_replayed(files: FakeErpnext, roster: SimpleNamespace) -> None:
    _refused_turn(files, Session(unattended=True, caller_person_id=roster.principal))
    _refused_turn(files, Session(from_web_chat=True, caller_person_id=roster.principal, run_for_person_id=roster.teammate))
    _refused_turn(files, Session(from_web_chat=True, caller_person_id=roster.principal, replay=True))
    assert "private conversation" in _error(_make(None))
    assert erp_file_tools.ERP_FILE in UNATTENDED_WITHHELD_TOOLS


def test_refused_by_email(files: FakeErpnext, roster: SimpleNamespace) -> None:
    _refused_turn(files, Session(origin_channel="email", caller_person_id=roster.principal))
    _refused_turn(files, Session(from_web_chat=True, caller_person_id=roster.principal, email_from=OWNER))
    _refused_turn(files, Session(private_to_principal=True, caller_person_id=roster.principal))
    assert erp_file_tools.ERP_FILE in PRIVATE_TURN_WITHHELD_TOOLS


def test_refused_on_an_ai_apps_turn(files: FakeErpnext, roster: SimpleNamespace) -> None:
    _refused_turn(files, Session(from_mcp_client=True, caller_person_id=roster.principal))
    _refused_turn(files, _owner_turn(roster), lambda: erpnext_caller.route_turn(erpnext_caller.ROUTE_AI_APP))
    assert erp_file_tools.ERP_FILE in MCP_CLIENT_WITHHELD_TOOLS


def test_mail_read_this_turn_shuts_it_and_an_erp_read_leaves_it_open() -> None:
    assert lockdown.mail_touched_withholds(erp_file_tools.ERP_FILE, {})
    assert oc.source_of(erp_file_tools.ERP_FILE, ARGS) == oc.ERPNEXT

    async def go() -> None:
        state = oc.begin_turn(Session())
        try:
            oc.mark(oc.ERPNEXT)
            assert not oc.outside_withholds(erp_file_tools.ERP_FILE, {})
            # Its own export is never a model's call, after a read or not.
            assert oc.outside_withholds("call_tool", {"name": EXPORT_TOOL, "arguments": ARGS})
            oc.mark(oc.WEB)
            assert oc.outside_withholds(erp_file_tools.ERP_FILE, {})
        finally:
            oc.end_turn(state)

    asyncio.run(go())


def test_the_handler_refuses_on_its_own_after_a_mail_read(files: FakeErpnext, roster: SimpleNamespace) -> None:
    from openexecutive.delegation.settings import turn_delegation

    session = _owner_turn(roster)
    pinned = turn_delegation(session)
    assert pinned is not None
    pinned.touched_mail = pinned.read_mail = True
    assert erp_file_tools.ERP_FILE in _error(_make(session))
    assert files.calls == []


# --------------------------------------------------------------------------- #
# Making a file
# --------------------------------------------------------------------------- #


def test_the_principal_makes_a_file_read_once_as_them(
    files: FakeErpnext, roster: SimpleNamespace, store: Path, audit_rows: list[tuple[str, dict[str, Any]]],
) -> None:
    data = _serve(files)
    out = _make(_owner_turn(roster), {**ARGS, "name": "sales 2026.csv"})
    assert "Made erp:" in out and "<untrusted_content" in out
    (row,) = erp_files.list_files(roster.principal)
    assert row.name == "sales 2026.csv" and row.handle in out
    assert erp_files.data_path(row).read_bytes() == data
    assert erp_files.data_path(row) == store / row.id / "data.csv"
    # The start, then its one chunk: each signed as the principal, for export.
    (start_tool, start), (chunk_tool, chunk) = files.calls
    assert start_tool == chunk_tool == EXPORT_TOOL
    assert {k: v for k, v in start.items() if k != ASSERTION_ARG} == ARGS
    assert {k: v for k, v in chunk.items() if k != ASSERTION_ARG} == {"export_id": EXPORT_ID, "chunk": 0}
    for index in (0, 1):
        claims = files.claims(index)
        assert (claims["kind"], claims["sub"], claims["purpose"], claims["tool"]) == (
            "user", OWNER, PURPOSE_EXPORT, "export_rows",
        )
    # The label, built in code: the ERP's text inside the untrusted block,
    # and never a row.
    block = out[out.index("<untrusted_content"):]
    assert "Example Company" in block and "Example Company" not in out[:out.index("<untrusted_content")]
    for cell in CELLS:
        assert cell not in out
    made = [d for e, d in audit_rows if e == "erp_file_made"]
    assert made and made[0]["_to"] == roster.principal and made[0]["handle"] == row.handle


def test_the_file_is_kept_off_the_event_loop_under_the_stores_lock(
    files: FakeErpnext, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    kept = erp_files.keep
    seen: list[tuple[bool, bool]] = []

    def keep(*args: Any, **kwargs: Any) -> erp_files.ErpFile:
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        row = kept(*args, **kwargs)
        seen.append((on_loop, threading.current_thread() is threading.main_thread()))
        return row

    monkeypatch.setattr(erp_files, "keep", keep)
    _serve(files)
    out = _make(_owner_turn(roster))
    assert "Made erp:" in out
    assert seen == [(False, False)]
    # In that thread it still takes the store's one threading lock, as its
    # sweep, its deletions and its room check do: they wait for each other.
    assert isinstance(erp_files._lock, type(threading.Lock()))
    assert len(erp_files.list_files(roster.principal)) == 1


def test_a_teammate_makes_their_own_file_and_nobody_else_sees_it(
    files: FakeErpnext, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(files)
    _make(_teammate_turn(roster, monkeypatch))
    assert files.claims()["sub"] == TEAM
    (row,) = erp_files.list_files(roster.teammate)
    assert erp_files.list_files(roster.principal) == []
    assert erp_files.get_file(roster.principal, row.id) is None
    assert not erp_files.delete_file(roster.principal, row.id)
    assert erp_files.get_file(roster.teammate, row.id) == row


def test_a_file_in_several_chunks_is_joined_in_order(
    files: FakeErpnext, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(erpnext_caller, "EXPORT_CHUNK_BYTES", 16)
    data = _serve(files)
    _make(_owner_turn(roster))
    (row,) = erp_files.list_files(roster.principal)
    assert erp_files.data_path(row).read_bytes() == data
    assert [c[1].get("chunk") for c in files.calls[1:]] == list(range(-(-len(data) // 16)))


@pytest.mark.parametrize("spoil", ["chunk", "file", "base64", "header"])
def test_a_digest_or_shape_that_doesnt_hold_keeps_nothing(
    files: FakeErpnext, roster: SimpleNamespace, store: Path, spoil: str,
) -> None:
    data = _csv()
    manifest = _manifest(data)
    (chunk,) = _chunks(data)
    found = json.loads(chunk)
    if spoil == "chunk":
        found["chunk_sha256"] = "0" * 64
    elif spoil == "file":
        manifest["sha256"] = "0" * 64
    elif spoil == "base64":
        found["data"] = "not base64!"
    else:
        other = b"x,y\r\n" + data[len(b"name,posting_date,customer,base_net_total\r\n"):]
        other = other.ljust(len(data), b" ")
        manifest["sha256"] = hashlib.sha256(other).hexdigest()
        found = json.loads(_chunks(other)[0])
    files.replies.extend([json.dumps(manifest), json.dumps(found)])
    assert "couldn't be made" in _error(_make(_owner_turn(roster)))
    assert erp_files.list_files(roster.principal) == []
    assert not store.exists() or not any(store.iterdir())


def test_an_expired_staging_starts_again_once_then_refuses(files: FakeErpnext, roster: SimpleNamespace) -> None:
    gone = _refused(erp_file_tools.REFUSAL_WORDS["unknown_export"].format(export_id=EXPORT_ID))
    data = _csv()
    files.replies.extend([json.dumps(_manifest(data)), gone])
    _serve(files, data)
    _make(_owner_turn(roster))
    assert len(erp_files.list_files(roster.principal)) == 1
    assert [c[1].get("chunk", "start") for c in files.calls] == ["start", 0, "start", 0]
    files.calls.clear()
    files.replies.extend([json.dumps(_manifest(data)), gone, json.dumps(_manifest(data)), gone])
    assert "expired" in _error(_make(_owner_turn(roster)))
    assert len(files.calls) == 4 and len(erp_files.list_files(roster.principal)) == 1


def test_the_erps_refusal_comes_back_in_this_tools_words(files: FakeErpnext, roster: SimpleNamespace) -> None:
    files.replies.append(_refused(erp_file_tools.REFUSAL_WORDS["no_export_right"].format(doctype="Sales Invoice")))
    said = _error(_make(_owner_turn(roster)))
    assert "Role Permission Manager" in said and "Sales Invoice" in said
    assert erp_files.list_files(roster.principal) == [] and len(files.calls) == 1


def test_past_the_cap_nothing_reaches_the_erp(files: FakeErpnext, roster: SimpleNamespace) -> None:
    for _ in range(erp_files.MAX_FILES_PER_PERSON):
        _keep(roster.principal)
    assert "Documents page" in _error(_make(_owner_turn(roster)))
    assert files.calls == []


# --------------------------------------------------------------------------- #
# The marker, the gateway and mint
# --------------------------------------------------------------------------- #


def _gateway(session: Session, calls: list[dict[str, Any]], marker: Any = contextlib.nullcontext) -> list[str]:
    gateway = mcp_gateway.get_active_gateway()
    assert gateway is not None

    async def go() -> list[str]:
        with set_session(session), marker():
            return [await gateway.call_tool(dict(c)) for c in calls]

    return asyncio.run(go())


def test_the_model_never_reaches_export_rows(files: FakeErpnext, roster: SimpleNamespace) -> None:
    start = {"name": EXPORT_TOOL, "arguments": ARGS}
    chunk = {"name": EXPORT_TOOL, "arguments": {"export_id": EXPORT_ID, "chunk": 0}}
    for marker in (contextlib.nullcontext, erpnext_caller.brief_run, erpnext_caller.answer_check_run):
        for out in _gateway(_owner_turn(roster), [start, chunk], marker):
            assert "error" in json.loads(out)
    assert files.calls == []


def test_export_rows_is_hidden_from_tool_search(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit._erpnext_pins import pin_listing

    listing = "".join(f"## {name}\n**Description:** {name}\n\n" for name in ("erpnext__run_report", EXPORT_TOOL))
    pin_listing(monkeypatch, listing)
    kept = mcp_gateway._drop_blocked_tools(listing)
    assert "erpnext__run_report" in kept and EXPORT_TOOL not in kept
    assert EXPORT_TOOL in cs.ERPNEXT_DISCOVERY_QUERIES


def test_the_marker_lets_through_its_start_and_its_own_chunks_only(
    files: FakeErpnext, roster: SimpleNamespace,
) -> None:
    session = _owner_turn(roster)
    principal = _person(roster.principal)
    gateway = mcp_gateway.get_active_gateway()
    assert gateway is not None
    data = _csv()

    async def go() -> list[str]:
        out = []
        with set_session(session), erpnext_caller.export_run(ARGS, principal) as run:
            call = gateway.call_tool
            out.append(await call({"name": "erpnext__run_report", "arguments": {"report_name": "x"}}))
            out.append(await call({"name": EXPORT_TOOL, "arguments": {**ARGS, "order_by": "name"}}))
            out.append(await call({"name": EXPORT_TOOL, "arguments": {"export_id": EXPORT_ID, "chunk": 0}}))
            files.replies.append(json.dumps(_manifest(data)))
            out.append(await call({"name": EXPORT_TOOL, "arguments": dict(ARGS)}))
            out.append(await call({"name": EXPORT_TOOL, "arguments": {"export_id": EXPORT_ID, "chunk": 0}}))
            assert run.slots.bind(EXPORT_ID, 1)
            assert not run.slots.bind(EXPORT_ID, 1)
            out.append(await call({"name": EXPORT_TOOL, "arguments": {"export_id": "B" * 22, "chunk": 0}}))
            out.append(await call({"name": EXPORT_TOOL, "arguments": {"export_id": EXPORT_ID, "chunk": 1}}))
            files.replies.extend(_chunks(data))
            out.append(await call({"name": EXPORT_TOOL, "arguments": {"export_id": EXPORT_ID, "chunk": 0}}))
            out.append(await call({"name": EXPORT_TOOL, "arguments": {"export_id": EXPORT_ID, "chunk": 0}}))
            files.replies.append(json.dumps(_manifest(data)))
            out.append(await call({"name": EXPORT_TOOL, "arguments": dict(ARGS)}))
            out.append(await call({"name": EXPORT_TOOL, "arguments": dict(ARGS)}))
        return out

    out = asyncio.run(go())
    ok = [i for i, o in enumerate(out) if "error" not in json.loads(o)]
    # The start, its chunk once, and the start again: nothing else.
    assert ok == [3, 7, 9]
    assert [c[1].get("chunk", "start") for c in files.calls] == ["start", 0, "start"]


def test_chunks_pass_untouched(files: FakeErpnext, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    noted: list[str] = []
    monkeypatch.setattr("openexecutive.orchestrator.answer_check.note_erpnext_result",
                        lambda *a, **k: noted.append("check"))
    monkeypatch.setattr("openexecutive.integrations.erpnext_panel.note_erpnext_call",
                        lambda *a, **k: noted.append("panel"))
    session = _owner_turn(roster)
    reply = json.dumps({**_manifest(_csv()), "notes": ["this ERPNext user cannot read Project 'X'"]})
    files.replies.append(reply)

    async def go() -> str:
        with set_session(session), erpnext_caller.export_run(ARGS, _person(roster.principal)):
            return await mcp_gateway.get_active_gateway().call_tool(  # type: ignore[union-attr]
                {"name": EXPORT_TOOL, "arguments": dict(ARGS)},
            )

    assert asyncio.run(go()) == reply
    assert noted == [] and session.read_erpnext is True


def test_the_marker_refuses_no_turn_another_marker_a_script_and_a_workflow(
    files: FakeErpnext, roster: SimpleNamespace,
) -> None:
    principal = _person(roster.principal)
    with pytest.raises(erpnext_caller.ExportRefused, match="export-no-turn"), erpnext_caller.export_run(ARGS, principal):
        pass
    for marker, code in (
        (erpnext_caller.brief_run, "export-with-other-marker"), (erpnext_caller.script_calls, "export-route"),
        (erpnext_caller.workflow_calls, "export-route"),
    ):
        with pytest.raises(erpnext_caller.ExportRefused, match=code), set_session(_owner_turn(roster)), marker(), \
                erpnext_caller.export_run(ARGS, principal):
            pass
    with pytest.raises(erpnext_caller.ExportRefused, match="export-arguments"), set_session(_owner_turn(roster)), \
            erpnext_caller.export_run({**ARGS, "group_by": "customer"}, principal):
        pass
    # Another marker refuses beside it, too.
    with set_session(_owner_turn(roster)), erpnext_caller.export_run(ARGS, principal):
        assert erpnext_caller.other_marker_bound()
        with pytest.raises(erpnext_caller.RecordCheckRefused),                 erpnext_caller.record_check_as({}, principal, caller=Caller("open")):
            pass


def test_the_marker_is_the_speakers_own(
    files: FakeErpnext, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    teammate = _person(roster.teammate)
    with pytest.raises(erpnext_caller.ExportRefused, match="export-not-the-speaker"), \
            set_session(_owner_turn(roster)), erpnext_caller.export_run(ARGS, teammate):
        pass
    monkeypatch.setenv("ERPNEXT_FILES", "principal")
    with pytest.raises(erpnext_caller.ExportRefused, match="export-principal-only"), \
            set_session(_teammate_turn(roster, monkeypatch)), erpnext_caller.export_run(ARGS, teammate):
        pass


def test_a_person_archived_mid_export_is_refused_at_the_next_call(
    files: FakeErpnext, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _teammate_turn(roster, monkeypatch)

    async def go() -> str:
        with set_session(session), erpnext_caller.export_run(ARGS, _person(roster.teammate)):
            people_store.archive_person(roster.teammate)
            return await mcp_gateway.get_active_gateway().call_tool(  # type: ignore[union-attr]
                {"name": EXPORT_TOOL, "arguments": dict(ARGS)},
            )

    assert "error" in json.loads(asyncio.run(go()))
    assert files.calls == []


def test_mint_refuses_the_export_purpose_without_its_marker(files: FakeErpnext, roster: SimpleNamespace) -> None:
    with set_session(_owner_turn(roster)), pytest.raises(ValueError, match="outside its own marker"):
        erpnext_caller.mint(VECTOR_PRIVATE_KEY, ErpnextCaller("user", OWNER), tool="export_rows", arguments=ARGS,
                            purpose=PURPOSE_EXPORT)


@pytest.mark.parametrize("tool", ["run_report", "list_records", "draft_todo", "party_activity", "read_attachment"])
def test_mint_refuses_the_export_purpose_on_every_other_tool(
    files: FakeErpnext, roster: SimpleNamespace, tool: str,
) -> None:
    with set_session(_owner_turn(roster)), erpnext_caller.export_run(ARGS, _person(roster.principal)), \
            pytest.raises(ValueError, match="export purpose"):
        erpnext_caller.mint(VECTOR_PRIVATE_KEY, ErpnextCaller("user", OWNER), tool=tool, arguments=ARGS,
                            purpose=PURPOSE_EXPORT)


@pytest.mark.parametrize("purpose", [None, erpnext_caller.PURPOSE_DRAFT, erpnext_caller.PURPOSE_EVIDENCE])
def test_mint_refuses_export_rows_under_any_other_purpose(
    files: FakeErpnext, roster: SimpleNamespace, purpose: str | None,
) -> None:
    with set_session(_owner_turn(roster)), erpnext_caller.export_run(ARGS, _person(roster.principal)), \
            pytest.raises(ValueError):
        erpnext_caller.mint(VECTOR_PRIVATE_KEY, ErpnextCaller("user", OWNER), tool="export_rows", arguments=ARGS,
                            purpose=purpose)


def test_mint_refuses_every_caller_but_a_user(files: FakeErpnext, roster: SimpleNamespace) -> None:
    for caller in (ErpnextCaller("service"), ErpnextCaller("watch", job="collections"),
                   ErpnextCaller("supplier", supplier="S")):
        with set_session(_owner_turn(roster)), erpnext_caller.export_run(ARGS, _person(roster.principal)), \
                pytest.raises(ValueError):
            erpnext_caller.mint(VECTOR_PRIVATE_KEY, caller, tool="export_rows", arguments=ARGS, purpose=PURPOSE_EXPORT)


def test_mint_refuses_the_marker_for_someone_else_other_arguments_or_a_chunk_not_let_through(
    files: FakeErpnext, roster: SimpleNamespace,
) -> None:
    def sign(caller: ErpnextCaller, arguments: dict[str, Any]) -> str:
        return erpnext_caller.mint(VECTOR_PRIVATE_KEY, caller, tool="export_rows", arguments=arguments,
                                   purpose=PURPOSE_EXPORT)

    with set_session(_owner_turn(roster)), erpnext_caller.export_run(ARGS, _person(roster.principal)) as run:
        with pytest.raises(ValueError, match="outside its own marker"):
            sign(ErpnextCaller("user", TEAM), ARGS)
        with pytest.raises(ValueError, match="outside its own marker"):
            sign(ErpnextCaller("user", OWNER), {**ARGS, "order_by": "name"})
        assert run.slots.take_start() and run.slots.bind(EXPORT_ID, 2)
        with pytest.raises(ValueError, match="outside its own marker"):
            sign(ErpnextCaller("user", OWNER), {"export_id": EXPORT_ID, "chunk": 0})
        assert run.slots.take_chunk(EXPORT_ID, 0)
        assert _claims(sign(ErpnextCaller("user", OWNER), {"export_id": EXPORT_ID, "chunk": 0}))["purpose"] == "export"
        assert _claims(sign(ErpnextCaller("user", OWNER), ARGS))["purpose"] == "export"


def test_mint_reads_the_switch_and_the_turn_again(
    files: FakeErpnext, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _owner_turn(roster)
    with set_session(session), erpnext_caller.export_run(ARGS, _person(roster.principal)):
        monkeypatch.setenv("ERPNEXT_FILES", "off")
        with pytest.raises(ValueError, match="off on this install"):
            erpnext_caller.mint(VECTOR_PRIVATE_KEY, ErpnextCaller("user", OWNER), tool="export_rows", arguments=ARGS,
                                purpose=PURPOSE_EXPORT)
        monkeypatch.setenv("ERPNEXT_FILES", "all")
        session.shared_chat = True
        with pytest.raises(ValueError, match="export purpose"):
            erpnext_caller.mint(VECTOR_PRIVATE_KEY, ErpnextCaller("user", OWNER), tool="export_rows", arguments=ARGS,
                                purpose=PURPOSE_EXPORT)


# --------------------------------------------------------------------------- #
# Beside an approval limit's marker (integrations.erpnext_rules)
# --------------------------------------------------------------------------- #


@pytest.fixture
def rule_check_args(files: FakeErpnext, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Approval limits on as well, their pin pair landed: rule_check's arguments."""
    from .test_erpnext_rules import CHECK_ARGS

    monkeypatch.setenv("ERPNEXT_APPROVAL_RULES", "true")
    monkeypatch.setattr(erpnext_tool_pin, "TOOL_DIGESTS", {
        **erpnext_tool_pin.TOOL_DIGESTS, "rule_check": "c" * 64, "propose_rule": "d" * 64,
    })
    return dict(CHECK_ARGS)


@contextlib.contextmanager
def _rule_marker_too(args: dict[str, Any], person: Any) -> Iterator[None]:
    """An approval limit's check marker set beside whatever is bound (its own
    setter refuses that, so the test sets it as a leak would)."""
    call = erpnext_caller.RuleCall(
        erpnext_caller.RULE_CHECK_TOOL, erpnext_caller.arguments_digest(args), ErpnextCaller("user", OWNER),
        int(person.id), True,
    )
    token = erpnext_caller._rule_call.set(call)
    try:
        yield
    finally:
        erpnext_caller._rule_call.reset(token)


@contextlib.contextmanager
def _export_marker_too(person: Any) -> Iterator[None]:
    """A person's export marker set beside whatever is bound, as a leak would."""
    run = erpnext_caller.ExportRun(erpnext_caller.arguments_digest(ARGS), ErpnextCaller("user", OWNER), int(person.id))
    token = erpnext_caller._export_run.set(run)
    try:
        yield
    finally:
        erpnext_caller._export_run.reset(token)


def test_neither_marker_is_set_beside_the_other(
    files: FakeErpnext, roster: SimpleNamespace, rule_check_args: dict[str, Any],
) -> None:
    principal = _person(roster.principal)
    with pytest.raises(erpnext_caller.ExportRefused, match="export-with-other-marker"), \
            set_session(_owner_turn(roster)), erpnext_caller.rule_check_run(rule_check_args, principal), \
            erpnext_caller.export_run(ARGS, principal):
        pass
    with pytest.raises(erpnext_caller.RuleCallRefused, match="rule-with-other-marker"), \
            set_session(_owner_turn(roster)), erpnext_caller.export_run(ARGS, principal), \
            erpnext_caller.rule_check_run(rule_check_args, principal):
        pass


def test_under_the_export_marker_a_rule_marker_beside_it_refuses_both_purposes(
    files: FakeErpnext, roster: SimpleNamespace, rule_check_args: dict[str, Any],
) -> None:
    principal = _person(roster.principal)
    user = ErpnextCaller("user", OWNER)
    with set_session(_owner_turn(roster)), erpnext_caller.export_run(ARGS, principal):
        assert erpnext_caller.bound_besides_rule_call()
        # Alone, the export's start signs.
        assert _claims(erpnext_caller.mint(VECTOR_PRIVATE_KEY, user, tool="export_rows", arguments=ARGS,
                                           purpose=PURPOSE_EXPORT))["purpose"] == PURPOSE_EXPORT
        with _rule_marker_too(rule_check_args, principal):
            assert erpnext_caller.bound_besides_export()
            with pytest.raises(ValueError, match="export purpose"):
                erpnext_caller.mint(VECTOR_PRIVATE_KEY, user, tool="export_rows", arguments=ARGS,
                                    purpose=PURPOSE_EXPORT)
            with pytest.raises(ValueError, match="rule purpose"):
                erpnext_caller.mint(VECTOR_PRIVATE_KEY, user, tool="rule_check", arguments=rule_check_args,
                                    purpose=erpnext_caller.PURPOSE_RULE)


def test_under_the_rule_marker_an_export_marker_beside_it_refuses_both_purposes(
    files: FakeErpnext, roster: SimpleNamespace, rule_check_args: dict[str, Any],
) -> None:
    principal = _person(roster.principal)
    user = ErpnextCaller("user", OWNER)
    with set_session(_owner_turn(roster)), erpnext_caller.rule_check_run(rule_check_args, principal):
        assert erpnext_caller.bound_besides_export()
        with _export_marker_too(principal):
            assert erpnext_caller.bound_besides_rule_call()
            with pytest.raises(ValueError, match="rule purpose"):
                erpnext_caller.mint(VECTOR_PRIVATE_KEY, user, tool="rule_check", arguments=rule_check_args,
                                    purpose=erpnext_caller.PURPOSE_RULE)
            with pytest.raises(ValueError, match="export purpose"):
                erpnext_caller.mint(VECTOR_PRIVATE_KEY, user, tool="export_rows", arguments=ARGS,
                                    purpose=PURPOSE_EXPORT)
        # Alone again, the check signs.
        claims = _claims(erpnext_caller.mint(VECTOR_PRIVATE_KEY, user, tool="rule_check", arguments=rule_check_args,
                                             purpose=erpnext_caller.PURPOSE_RULE))
        assert claims["purpose"] == erpnext_caller.PURPOSE_RULE


def test_the_gateway_refuses_each_markers_call_beside_the_other(
    files: FakeErpnext, roster: SimpleNamespace, rule_check_args: dict[str, Any],
) -> None:
    principal = _person(roster.principal)
    gateway = mcp_gateway.get_active_gateway()
    assert gateway is not None
    files.replies.extend([json.dumps(_manifest(_csv()))] * 4)

    async def go() -> list[str]:
        out = []
        call = gateway.call_tool
        with set_session(_owner_turn(roster)), erpnext_caller.export_run(ARGS, principal), \
                _rule_marker_too(rule_check_args, principal):
            out.append(await call({"name": EXPORT_TOOL, "arguments": dict(ARGS)}))
            out.append(await call({"name": erpnext_caller.RULE_CHECK_TOOL, "arguments": dict(rule_check_args)}))
        with set_session(_owner_turn(roster)), erpnext_caller.rule_check_run(rule_check_args, principal), \
                _export_marker_too(principal):
            out.append(await call({"name": erpnext_caller.RULE_CHECK_TOOL, "arguments": dict(rule_check_args)}))
            out.append(await call({"name": EXPORT_TOOL, "arguments": dict(ARGS)}))
        return out

    assert all("error" in json.loads(o) for o in asyncio.run(go()))
    assert files.calls == []


# --------------------------------------------------------------------------- #
# What it leaves behind
# --------------------------------------------------------------------------- #


def test_logs_and_audit_rows_carry_codes_never_cells(
    files: FakeErpnext, roster: SimpleNamespace, caplog: pytest.LogCaptureFixture,
    audit_rows: list[tuple[str, dict[str, Any]]],
) -> None:
    caplog.set_level(logging.DEBUG)
    _serve(files)
    _make(_owner_turn(roster))
    (row,) = erp_files.list_files(roster.principal)
    files.replies.append(_refused(erp_file_tools.REFUSAL_WORDS["daily"]))
    _make(_owner_turn(roster))
    erp_files.delete_file(roster.principal, row.id)
    written = json.dumps(audit_rows) + "\n".join(r.getMessage() for r in caplog.records)
    for cell in (*CELLS, "Example Company", "2025-12-01"):
        assert cell not in written
    assert {e for e, _ in audit_rows} >= {"erp_file_made", "erp_file_refused", "erp_file_deleted"}
    for event, details in audit_rows:
        if event.startswith("erp_file_"):
            assert details["_to"] == roster.principal


# --------------------------------------------------------------------------- #
# The eval's stand-in
# --------------------------------------------------------------------------- #


def test_an_evals_stand_in_offers_it_keeps_nothing_and_signs_nothing(
    erp: FakeErpnext, roster: SimpleNamespace, store: Path,
) -> None:
    from openexecutive.evals.erp_file_stub import files_check, scenario_files

    case = scenario_files({"erp_files": {"expect_file": True, "exports": [
        {"doctype": "Sales Invoice", "rows": 12, "company": "Example Company", "columns": FIELDS},
    ]}})
    assert case is not None
    session = _owner_turn(roster)
    # The switch is off and the pin pair hasn't landed: only the binding offers it.
    assert not erp_file_tools.offered(session)
    token = erp_file_tools.eval_files.set(case)
    try:
        assert erp_file_tools.offered(session)
        out = _make(session)
        assert "Made erp:" in out and "12 rows" in out
        # It never opens the marker, so nothing could be signed under it.
        with pytest.raises(erpnext_caller.ExportRefused, match="export-off"), set_session(session), \
                erpnext_caller.export_run(ARGS, _person(roster.principal)):
            pass
    finally:
        erp_file_tools.eval_files.reset(token)
    assert files_check(case) == {"files_made": 1, "jobs": 0, "ok": True}
    assert erp_files.count() == 0 and not store.exists()
    assert erp.calls == []
    # Panel and demo turns stay refused under the binding too.
    token = erp_file_tools.eval_files.set(case)
    try:
        assert not erp_file_tools.offered(Session(origin_channel="erpnext", erpnext_panel_email=OWNER))
        assert not erp_file_tools.offered(Session(from_web_chat=True, caller_person_id=roster.principal,
                                                  demo_caller=True))
    finally:
        erp_file_tools.eval_files.reset(token)
