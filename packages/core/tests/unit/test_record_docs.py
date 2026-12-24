# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""Company documents tagged to an ERP record (knowledge/record_docs.py,
knowledge/record_check.py, the documents routes, documents_about): who may
tag, the check as the reader (erpnext_caller.record_check_as and the
gateway's check), the moves between collections, every path that reaches
company/docs, the routes' checks, the cache and the lookup."""
from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.api.caller import HOST_SURFACE, Caller
from openexecutive.knowledge import loader, record_check, record_docs
from openexecutive.knowledge.store import ChromaDBStore
from openexecutive.orchestrator import erpnext_caller, mcp_gateway, record_doc_tools
from openexecutive.orchestrator.erpnext_caller import ASSERTION_ARG, RecordCheckRefused
from openexecutive.orchestrator.schedule_tools import set_session
from openexecutive.orchestrator.session import Session
from openexecutive.people import registry as people_registry
from openexecutive.people import store as people_store

from .test_delegation_tools import OWNER, TEAM, db, fresh_turn_state  # noqa: F401
from .test_erpnext_drafts import FakeErpnext, erp, extension, roster  # noqa: F401

COMPANY = record_docs.COMPANY_COLLECTION
RECORDS = record_docs.RECORD_COLLECTION
METRO = "Metro Transit Works"
DOC = "metro-supply-agreement.md"
TEXT = "Metro Transit Works supply agreement. Net 45 payment terms, rebate of 2 percent above 10,000 units."


# --------------------------------------------------------------------------- #
# A store with Chroma's exact-match semantics, no embeddings
# --------------------------------------------------------------------------- #


def _match(md: dict[str, Any], where: dict[str, Any] | None) -> bool:
    if not where:
        return True
    if "$and" in where:
        return all(_match(md, w) for w in where["$and"])
    for key, rule in where.items():
        value = md.get(key)
        if isinstance(rule, dict):
            if "$in" in rule and value not in rule["$in"]:
                return False
            if "$gte" in rule and not (isinstance(value, int) and value >= rule["$gte"]):
                return False
        elif value != rule:
            return False
    return True


class Store:
    RECORD_COLLECTION = RECORDS
    COMPANY_COLLECTION = COMPANY

    def __init__(self) -> None:
        self.cols: dict[str, dict[str, tuple[str, dict[str, Any]]]] = {}
        self.queried: list[str] = []

    def add_documents(self, texts: list[str], metadatas: list[dict[str, Any]], ids: list[str], collection: str) -> None:
        col = self.cols.setdefault(collection, {})
        for cid, text, md in zip(ids, texts, metadatas, strict=True):
            col[cid] = (text, dict(md))

    def iter_chunk_metadata(self, collection: str, where: dict[str, Any] | None = None) -> list[tuple[str, dict[str, Any]]]:
        return [(cid, dict(md)) for cid, (_t, md) in self.cols.get(collection, {}).items() if _match(md, where)]

    def get_documents_by_ids(self, collection: str, ids: list[str]) -> list[tuple[str, str, dict[str, Any]]]:
        col = self.cols.get(collection, {})
        return [(cid, col[cid][0], dict(col[cid][1])) for cid in ids if cid in col]

    def delete_by_ids(self, collection: str, ids: list[str]) -> int:
        col = self.cols.get(collection, {})
        for cid in ids:
            col.pop(cid, None)
        return len(ids)

    def delete_documents(self, collection: str, where: dict[str, Any]) -> None:
        col = self.cols.get(collection, {})
        for cid in [c for c, (_t, md) in col.items() if _match(md, where)]:
            col.pop(cid)

    def query(self, query_text: str, collection: str, domain_filter: list[str] | None = None,
              n_results: int = 5, where: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.queried.append(collection)
        rows = [
            {"text": t, "metadata": dict(md), "distance": 0.0}
            for _c, (t, md) in self.cols.get(collection, {}).items() if _match(md, where)
            and (not domain_filter or md.get("domain") in domain_filter)
        ]
        return rows[:n_results]

    def delete_record_docs(self) -> None:
        self.cols.pop(RECORDS, None)

    def delete_company_docs(self) -> None:
        self.cols.pop(COMPANY, None)

    def names(self, collection: str) -> set[str]:
        return {str(md.get("filename")) for _t, md in self.cols.get(collection, {}).values()}

    def __getattr__(self, name: str) -> Any:
        # The other sources' wipes (a slot's restore calls them): nothing to do.
        if name.startswith("delete_"):
            return lambda *a, **k: None
        raise AttributeError(name)


def _factory(store: Store) -> type:
    """``ChromaDBStore`` as code builds it: its collection names, and every
    instance the one test store."""
    consts = {k: getattr(ChromaDBStore, k) for k in dir(ChromaDBStore) if k.endswith("_COLLECTION")}
    return type("FakeChroma", (), {**consts, "__new__": lambda cls, *a, **k: store})


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, Any]]]:
    rows: list[tuple[str, str, dict[str, Any]]] = []
    monkeypatch.setattr("openexecutive.audit.log_event", lambda event, summary, **kw: rows.append((event, summary, kw)))
    return rows


