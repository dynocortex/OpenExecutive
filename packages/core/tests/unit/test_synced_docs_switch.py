"""A synced document is listed and served only while its source's sync is on.

Turning Drive, OneDrive or Notion sync off keeps what was synced on disk
(turning it back on finds it again), but meanwhile GET /documents/<source>
lists no file (its last run and error still show) and
GET /documents/<source>/<id> answers 404, as it does for an id it never synced.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.api.routes import documents

SOURCES = [
    (
        "drive",
        "openexecutive.knowledge.drive_sync.list_synced_files",
        "openexecutive.knowledge.drive_sync.read_synced_file",
        {
            "DRIVE_SYNC_ENABLED": "true",
            "DRIVE_SYNC_SERVICE_ACCOUNT_FILE": "/nonexistent/key.json",
            "DRIVE_SYNC_FOLDER_IDS": "folder1",
        },
    ),
    (
        "onedrive",
        "openexecutive.knowledge.onedrive_sync.list_synced_files",
        "openexecutive.knowledge.onedrive_sync.read_synced_file",
        {"ONEDRIVE_SYNC_ENABLED": "true", "ONEDRIVE_SYNC_FOLDERS": "b!drive1/01ITEM"},
    ),
    (
        "notion",
        "openexecutive.knowledge.notion_sync.list_synced_pages",
        "openexecutive.knowledge.notion_sync.read_synced_page",
        {"NOTION_SYNC_ENABLED": "true", "NOTION_API_KEY": "secret-test"},  # gitleaks:allow
    ),
]


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(documents.router)
    return TestClient(app)


@pytest.mark.parametrize(("source", "lister", "reader", "on"), SOURCES)
def test_a_synced_document_is_listed_and_served_only_while_its_sync_is_on(
    source: str,
    lister: str,
    reader: str,
    on: dict[str, str],
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[str] = []
    monkeypatch.setattr(
        lister,
        lambda: {"files": [{"id": "doc-1", "name": "Plan"}], "last_run": "then", "last_error": None},
    )

    def fake(doc_id: str) -> dict[str, str]:
        read.append(doc_id)
        return {"id": doc_id, "name": "Plan", "content": "the plan"}

    monkeypatch.setattr(reader, fake)
    # Off: every partner setting stays, so only the switch differs.
    for name, value in on.items():
        monkeypatch.setenv(name, value)
    switch = next(iter(on))
    monkeypatch.setenv(switch, "false")
    listing = client.get(f"/documents/{source}").json()
    assert listing["files"] == [] and listing["last_run"] == "then"
    assert client.get(f"/documents/{source}/doc-1").status_code == 404
    assert read == []
    monkeypatch.setenv(switch, "true")
    assert client.get(f"/documents/{source}").json()["files"] == [{"id": "doc-1", "name": "Plan"}]
    answer = client.get(f"/documents/{source}/doc-1")
    assert answer.status_code == 200, answer.text
    assert answer.json()["content"] == "the plan" and read == ["doc-1"]
