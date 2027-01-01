"""An answer draws on a synced source only while that source's sync is on.

Turning Notion, Drive, OneDrive or Confluence sync off keeps what was synced in
its collection, but ``retrieve()`` neither queries nor quotes it until the sync
is on again, and ``read_document`` doesn't open its files. Only the matching ``purge-*`` command deletes it.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openexecutive.knowledge import retriever
from openexecutive.knowledge.store import ChromaDBStore

SWITCHES = {
    ChromaDBStore.NOTION_COLLECTION: "NOTION_SYNC_ENABLED",
    ChromaDBStore.DRIVE_COLLECTION: "DRIVE_SYNC_ENABLED",
    ChromaDBStore.ONEDRIVE_COLLECTION: "ONEDRIVE_SYNC_ENABLED",
    ChromaDBStore.CONFLUENCE_COLLECTION: "CONFLUENCE_SYNC_ENABLED",
}
# What each sync needs beside its switch. Set throughout, so only the switch differs.
PARTNERS = {
    "NOTION_API_KEY": "secret-test",  # gitleaks:allow
    "DRIVE_SYNC_SERVICE_ACCOUNT_FILE": "/nonexistent/key.json",
    "DRIVE_SYNC_FOLDER_IDS": "folder1",
    "ONEDRIVE_SYNC_FOLDERS": "b!drive1/01ITEM",
    "CONFLUENCE_URL": "https://wiki.example.com",
    "CONFLUENCE_PERSONAL_TOKEN": "token-test",  # gitleaks:allow
    "CONFLUENCE_SYNC_SPACE_KEYS": "ENG",
}


class _Store:
    """One close match in every collection, naming it. Query only: a write or a
    delete would raise."""

    def __init__(self) -> None:
        self.queried: list[str] = []

    def query(self, query_text: str, collection: str, **_: Any) -> list[dict[str, Any]]:
        self.queried.append(collection)
        return [{"text": f"text from {collection}", "metadata": {"filename": f"{collection}.md"}, "distance": 0.1}]


@pytest.fixture(autouse=True)
def _every_sync_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retriever, "_emit_retrieval_audit", lambda **kw: None)
    for name, value in {**PARTNERS, **dict.fromkeys(SWITCHES.values(), "true")}.items():
        monkeypatch.setenv(name, value)


def _retrieve(store: _Store | None) -> tuple[str, list[str]]:
    named: list[str] = []
    out = retriever.retrieve(
        "what is the plan for the renewal",
        store=store,  # type: ignore[arg-type]
        review_store=SimpleNamespace(  # type: ignore[arg-type]
            get_withheld_keys=lambda _ct: set(),
            get_withheld_source_ids=lambda: set(),
            get_priority_map=lambda _ct: {},
            list_annotations=lambda domains=None, active_only=True: [],
        ),
        record_source=lambda kind, title, url=None: named.append(kind),
    )
    return out, named


@pytest.mark.parametrize(("collection", "switch"), SWITCHES.items())
def test_a_source_is_quoted_only_while_its_sync_is_on(
    collection: str, switch: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    others = set(SWITCHES) - {collection}
    before, named_before = _retrieve(_Store())
    assert all(f"text from {c}" in before for c in SWITCHES)

    monkeypatch.setenv(switch, "false")
    store = _Store()
    out, named = _retrieve(store)
    assert f"text from {collection}" not in out
    assert collection not in store.queried
    # Nor is it listed under the answer, and only that one source is gone.
    assert len(named) == len(named_before) - 1
    assert all(f"text from {c}" in out for c in others)
    assert f"text from {ChromaDBStore.COMPANY_COLLECTION}" in out

    monkeypatch.setenv(switch, "true")
    assert _retrieve(_Store())[0] == before


def test_an_evals_own_documents_are_read_whatever_this_install_syncs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for switch in SWITCHES.values():
        monkeypatch.setenv(switch, "false")
    token = retriever.store_override.set(_Store())  # type: ignore[arg-type]
    try:
        out, _ = _retrieve(None)
    finally:
        retriever.store_override.reset(token)
    assert all(f"text from {c}" in out for c in SWITCHES)


@pytest.mark.parametrize("folder", ["notion", "drive", "onedrive", "confluence"])
async def test_a_synced_file_is_opened_by_path_only_while_its_sync_is_on(
    folder: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openexecutive.orchestrator.document_tools import handle_read_document

    monkeypatch.setenv("COMPANY_PROFILE_PATH", str(tmp_path / "profile.yaml"))
    docs = tmp_path / "docs"
    synced = docs / folder / "page.md"
    synced.parent.mkdir(parents=True)
    synced.write_text("The renewal is in May.", encoding="utf-8")
    (docs / "plan.md").write_text("The plan is ready.", encoding="utf-8")
    assert "renewal is in May" in await handle_read_document({"path": str(synced)})

    switch = f"{folder.upper()}_SYNC_ENABLED"
    monkeypatch.setenv(switch, "false")
    # The same answer as for no such file, and however the path is written.
    roundabout = docs / folder / ".." / folder / "page.md"
    for path in (synced, roundabout):
        out = await handle_read_document({"path": str(path)})
        assert "file not found" in out
        assert "renewal" not in out
    assert "plan is ready" in await handle_read_document({"path": str(docs / "plan.md")})

    monkeypatch.setenv(switch, "true")
    assert "renewal is in May" in await handle_read_document({"path": str(synced)})