@pytest.fixture
def on(erp: FakeErpnext, roster: SimpleNamespace, audited: list[Any], tmp_path: Path,
       monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Tags on, per-person access, ERPNext connected, local login (the
    principal's requests verified as theirs), and an empty company."""
    monkeypatch.setenv("ERPNEXT_RECORD_TAGS", "true")
    monkeypatch.setenv("OE_LOCAL_LOGIN", "1")
    monkeypatch.delenv("OE_PUBLIC_DEPLOYMENT", raising=False)
    company = tmp_path / "company"
    (company / "docs").mkdir(parents=True)
    monkeypatch.setenv("COMPANY_PROFILE_PATH", str(company / "profile.yaml"))
    monkeypatch.setenv("VECTOR_STORE_PATH", str(tmp_path / "chroma"))
    record_check.clear_cache()
    store = Store()
    monkeypatch.setattr("openexecutive.knowledge.store.ChromaDBStore", _factory(store))
    roster.erp, roster.audited, roster.store, roster.docs = erp, audited, store, company / "docs"
    roster.owner = people_store.get_person(roster.principal)
    roster.mate = people_store.get_person(roster.teammate)
    yield roster
    record_check.clear_cache()


def _rows(*names: str) -> str:
    return json.dumps({"rows": [{"name": n} for n in names]})


def _add(on: SimpleNamespace, name: str = DOC, text: str = TEXT, *, uploaded_by: int | None = None) -> Path:
    path = on.docs / name
    path.write_text(text, encoding="utf-8")
    asyncio.run(record_docs.index_document(path, on.store, domain="sales"))
    record_docs.note_upload(name, uploaded_by, new=True)
    return path


def _tag(on: SimpleNamespace, name: str = DOC, doctype: str = "Customer", record: str = METRO) -> None:
    asyncio.run(record_docs.set_tag(on.store, record_docs.new_tag(name, doctype, record, company="", by=on.principal)))


# --------------------------------------------------------------------------- #
# The store and the moves
# --------------------------------------------------------------------------- #


def test_chroma_where_on_two_keys_and_a_domain(tmp_path: Path) -> None:
    store = ChromaDBStore(persist_directory=str(tmp_path / "chroma"))
    store.add_documents(
        texts=["Metro contract terms", "Bolt contract terms", "Metro price list"],
        metadatas=[
            {"domain": "sales", "filename": "a.md", "erp_doctype": "Customer", "erp_name": METRO},
            {"domain": "sales", "filename": "b.md", "erp_doctype": "Supplier", "erp_name": "Bolt"},
            {"domain": "finance", "filename": "c.md", "erp_doctype": "Customer", "erp_name": METRO},
        ],
        ids=["1", "2", "3"],
        collection=RECORDS,
    )
    where = {"$and": [{"erp_doctype": "Customer"}, {"erp_name": METRO}]}
    found = store.query("contract", collection=RECORDS, n_results=5, where=where)
    assert sorted(r["metadata"]["filename"] for r in found) == ["a.md", "c.md"]
    only_sales = store.query("contract", collection=RECORDS, domain_filter=["sales"], n_results=5, where=where)
    assert [r["metadata"]["filename"] for r in only_sales] == ["a.md"]


def test_tagging_moves_the_chunks_out_of_the_company_collection_and_untagging_back(on: SimpleNamespace) -> None:
    _add(on)
    assert on.store.names(COMPANY) == {DOC}
    _tag(on)
    assert DOC not in on.store.names(COMPANY) and on.store.names(RECORDS) == {DOC}
    md = next(iter(on.store.cols[RECORDS].values()))[1]
    assert (md["erp_doctype"], md["erp_name"], md["domain"]) == ("Customer", METRO, "sales")
    asyncio.run(record_docs.remove_tag(on.store, DOC))
    assert on.store.names(COMPANY) == {DOC} and not on.store.names(RECORDS)
    md = next(iter(on.store.cols[COMPANY].values()))[1]
    assert "erp_name" not in md and md["domain"] == "sales"
    row = record_docs.get_row(DOC)
    assert row is not None and row.tag is None


def test_the_boot_reconcile_and_a_slot_restore_keep_a_tagged_document_out_of_the_general_search(
    on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add(on)
    _add(on, "plain.md", "Nothing about any record.")
    _tag(on)
    # A restart wipes the vector store: both are re-indexed from disk.
    on.store.cols.clear()
    asyncio.run(loader.reconcile_company_docs(on.store, on.docs))
    assert on.store.names(COMPANY) == {"plain.md"}
    asyncio.run(record_docs.reconcile(on.store, on.docs))
    assert on.store.names(RECORDS) == {DOC}
    # A tag whose move a crash cut short: its chunks back in the company's.
    asyncio.run(loader.ingest_file(path=on.docs / DOC, store=on.store, collection=COMPANY, source_name=DOC))
    asyncio.run(record_docs.reconcile(on.store, on.docs))
    assert on.store.names(COMPANY) == {"plain.md"} and on.store.names(RECORDS) == {DOC}
    # The tags can't be read: the reconcile indexes nothing.
    on.store.cols.clear()
    monkeypatch.setattr(record_docs, "tagged_names", lambda **k: (_ for _ in ()).throw(sqlite3.Error("locked")))
    assert asyncio.run(loader.reconcile_company_docs(on.store, on.docs)) == (0, 0)
    assert not on.store.names(COMPANY)


def test_a_slot_restore_indexes_a_tagged_document_into_its_own_collection(
    on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openexecutive.clients import slots
    from openexecutive.config import get_settings

    _add(on)
    _add(on, "plain.md", "Nothing about any record.")
    _tag(on)
    on.store.cols.clear()
    monkeypatch.setattr("openexecutive.knowledge.skills_repo.list_skills", lambda: [])
    monkeypatch.setattr("openexecutive.knowledge.skills_index.sync_builtin_skill_index", lambda store: None)
    asyncio.run(slots._rebuild_vector_state(get_settings(), None))
    assert on.store.names(COMPANY) == {"plain.md"} and on.store.names(RECORDS) == {DOC}


def test_the_index_never_opens_a_document_whose_tags_cant_be_read(
    on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (on.docs / DOC).write_text(TEXT, encoding="utf-8")
    monkeypatch.setattr(record_docs, "get_row", lambda *a, **k: (_ for _ in ()).throw(sqlite3.Error("locked")))
    assert asyncio.run(record_docs.index_document(on.docs / DOC, on.store)) == 0
    assert not on.store.names(COMPANY)


def test_standing_rules_and_the_answer_cards_never_name_a_tagged_document(on: SimpleNamespace) -> None:
    from openexecutive.delegation import answers
    from openexecutive.knowledge import standing_rules

    _add(on, "rule.md", "---\nalways: true\n---\nAlways say hello.")
    _add(on)
    assert {n for n, _ in standing_rules.standing_rules(on.docs)} == {"rule.md"}
    _tag(on, "rule.md")
    _tag(on)
    assert standing_rules.standing_rules(on.docs) == []
    assert DOC not in answers._company_doc_names() and "rule.md" not in answers._company_doc_names()


def test_save_file_never_replaces_a_tagged_document(on: SimpleNamespace) -> None:
    from openexecutive.orchestrator import file_tools

    _add(on)
    _tag(on)
    saved = asyncio.run(file_tools._documents(SimpleNamespace(data=b"other words"), DOC))
    assert saved["name"] != DOC
    assert (on.docs / DOC).read_text(encoding="utf-8") == TEXT
    # A name the tags still hold, with no file on disk, is never reused either.
    (on.docs / DOC).unlink()
    assert asyncio.run(file_tools._documents(SimpleNamespace(data=b"x"), DOC))["name"] != DOC


# --------------------------------------------------------------------------- #
# The marker and the gateway's check
# --------------------------------------------------------------------------- #

CHECK = record_check.check_arguments("Customer", [METRO])
PRINCIPAL_CALLER = Caller("open", OWNER)


def test_the_check_arguments_are_built_in_code_and_nothing_else_fits() -> None:
    assert record_check.arguments_fit(CHECK)
    assert record_check.arguments_fit(record_check.search_arguments("Sales Order", "SO-00"))
    so = record_check.check_arguments("Sales Order", ["SO-1"])
    assert so["fields"] == ["name", "company"] and so["filters"]["docstatus"] == ["in", [0, 1, 2]]
    for bad in (
        {**CHECK, "fields": ["name", "credit_limit"]},
        {**CHECK, "limit": 500},
        {**CHECK, "doctype": "Employee"},
        record_check.check_arguments("Customer", [f"C{i}" for i in range(21)]),
        {**CHECK, "filters": {"name": ["like", "%"]}},
        {**CHECK, "filters": {"name": ["in", [METRO]], "customer_group": "All"}},
        record_check.search_arguments("Customer", "a%b"),
    ):
        assert not record_check.arguments_fit(bad), bad


def _marked(person: Any, caller: Any = PRINCIPAL_CALLER, args: dict[str, Any] | None = None) -> Any:
    return erpnext_caller.record_check_as(args or CHECK, person, caller=caller)


def test_the_marker_refuses_a_turn_another_marker_bad_arguments_and_the_switch_off(
    on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with set_session(Session(from_web_chat=True, caller_person_id=on.principal)), \
            pytest.raises(RecordCheckRefused, match="record-check-in-turn"), _marked(on.owner):
        pass
    with erpnext_caller.draft_check_as({}, OWNER), \
            pytest.raises(RecordCheckRefused, match="record-check-with-other-marker"), _marked(on.owner):
        pass
    with pytest.raises(RecordCheckRefused, match="record-check-arguments"), \
            _marked(on.owner, args={**CHECK, "fields": ["name", "credit_limit"]}):
        pass
    with pytest.raises(RecordCheckRefused, match="record-check-arguments"), \
            _marked(on.owner, args={**CHECK, ASSERTION_ARG: "v1.x.y"}):
        pass
    monkeypatch.setenv("ERPNEXT_CALLER_PRIVATE_KEY", "")
    with pytest.raises(RecordCheckRefused, match="record-check-needs-keys"), _marked(on.owner):
        pass
    monkeypatch.setenv("ERPNEXT_RECORD_TAGS", "false")
    with pytest.raises(RecordCheckRefused, match="record-check-off"), _marked(on.owner):
        pass


def test_the_marker_is_the_person_verified_as_themselves(on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    # Local login with signing off: the open mode passes any address, so a
    # teammate is never verified by it, nor by the operator acting for them.
    for caller in (Caller("open", TEAM), Caller("operator", TEAM), Caller("user", TEAM, HOST_SURFACE)):
        with pytest.raises(RecordCheckRefused, match="record-check-not-verified"), _marked(on.mate, caller):
            pass
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    with _marked(on.mate, Caller("user", TEAM)):
        assert erpnext_caller.record_check() is not None
    for caller in (Caller("user", OWNER), Caller("operator", TEAM), Caller("user", TEAM, HOST_SURFACE)):
        with pytest.raises(RecordCheckRefused, match="record-check-not-verified"), _marked(on.mate, caller):
            pass
    # A demo person never.
    with people_store._get_conn() as conn:
        conn.execute("UPDATE people SET directory_demo = 1 WHERE id = ?", (on.teammate,))
    people_registry.invalidate()
    with pytest.raises(RecordCheckRefused, match="person-read-demo"), \
            _marked(people_store.get_person(on.teammate), Caller("user", TEAM)):
        pass


def test_under_the_marker_only_its_one_read_goes_through_once_as_the_person(on: SimpleNamespace) -> None:
    gateway = mcp_gateway.get_active_gateway()
    assert gateway is not None

    async def go(*calls: tuple[str, dict[str, Any]]) -> list[str]:
        out = []
        with _marked(on.owner):
            for tool, args in calls:
                out.append(await gateway.call_tool({"name": tool, "arguments": args}))
        return out

    refused = asyncio.run(go(
        ("erpnext__list_records", {**CHECK, "limit": 21}),
        ("erpnext__get_record", {"doctype": "Customer", "name": METRO}),
        ("erpnext__draft_check", {"doctype": "ToDo", "fields": {}}),
        ("google_workspace__search_drive_files", {"query": "x"}),
    ))
    assert all("error" in json.loads(r) for r in refused) and on.erp.calls == []
    on.erp.replies.extend([_rows(METRO), _rows(METRO)])
    first, second = asyncio.run(go(("erpnext__list_records", CHECK), ("erpnext__list_records", CHECK)))
    assert json.loads(first)["rows"] == [{"name": METRO}] and "error" in json.loads(second)
    assert len(on.erp.calls) == 1
    claims = on.erp.claims(0)
    assert (claims["kind"], claims["sub"]) == ("user", OWNER)


def test_other_markers_refuse_beside_a_record_check(on: SimpleNamespace) -> None:
    with _marked(on.owner):
        assert erpnext_caller.other_marker_bound() and erpnext_caller.any_marker_bound()
        assert erpnext_caller.bound_besides_promise_read()
        assert not erpnext_caller.bound_besides_record_check()
        with pytest.raises(erpnext_caller.WatchRefused, match="home-read-with-other-marker"), \
                erpnext_caller.proposed_rules_as({}, on.owner):
            pass
        with pytest.raises(erpnext_caller.WatchRefused, match="person-read-with-other-marker"), \
                erpnext_caller.party_brief_as({"party_type": "Customer", "party": METRO}, on.owner,
                                              tool=erpnext_caller.PARTY_BRIEF_TOOL, caller=PRINCIPAL_CALLER):
            pass
        with pytest.raises(erpnext_caller.PromiseReadRefused, match="promise-read-with-other-marker"), \
                erpnext_caller.promise_check_as({"doctype": "Sales Invoice", "name": "X"}, on.owner,
                                                tool="erpnext__get_record", caller=PRINCIPAL_CALLER):
            pass
        with pytest.raises(ValueError, match="record check"), erpnext_caller.draft_check_as({}, OWNER):
            pass
        with pytest.raises(RecordCheckRefused, match="record-check-with-other-marker"), _marked(on.owner):
            pass
    assert erpnext_caller.record_check() is None


def test_a_record_check_and_a_party_domains_evidence_or_promise_read_refuse_beside_each_other(
    on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Main's party-domains read and attachment-evidence turn (#365, #384)
    beside a record check, both ways. An evidence read needs a turn, which a
    record check never runs under, so that side is asserted by construction:
    every turn condition an evidence read lives in refuses the record check."""
    monkeypatch.setenv("ERPNEXT_ATTACHMENT_READS", "true")
    monkeypatch.setenv("ERPNEXT_PROMISES", "principal")
    monkeypatch.setattr("openexecutive.people.party_links.covers", lambda _p: True)
    monkeypatch.setattr(erpnext_caller, "caller_for", lambda _s: erpnext_caller.ErpnextCaller("user", OWNER))
    monkeypatch.setattr("openexecutive.memory.history_chat.private_chat", lambda _s: True)
    domains = {"party_type": "Customer", "start": 0}
    read = {"doctype": "Delivery Note", "name": "MAT-DN-2026-00001", "file": "abc123def4"}
    turn = _principal_turn(on)
    assert erpnext_caller.evidence_turn(turn)
    setting = erpnext_caller.signing_setting()

    # Beside a record check: no party-domains read, no promise check, no
    # evidence turn and no evidence signature.
    with _marked(on.owner):
        with pytest.raises(erpnext_caller.WatchRefused, match="home-read-with-other-marker"), \
                erpnext_caller.party_domains_as(domains, on.owner):
            pass
        with pytest.raises(erpnext_caller.PromiseReadRefused, match="promise-read-with-other-marker"), \
                erpnext_caller.promise_check_as({"doctype": "Sales Invoice", "name": "X"}, on.owner,
                                                tool="erpnext__get_record", caller=PRINCIPAL_CALLER):
            pass
        assert not erpnext_caller.evidence_turn(turn)
        with pytest.raises(ValueError, match="code marker"):
            erpnext_caller.mint(setting, erpnext_caller.ErpnextCaller("user", OWNER), tool="read_attachment",
                                arguments=read, purpose=erpnext_caller.PURPOSE_EVIDENCE)
        assert not record_doc_tools.offered(turn)

    # And a record check beside each of them.
    with erpnext_caller.party_domains_as(domains, on.owner):
        assert erpnext_caller.home_read() is not None
        with pytest.raises(RecordCheckRefused, match="record-check-with-other-marker"), _marked(on.owner):
            pass
    with erpnext_caller.promise_check_as({"doctype": "Sales Invoice", "name": "X"}, on.owner,
                                         tool="erpnext__get_record", caller=PRINCIPAL_CALLER):
        assert erpnext_caller.promise_read() is not None
        with pytest.raises(RecordCheckRefused, match="record-check-with-other-marker"), _marked(on.owner):
            pass
    # Every place an evidence read can happen: a person's own turn, a
    # route's turn (which also refuses the evidence purpose) and a script's.
    for where in (
        lambda: set_session(turn),
        erpnext_caller.script_calls,
        *((lambda k=k: erpnext_caller.route_turn(k))  # type: ignore[misc]
          for k in (erpnext_caller.ROUTE_PANEL, erpnext_caller.ROUTE_HOST, erpnext_caller.ROUTE_AI_APP)),
    ):
        with where(), pytest.raises(RecordCheckRefused, match="record-check-in-turn"), _marked(on.owner):
            pass
    with erpnext_caller.route_turn(erpnext_caller.ROUTE_PANEL):
        assert not record_doc_tools.offered(turn)
    assert erpnext_caller.record_check() is None and erpnext_caller.home_read() is None


def test_a_refused_check_writes_only_the_gateways_row(on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = mcp_gateway.get_active_gateway()
    assert gateway is not None

    async def go() -> str:
        with _marked(on.owner):
            # The switch goes off after the marker was set: the gateway checks again.
            monkeypatch.setenv("ERPNEXT_RECORD_TAGS", "false")
            return await gateway.call_tool({"name": "erpnext__list_records", "arguments": CHECK})

    assert "error" in json.loads(asyncio.run(go()))
    assert on.erp.calls == []
    assert [e for e, _s, _k in on.audited] == ["integration_outbound_blocked"]
    assert on.audited[0][2]["details"]["address"] == "<record-check-off>"


# --------------------------------------------------------------------------- #
# The routes
# --------------------------------------------------------------------------- #


@pytest.fixture
def client(on: SimpleNamespace) -> TestClient:
    from openexecutive.api.routes import documents as route

    app = FastAPI()

    @app.middleware("http")
    async def signed(request: Any, call_next: Any) -> Any:
        raw = request.headers.get("x-test-caller")
        if raw:
            kind, email, surface = (raw.split("|") + ["", ""])[:3]
            request.state.caller = Caller(kind, email, surface)  # type: ignore[arg-type]
        return await call_next(request)

    app.state.store = on.store
    app.include_router(route.router)
    return TestClient(app)


def _as(kind: str, email: str = "", surface: str = "") -> dict[str, str]:
    return {"x-test-caller": f"{kind}|{email}|{surface}"}


ME = _as("open")
MATE = _as("user", TEAM)


def _listed(client: TestClient, headers: dict[str, str]) -> list[str]:
    got = client.get("/documents", headers=headers)
    assert got.status_code == 200, got.text
    return [d["filename"] for d in got.json()["documents"]]


def test_listing_opening_deleting_and_uploading_over_a_tagged_document_need_its_record(
    on: SimpleNamespace, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    _add(on)
    _add(on, "plain.md", "Nothing about any record.")
    _tag(on)
    # The principal reads Metro; the teammate doesn't (the ERP leaves it out).
    on.erp.replies.append(_rows(METRO))
    body = client.get("/documents", headers=_as("operator")).json()
    tagged = next(d for d in body["documents"] if d["filename"] == DOC)
    assert tagged["record"]["name"] == METRO and tagged["may_tag"] is True
    on.erp.replies.append(_rows())
    assert _listed(client, MATE) == ["plain.md"]
    claims = on.erp.claims(-1)
    assert (claims["kind"], claims["sub"]) == ("user", TEAM)
    # Opening, deleting and uploading over it: the same 404 as no such document.
    calls = len(on.erp.calls)
    missing = client.get("/documents/nothing.md", headers=MATE)
    for got in (
        client.get(f"/documents/{DOC}", headers=MATE),
        client.delete(f"/documents/{DOC}", headers=MATE),
    ):
        assert (got.status_code, got.json()) == (missing.status_code, missing.json())
    upload = client.post("/documents", headers=MATE, files={"file": (DOC, b"replaced", "text/markdown")})
    assert upload.status_code == 403 and "Rename" in upload.json()["detail"]
    assert (on.docs / DOC).read_text(encoding="utf-8") == TEXT
    # Cached: the teammate's answer was kept, so none of those asked the ERP again.
    assert len(on.erp.calls) == calls
    # The principal opens it, from the cache too.
    opened = client.get(f"/documents/{DOC}", headers=_as("operator"))
    assert opened.status_code == 200 and "Net 45" in opened.json()["content"]


def test_nobody_unverified_sees_a_tagged_document_and_the_erp_is_never_asked(
    on: SimpleNamespace, client: TestClient,
) -> None:
    _add(on)
    _tag(on)
    # Local login, signing off: a teammate's email is the request's word only.
    assert _listed(client, {"x-caller-email": TEAM}) == []
    # A host origin's page, a cross-site GET, and a service: never checked.
    assert _listed(client, _as("open", OWNER, HOST_SURFACE)) == []
    assert _listed(client, {**ME, "sec-fetch-site": "cross-site"}) == []
    assert _listed(client, _as("service")) == []
    assert on.erp.calls == []


def test_with_the_switch_off_tagged_documents_stay_hidden_and_the_principal_releases_them(
    on: SimpleNamespace, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add(on)
    _tag(on)
    monkeypatch.setenv("ERPNEXT_RECORD_TAGS", "false")
    body = client.get("/documents", headers=ME).json()
    assert body["documents"] == [] and body["record_tags"]["hidden"] == 1
    assert client.post(f"/documents/{DOC}/record", headers=ME, json={"doctype": "Customer", "name": METRO}).status_code == 409
    assert client.post("/documents/records/release", headers=MATE).status_code == 403
    assert client.post("/documents/records/release", headers=ME).json() == {"released": 1}
    assert _listed(client, ME) == [DOC] and on.store.names(COMPANY) == {DOC}
    assert on.erp.calls == []


def test_who_may_tag_the_uploader_and_the_principal(
    on: SimpleNamespace, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    _add(on, uploaded_by=on.teammate)
    _add(on, "owners.md", "The owner's notes.", uploaded_by=on.principal)
    _add(on, "old.md", "From before uploaders were kept.")
    tag = {"doctype": "Customer", "name": METRO}
    # The teammate tags their own upload, once the ERP says they read Metro.
    on.erp.replies.append(_rows(METRO))
    got = client.post(f"/documents/{DOC}/record", headers=MATE, json=tag)
    assert got.status_code == 200 and got.json()["record"]["name"] == METRO
    assert on.store.names(RECORDS) == {DOC}
    # Not someone else's, nor one with no uploader.
    for name in ("owners.md", "old.md"):
        assert client.post(f"/documents/{name}/record", headers=MATE, json=tag).status_code == 403
    # The operator acting for the teammate, and the teammate on an unsigned request, may not.
    assert client.post(f"/documents/{DOC}/record", headers=_as("operator", TEAM), json=tag).status_code == 403
    assert client.delete(f"/documents/{DOC}/record", headers={"x-caller-email": TEAM}).status_code == 403
    # The principal may tag anyone's, an old one's included; a record they can't read is a 404.
    on.erp.replies.append(_rows())
    assert client.post("/documents/old.md/record", headers=_as("operator"), json=tag).status_code == 404
    record_check.clear_cache()
    on.erp.replies.append(_rows(METRO))
    assert client.post("/documents/old.md/record", headers=_as("operator"), json=tag).status_code == 200
    # Untagging: the teammate their own (asked again: the cache was cleared).
    on.erp.replies.append(_rows(METRO))
    assert client.delete(f"/documents/{DOC}/record", headers=MATE).status_code == 200
    assert DOC in on.store.names(COMPANY)
    events = [(e, k["details"].get("doctype"), k["private_to_person"]) for e, _s, k in on.audited]
    assert ("record_tag_set", "Customer", on.teammate) in events
    assert ("record_tag_removed", "Customer", on.teammate) in events
    assert all(METRO not in json.dumps(k["details"]) for _e, _s, k in on.audited)


def test_a_demo_person_may_not_tag(on: SimpleNamespace, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    _add(on, uploaded_by=on.teammate)
    with people_store._get_conn() as conn:
        conn.execute("UPDATE people SET directory_demo = 1 WHERE id = ?", (on.teammate,))
    people_registry.invalidate()
    tag = {"doctype": "Customer", "name": METRO}
    assert client.post(f"/documents/{DOC}/record", headers=MATE, json=tag).status_code == 403
    assert client.post("/documents/records/search", headers=MATE, json={"doctype": "Customer", "text": "Met"}).status_code == 403
    assert on.erp.calls == []


def test_the_record_search_and_tagging_on_upload(on: SimpleNamespace, client: TestClient) -> None:
    on.erp.replies.append(_rows(METRO, "Metro Bus Lines"))
    got = client.post("/documents/records/search", headers=ME, json={"doctype": "Customer", "text": "Metro"})
    assert got.json() == {"records": [{"name": METRO}, {"name": "Metro Bus Lines"}]}
    assert on.erp.calls[-1][1]["filters"] == {"name": ["like", "Metro%"]}
    # Wildcards typed are never sent.
    assert client.post("/documents/records/search", headers=ME, json={"doctype": "Customer", "text": "%"}).json() == {
        "records": []
    }
    assert client.post("/documents/records/search", headers=ME, json={"doctype": "Employee", "text": "a"}).status_code == 400
    on.erp.replies.append(_rows(METRO))
    up = client.post(
        "/documents", headers=ME, files={"file": (DOC, TEXT.encode(), "text/markdown")},
        data={"erp_doctype": "Customer", "erp_name": METRO},
    )
    assert up.status_code == 200, up.text
    assert on.store.names(RECORDS) == {DOC} and DOC not in on.store.names(COMPANY)
    row = record_docs.get_row(DOC)
    assert row is not None and row.tag is not None and row.uploaded_by == on.principal


def test_a_tagged_upload_raises_no_alert(on: SimpleNamespace, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    scheduled: list[Any] = []
    monkeypatch.setattr("openexecutive.alerts.pipeline.schedule_evaluation", scheduled.append)
    client.post("/documents", headers=ME, files={"file": ("plain.md", b"hello", "text/markdown")})
    assert len(scheduled) == 1
    on.erp.replies.append(_rows(METRO))
    client.post("/documents", headers=ME, files={"file": (DOC, TEXT.encode(), "text/markdown")},
                data={"erp_doctype": "Customer", "erp_name": METRO})
    assert len(scheduled) == 1


# --------------------------------------------------------------------------- #
# By name in a turn: read_document, a Python job
# --------------------------------------------------------------------------- #


def _principal_turn(on: SimpleNamespace) -> Session:
    return Session(from_web_chat=True, caller_person_id=on.principal)


def test_read_document_and_a_python_job_refuse_a_tagged_document_to_someone_who_cant_read_its_record(
    on: SimpleNamespace,
) -> None:
    from openexecutive.orchestrator import document_tools
    from openexecutive.workflows import python_job

    _add(on)
    _tag(on)

    async def read() -> str:
        with set_session(_principal_turn(on)):
            return await document_tools.handle_read_document({"filename": DOC})

    async def job() -> Any:
        with set_session(_principal_turn(on)):
            return await python_job._gather_files({"knowledge_files": [DOC]})

    on.erp.replies.append(_rows())
    assert json.loads(asyncio.run(read())) == {"error": "file not found"}
    assert "no Knowledge file named" in str(asyncio.run(job()))
    record_check.clear_cache()
    on.erp.replies.append(_rows(METRO))
    assert "Net 45" in asyncio.run(read())
    files = asyncio.run(job())
    assert isinstance(files, tuple) and DOC in files[0]
    # No turn (a workflow's run), or a turn of the panel: never.
    record_check.clear_cache()
    assert "no Knowledge file named" in str(asyncio.run(python_job._gather_files({"knowledge_files": [DOC]})))


# --------------------------------------------------------------------------- #
# documents_about
# --------------------------------------------------------------------------- #


def _about(session: Session | None, **tool_input: Any) -> str:
    async def go() -> str:
        with set_session(session):
            return await record_doc_tools.handle_documents_about(tool_input)

    return asyncio.run(go())


def test_documents_about_reads_as_the_asker_and_answers_an_unreadable_record_as_an_empty_one(
    on: SimpleNamespace,
) -> None:
    _add(on)
    _tag(on)
    on.erp.replies.append(_rows(METRO))
    found = _about(_principal_turn(on), doctype="Customer", name=METRO, query="payment terms")
    assert "Net 45" in found and f"[{DOC}, tagged " in found and 'source="erpnext"' in found
    claims = on.erp.claims(-1)
    assert (claims["kind"], claims["sub"]) == ("user", OWNER)
    record_check.clear_cache()
    on.erp.replies.append(_rows())
    hidden = _about(_principal_turn(on), doctype="Customer", name=METRO)
    on.erp.replies.append(_rows())
    empty = _about(_principal_turn(on), doctype="Customer", name="Nobody Ltd")
    assert "Net 45" not in hidden
    assert hidden.replace(METRO, "X") == empty.replace("Nobody Ltd", "X")
    rows = [k for e, _s, k in on.audited if e == "record_documents_read"]
    assert rows[0]["details"]["files"] == [DOC] and rows[0]["private_to_person"] == on.principal
    assert all(METRO not in json.dumps(k["details"]) for k in rows)


def test_documents_about_caps(on: SimpleNamespace) -> None:
    for i in range(7):
        _add(on, f"doc{i}.md", f"Passage {i}. " + "word " * 800)
        _tag(on, f"doc{i}.md")
    on.erp.replies.append(_rows(METRO))
    found = _about(_principal_turn(on), doctype="Customer", name=METRO)
    assert found.count(", tagged ") <= record_doc_tools.MAX_DOCUMENTS
    assert len(found) <= record_doc_tools.RESULT_CHARS + 400


def test_documents_about_is_offered_only_on_a_persons_own_private_turn(
    on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert record_doc_tools.offered(_principal_turn(on))
    for session in (
        Session(erpnext_panel_email=OWNER),
        Session(from_web_chat=True, caller_person_id=on.principal, from_host=True),
        Session(from_web_chat=True, caller_person_id=on.principal, demo_caller=True),
        Session(from_web_chat=True, caller_person_id=on.principal, from_mcp_client=True),
        Session(from_web_chat=True, caller_person_id=on.principal, shared_chat=True),
        Session(unattended=True),
        Session(email_from=OWNER, origin_channel="email"),
        Session(from_web_chat=True, caller_person_id=on.principal, replay=True),
        None,
    ):
        assert not record_doc_tools.offered(session), session
    # Nor under a code marker, nor with the switch off.
    with _marked(on.owner):
        assert not record_doc_tools.offered(_principal_turn(on))
    monkeypatch.setenv("ERPNEXT_RECORD_TAGS", "false")
    assert not record_doc_tools.offered(_principal_turn(on))
    assert "not available here" in _about(_principal_turn(on), doctype="Customer", name=METRO)
    assert on.erp.calls == []


def test_the_panel_and_unattended_passes_never_query_the_tagged_collection() -> None:
    """Only the tag code itself reads the records' collection: no retrieval,
    no specialist, the panel or a knowledge search names it."""
    root = Path(record_docs.__file__).resolve().parents[1]
    allowed = {
        "knowledge/store.py", "knowledge/record_docs.py", "knowledge/record_check.py",
        "orchestrator/record_doc_tools.py", "api/routes/documents.py",
    }
    readers = set()
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | {
            n.id for n in ast.walk(tree) if isinstance(n, ast.Name)
        }
        if "RECORD_COLLECTION" in names or "record_docs" in {
            c.value for c in ast.walk(tree) if isinstance(c, ast.Constant) and isinstance(c.value, str)
        }:
            readers.add(path.relative_to(root).as_posix())
    assert readers <= allowed, readers - allowed
    # And documents_about is never on the panel's list.
    from openexecutive.orchestrator.schedule_tools import ERPNEXT_PANEL_TOOLS

    assert record_doc_tools.DOCUMENTS_ABOUT not in ERPNEXT_PANEL_TOOLS


def test_a_contracts_or_partys_passages_count_as_outside_content() -> None:
    from openexecutive.orchestrator import outside_content

    assert outside_content.source_of("documents_about", {"doctype": "Contract", "name": "C"}) == outside_content.DOCUMENT
    assert outside_content.source_of("documents_about", {"doctype": "Supplier", "name": "S"}) == outside_content.DOCUMENT
    assert outside_content.source_of("documents_about", {"doctype": "Journal Entry", "name": "J"}) is None


# --------------------------------------------------------------------------- #
# Found in review: fail closed when the ERP can't answer, case, half moves
# --------------------------------------------------------------------------- #


def test_release_never_opens_a_document_whose_check_couldnt_be_made(
    on: SimpleNamespace, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add(on)
    _tag(on)
    monkeypatch.setattr(mcp_gateway, "_active_gateway", None)
    assert client.post("/documents/records/release", headers=ME).json() == {"released": 0}
    assert record_docs.get_row(DOC).tag is not None  # type: ignore[union-attr]
    assert on.store.names(RECORDS) == {DOC}


def test_another_spelling_of_a_tagged_name_is_the_tagged_document(on: SimpleNamespace) -> None:
    _add(on)
    _tag(on)
    row = record_docs.get_row(DOC.upper())
    assert row is not None and row.tag is not None and row.filename == DOC


def test_a_half_done_move_never_reaches_the_general_search(on: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    _add(on)
    _add(on, "plain.md", "Nothing about any record.")
    record_docs.save_tag_row(record_docs.new_tag(DOC, "Customer", METRO, company="", by=on.principal))
    hits = on.store.query("terms", COMPANY, n_results=10)
    assert {h["metadata"]["filename"] for h in hits} == {DOC, "plain.md"}
    assert [h["metadata"]["filename"] for h in record_docs.without_tagged(hits)] == ["plain.md"]
    monkeypatch.setattr(record_docs, "tagged_names", lambda **k: (_ for _ in ()).throw(sqlite3.Error("locked")))
    assert record_docs.without_tagged(hits) == []


def test_only_the_principal_links_a_standing_rule(
    on: SimpleNamespace, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    _add(on, "rule.md", "---\nalways: true\n---\nAlways say hello.", uploaded_by=on.teammate)
    tag = {"doctype": "Customer", "name": METRO}
    assert client.post("/documents/rule.md/record", headers=MATE, json=tag).status_code == 403
    assert on.erp.calls == []
    assert client.get("/documents/rule.md.", headers=MATE).status_code in (400, 404)


def test_a_standing_rule_no_turn_counts_still_links_only_for_the_principal(
    on: SimpleNamespace, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Too long for a turn to count, it still says it is a standing rule, and
    the check reads the file, as deleting and replacing it do."""
    from openexecutive.knowledge import standing_rules

    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    _add(on, "long.md", "---\nalways: true\n---\n" + "x" * (standing_rules.MAX_CHARS + 10), uploaded_by=on.teammate)
    assert "long.md" not in standing_rules.standing_names(on.docs)
    tag = {"doctype": "Customer", "name": METRO}
    assert client.post("/documents/long.md/record", headers=MATE, json=tag).status_code == 403
    assert on.erp.calls == []


def test_a_rule_that_lands_before_the_link_is_written_is_still_refused(
    on: SimpleNamespace, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner's upload can replace the file while the record is looked
    up: the check runs again under the document's lock."""
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    path = _add(on, "policy.md", "Plain notes.", uploaded_by=on.teammate)

    async def lookup(*_a: object) -> tuple[str, str, str]:
        path.write_text("---\nalways: true\n---\nAlways say hello.", encoding="utf-8")
        return ("Customer", METRO, "")

    monkeypatch.setattr("openexecutive.api.routes.documents._requested_tag", lookup)
    tag = {"doctype": "Customer", "name": METRO}
    assert client.post("/documents/policy.md/record", headers=MATE, json=tag).status_code == 403
    row = record_docs.get_row("policy.md")
    assert row is None or row.tag is None


def test_only_the_principal_unlinks_a_standing_rule(
    on: SimpleNamespace, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unlinking puts a standing rule back into every turn, so it is the
    owner's alone, as linking it is."""
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    _add(on, "rule.md", "---\nalways: true\n---\nAlways say hello.", uploaded_by=on.teammate)
    _tag(on, "rule.md")
    on.erp.replies.append(_rows(METRO))
    assert client.delete("/documents/rule.md/record", headers=MATE).status_code == 403
    row = record_docs.get_row("rule.md")
    assert row is not None and row.tag is not None


@pytest.mark.parametrize("found", [True, False])
def test_the_documents_read_row_is_never_left_open(monkeypatch: pytest.MonkeyPatch, found: bool) -> None:
    """The row names tagged files: the reader's own when they're found, and
    private all the same when they can't be."""
    from types import SimpleNamespace

    from openexecutive.orchestrator import record_doc_tools

    rows: list[dict] = []
    monkeypatch.setattr("openexecutive.audit.log_event", lambda *a, **k: rows.append(k))

    def lookup(_email: str) -> object:
        if not found:
            raise RuntimeError("people store unreadable")
        return SimpleNamespace(id=7)

    monkeypatch.setattr("openexecutive.people.store.find_person_by_email", lookup)
    record_doc_tools._audit("pat@co.example", "Customer", ["terms.md"])
    assert len(rows) == 1
    if found:
        assert rows[0]["private_to_person"] == 7 and rows[0]["private"] is False
    else:
        assert rows[0]["private_to_person"] is None and rows[0]["private"] is True



def test_a_document_is_deleted_only_by_its_uploader_or_the_owner_and_each_deletion_is_audited(
    on: SimpleNamespace, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    _add(on, uploaded_by=on.teammate)
    _add(on, "owners.md", "The owner's notes.", uploaded_by=on.principal)
    _add(on, "old.md", "From before uploaders were kept.")

    def may_delete(headers: dict[str, str]) -> dict[str, bool]:
        docs = client.get("/documents", headers=headers).json()["documents"]
        return {d["filename"]: d["may_delete"] for d in docs}

    # The list says so, so Delete is offered only where it works.
    assert may_delete(MATE) == {DOC: True, "owners.md": False, "old.md": False}
    assert may_delete(_as("operator")) == {DOC: True, "owners.md": True, "old.md": True}
    # Not someone else's, nor one with no uploader; not for the operator acting
    # for the teammate, nor the teammate on an unsigned request.
    for name, headers in (("owners.md", MATE), ("old.md", MATE), (DOC, _as("operator", TEAM)),
                          (DOC, {"x-caller-email": TEAM})):
        got = client.delete(f"/documents/{name}", headers=headers)
        assert got.status_code == 403 and "uploaded" in got.json()["detail"], (name, got.text)
    assert {"owners.md", "old.md", DOC} <= {p.name for p in on.docs.iterdir()}
    # The teammate deletes their own; the principal anyone's, an old one's included.
    assert client.delete(f"/documents/{DOC}", headers=MATE).status_code == 200
    for name in ("owners.md", "old.md"):
        assert client.delete(f"/documents/{name}", headers=_as("operator")).status_code == 200
    assert not any(p.name in {"owners.md", "old.md", DOC} for p in on.docs.iterdir())
    # The owner reads which document and who, in full.
    deleted = [(k["details"]["filename"], k["details"]["by"], k.get("principal_only"), k.get("private_to_person"))
               for e, _s, k in on.audited if e == "document_deleted"]
    assert deleted == [(DOC, on.teammate, True, None), ("owners.md", on.principal, True, None),
                       ("old.md", on.principal, True, None)]


def test_a_document_is_replaced_only_by_its_uploader_or_the_owner_and_each_replacement_is_audited(
    on: SimpleNamespace, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    _add(on, uploaded_by=on.teammate)
    _add(on, "owners.md", "The owner's notes.", uploaded_by=on.principal)
    _add(on, "old.md", "From before uploaders were kept.")
    for name in ("owners.md", "old.md"):
        got = client.post("/documents", headers=MATE, files={"file": (name, b"replaced", "text/markdown")})
        assert got.status_code == 403 and "Rename" in got.json()["detail"], got.text
        assert (on.docs / name).read_text(encoding="utf-8") != "replaced"
    assert client.post("/documents", headers=MATE, files={"file": (DOC, b"mine, v2", "text/markdown")}).status_code == 200
    assert client.post(
        "/documents", headers=_as("operator"), files={"file": ("old.md", b"owner's v2", "text/markdown")},
    ).status_code == 200
    replaced = [(k["details"]["filename"], k["details"]["by"], k.get("principal_only"))
                for e, _s, k in on.audited if e == "document_replaced"]
    assert replaced == [(DOC, on.teammate, True), ("old.md", on.principal, True)]
    # A new name is anyone's to add, and nothing is audited as replaced.
    assert client.post("/documents", headers=MATE, files={"file": ("new.md", b"new", "text/markdown")}).status_code == 200
    assert len([e for e, _s, _k in on.audited if e == "document_replaced"]) == 2
