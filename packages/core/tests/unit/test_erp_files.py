# ruff: noqa: F811 — pytest fixtures imported from other test modules share their names with the test parameters.
"""A person's own files of ERP rows: the store (orchestrator/erp_files.py),
its place, handles, caps, 7 days and sweep, its deletion when its owner
leaves or a client slot is switched, and the ``/erp-files`` routes
(api/routes/erp_files.py). The tool that makes them is
tests/unit/test_erp_file_tools.py."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openexecutive.api.caller import HOST_SURFACE, Caller
from openexecutive.orchestrator import erp_files
from openexecutive.people import store as people_store

from .test_delegation_tools import OWNER, TEAM, db, fresh_turn_state, roster  # noqa: F401


def _csv() -> bytes:
    return b"name,posting_date\r\nACC-SINV-2026-00042,2026-01-05\r\n"


def _now_iso(**shift: float) -> str:
    when = datetime.now(UTC) + timedelta(**shift)
    return when.astimezone(timezone(timedelta(hours=-5))).isoformat(timespec="seconds")


@pytest.fixture(autouse=True)
def audit_rows(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Every audit row written, kept here (and out of any shared database)."""
    rows: list[tuple[str, dict[str, Any]]] = []

    def log_event(event: str, summary: str, **kw: Any) -> None:
        rows.append((event, {**dict(kw.get("details") or {}), "_to": kw.get("private_to_person"),
                             "_private": kw.get("private")}))

    monkeypatch.setattr("openexecutive.audit.log_event", log_event)
    return rows


@pytest.fixture(autouse=True)
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The company folder in the test's own directory, and no sweep yet."""
    monkeypatch.setenv("COMPANY_PROFILE_PATH", str(tmp_path / "company" / "profile.yaml"))
    monkeypatch.setattr(erp_files, "_last_sweep", None)
    return tmp_path / "company" / "erp_files"


def _keep(owner: int, *, as_of: str | None = None, data: bytes | None = None, name: str = "f.csv") -> erp_files.ErpFile:
    payload = _csv() if data is None else data
    label = {"source": {"kind": "doctype", "name": "Sales Invoice"}, "rows": 1, "columns": []}
    return erp_files.keep(owner, erp_files._current_email(owner), name, label, payload,
                          hashlib.sha256(payload).hexdigest(), as_of or _now_iso())


# --------------------------------------------------------------------------- #
# The store
# --------------------------------------------------------------------------- #


def test_the_store_is_the_company_folders_erp_files(store: Path, tmp_path: Path) -> None:
    assert erp_files.ERP_FILES_DIR == "erp_files"
    assert erp_files.root() == tmp_path / "company" / "erp_files"


def test_a_handle_is_random_and_names_its_file_only(roster: SimpleNamespace, store: Path) -> None:
    a, b = _keep(roster.principal), _keep(roster.principal)
    assert a.handle.startswith("erp:") and len(a.id) == 32 and a.id != b.id
    assert erp_files.file_id_of(a.handle) == a.id
    for wrong in ("erp:../x", "file:" + a.id, "erp:" + a.id.upper(), a.id, None):
        assert erp_files.file_id_of(wrong) is None
    assert erp_files.get_file(roster.principal, "../" + a.id) is None
    assert erp_files.safe_name("../../etc/passwd", "x") == "etc-passwd.csv"
    assert erp_files.safe_name("", "sales-invoice") == "sales-invoice.csv"


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_the_store_is_readable_by_this_process_alone(roster: SimpleNamespace, store: Path) -> None:
    row = _keep(roster.principal)
    assert (store / row.id).stat().st_mode & 0o077 == 0
    assert erp_files.data_path(row).stat().st_mode & 0o077 == 0


def test_a_file_expires_seven_days_from_as_of_and_use_never_extends_it(roster: SimpleNamespace, store: Path) -> None:
    row = _keep(roster.principal, as_of=_now_iso(days=-6))
    ends = datetime.fromisoformat(row.expires_at.replace("Z", "+00:00"))
    assert abs((ends - datetime.now(UTC)) - timedelta(days=1)) < timedelta(minutes=1)
    for _ in range(3):
        assert erp_files.get_file(roster.principal, row.id) == row
    later = datetime.now(UTC) + timedelta(days=1, minutes=1)
    # Refused once expired, before any sweep deleted it.
    assert erp_files.get_file(roster.principal, row.id, now=later) is None
    assert erp_files.list_files(roster.principal, now=later) == []
    assert erp_files.data_path(row).exists()
    # A claimed as_of in the future never stretches it past now's.
    ahead = _keep(roster.principal, as_of=_now_iso(days=30))
    assert datetime.fromisoformat(ahead.expires_at.replace("Z", "+00:00")) <= datetime.now(UTC) + timedelta(days=7)
    with pytest.raises(erp_files.FileRefused, match="erp-file-as-of"):
        _keep(roster.principal, as_of=_now_iso(days=-8))
    with pytest.raises(erp_files.FileRefused, match="erp-file-as-of"):
        _keep(roster.principal, as_of="2026-12-02T09:14:07")


def test_the_caps(roster: SimpleNamespace, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for _ in range(erp_files.MAX_FILES_PER_PERSON):
        _keep(roster.principal)
    with pytest.raises(erp_files.FileRefused, match="erp-file-cap-count"):
        _keep(roster.principal)
    assert erp_files.room_refusal(roster.teammate) is None
    monkeypatch.setattr(erp_files, "MAX_BYTES_PER_PERSON", 300)
    assert erp_files.room_refusal(roster.teammate, 301) == "erp-file-cap-bytes"
    monkeypatch.setattr(erp_files, "MAX_BYTES_TOTAL", len(_csv()) * 11)
    assert erp_files.room_refusal(roster.teammate, 200) == "erp-file-cap-total"


def test_the_sweep(roster: SimpleNamespace, store: Path, audit_rows: list[tuple[str, dict[str, Any]]]) -> None:
    old = _keep(roster.principal, as_of=_now_iso(days=-6))
    kept = _keep(roster.principal)
    # A folder with no row here: one from a parked client slot.
    stray = store / ("a" * 32)
    stray.mkdir()
    (stray / "data.csv").write_bytes(_csv())
    (stray / "meta.json").write_text(json.dumps({"expires_at": "2000-01-01T00:00:00Z"}), encoding="utf-8")
    fresh = store / ("b" * 32)
    fresh.mkdir()
    later = datetime.now(UTC) + timedelta(days=1, minutes=1)
    counts = erp_files.sweep(later)
    assert counts["expired"] == 1 and counts["orphan"] == 2
    assert not (store / old.id).exists() and not stray.exists() and not fresh.exists()
    assert erp_files.get_file(roster.principal, kept.id) == kept
    # Within its grace, a folder being written is left alone.
    fresh.mkdir()
    assert erp_files.sweep()["orphan"] == 0 and fresh.exists()
    # Codes and handles only.
    deleted = [d for e, d in audit_rows if e == "erp_file_deleted"]
    assert deleted == [{"handle": old.handle, "code": "erp-file-expired", "_to": roster.principal, "_private": False}]


def test_the_sweep_runs_hourly(store: Path) -> None:
    now = datetime.now(UTC)
    erp_files.maybe_sweep(now)
    assert erp_files._last_sweep == now
    erp_files.maybe_sweep(now + timedelta(minutes=30))
    assert erp_files._last_sweep == now
    erp_files.maybe_sweep(now + timedelta(hours=1))
    assert erp_files._last_sweep == now + timedelta(hours=1)


def test_archiving_or_suspending_someone_deletes_their_files_at_once(roster: SimpleNamespace, store: Path) -> None:
    mine = _keep(roster.principal)
    theirs = _keep(roster.teammate)
    people_store.suspend_person(roster.teammate, by="principal")
    assert erp_files.list_files(roster.teammate) == [] and not (store / theirs.id).exists()
    people_store.restore_person(roster.teammate)
    again = _keep(roster.teammate)
    people_store.archive_person(roster.teammate)
    assert erp_files.count() == 1 and not (store / again.id).exists()
    assert erp_files.get_file(roster.principal, mine.id) == mine


def test_a_file_opens_only_under_the_email_it_was_made_as(
    roster: SimpleNamespace, store: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    theirs = _keep(roster.teammate)
    # The row's address moved to someone else (an edit, a reused row).
    people_store.update_person(roster.teammate, email="someone.else@co.example")
    assert erp_files.list_files(roster.teammate) == []
    assert erp_files.get_file(roster.teammate, theirs.id) is None
    assert not erp_files.delete_file(roster.teammate, theirs.id)
    assert client.get("/erp-files", headers=_as("user", "someone.else@co.example")).json()["files"] == []
    assert client.get(f"/erp-files/{theirs.id}/download",
                      headers=_as("user", "someone.else@co.example")).status_code == 404
    # The sweep deletes it; and no file is kept under an address not theirs.
    assert erp_files.sweep()["owner_gone"] == 1 and not (store / theirs.id).exists()
    with pytest.raises(erp_files.FileRefused, match="erp-file-owner"):
        erp_files.keep(roster.principal, TEAM, "f.csv", {}, _csv(), hashlib.sha256(_csv()).hexdigest(), _now_iso())


def test_a_person_who_left_while_their_export_ran_gets_no_file(
    roster: SimpleNamespace, store: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    from openexecutive.memory import episodic

    email = erp_files._current_email(roster.teammate)
    payload = _csv()
    # Archived (delete_for_person ran) between the export and keep.
    people_store.archive_person(roster.teammate)
    with pytest.raises(erp_files.FileRefused, match="erp-file-owner"):
        erp_files.keep(roster.teammate, email, "f.csv", {}, payload, hashlib.sha256(payload).hexdigest(), _now_iso())
    # Suspended while keep holds the lock, after its room check: the person is
    # read inside the lock, so it refuses too.
    real = erp_files._room_refusal

    def suspended_meanwhile(*args: Any) -> str | None:
        with sqlite3.connect(str(episodic.DB_PATH)) as conn:
            conn.execute("UPDATE people SET suspended = 1 WHERE id = ?", (roster.principal,))
        return real(*args)

    monkeypatch.setattr(erp_files, "_room_refusal", suspended_meanwhile)
    with pytest.raises(erp_files.FileRefused, match="erp-file-owner"):
        _keep(roster.principal)
    assert erp_files.count() == 0 and (not store.exists() or not any(store.iterdir()))


def _link(target: Path, link: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("this system can't make a symlink")


def test_a_store_folder_that_is_a_link_is_never_used_or_followed(
    roster: SimpleNamespace, store: Path, tmp_path: Path, audit_rows: list[tuple[str, dict[str, Any]]],
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep.txt").write_text("not ours", encoding="utf-8")
    store.parent.mkdir(parents=True, exist_ok=True)
    _link(elsewhere, store)
    with pytest.raises(erp_files.FileRefused, match="erp-file-unsafe-root"):
        _keep(roster.principal)
    erp_files.sweep()
    assert erp_files.delete_all("erp-file-operator-delete-all") == 0
    assert erp_files.root_is_link() and (elsewhere / "keep.txt").exists()
    assert [d.get("root") for e, d in audit_rows if e == "erp_file_deleted"] == ["erp-file-unsafe-root"]


def test_a_files_folder_that_is_a_link_is_never_followed(roster: SimpleNamespace, store: Path, tmp_path: Path) -> None:
    row = _keep(roster.principal)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "data.csv").write_bytes(b"not ours")
    import shutil

    shutil.rmtree(store / row.id)
    _link(elsewhere, store / row.id)
    assert erp_files.get_file(roster.principal, row.id) is None
    assert erp_files.sweep()["missing"] == 1
    assert not (store / row.id).exists() and (elsewhere / "data.csv").read_bytes() == b"not ours"
    stray = store / ("d" * 32)
    _link(elsewhere, stray)
    assert erp_files.sweep()["orphan"] == 1 and not stray.is_symlink() and (elsewhere / "data.csv").exists()


def test_the_route_reads_people_once(
    client: TestClient, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    row = _keep(roster.principal)

    def no_second_read(person_id: int) -> str:
        raise AssertionError("the store read People again")

    monkeypatch.setattr(erp_files, "_current_email", no_second_read)
    assert [f["id"] for f in client.get("/erp-files", headers=_as("user", OWNER)).json()["files"]] == [row.id]
    assert client.get(f"/erp-files/{row.id}/download", headers=_as("user", OWNER)).status_code == 200
    assert client.delete(f"/erp-files/{row.id}", headers=_as("user", OWNER)).status_code == 204


def test_a_saved_client_slot_keeps_no_row_of_a_file(
    roster: SimpleNamespace, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    from openexecutive.clients import slots
    from openexecutive.config import get_settings
    from openexecutive.memory import episodic

    monkeypatch.setattr(slots, "_episodic_db_path", lambda: Path(episodic.DB_PATH))
    _keep(roster.principal)
    slot = tmp_path / "slot"
    slot.mkdir()
    slots._save_slot_state(get_settings(), slot)
    with sqlite3.connect(str(slot / "state.db")) as saved:
        assert saved.execute("SELECT COUNT(*) FROM erp_files").fetchone() == (0,)
    # The live install keeps its own until the switch deletes them.
    assert erp_files.count() == 1


def test_a_slot_switch_or_the_operator_deletes_every_file(roster: SimpleNamespace, store: Path) -> None:
    from openexecutive.clients import slots

    assert "erp_files" in slots._BLANK_WIPE_TABLES
    _keep(roster.principal)
    _keep(roster.teammate)
    assert erp_files.delete_all("erp-file-slot-switch") == 2
    assert erp_files.count() == 0 and not store.exists()


# --------------------------------------------------------------------------- #
# The routes
# --------------------------------------------------------------------------- #


@pytest.fixture
def client(store: Path) -> TestClient:
    from openexecutive.api.routes import erp_files as route

    app = FastAPI()

    @app.middleware("http")
    async def signed(request: Any, call_next: Any) -> Any:
        raw = request.headers.get("x-test-caller")
        if raw:
            kind, email, surface = (raw.split("|") + ["", ""])[:3]
            request.state.caller = Caller(kind, email, surface)  # type: ignore[arg-type]
        return await call_next(request)

    app.include_router(route.router)
    return TestClient(app)


def _as(kind: str, email: str = "", surface: str = "") -> dict[str, str]:
    return {"x-test-caller": f"{kind}|{email}|{surface}"}


def test_a_result_that_isnt_a_csv_downloads_as_bytes_never_a_page(
    client: TestClient, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    for name in ("chart.html", "chart.svg", "summary.xlsx"):
        row = _keep(roster.principal, name=name)
        got = client.get(f"/erp-files/{row.id}/download", headers=_as("user", OWNER))
        assert got.status_code == 200 and got.headers["content-type"] == "application/octet-stream"
        assert "attachment" in got.headers["content-disposition"]


def test_the_owner_lists_downloads_and_deletes_their_own(
    client: TestClient, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    audit_rows: list[tuple[str, dict[str, Any]]],
) -> None:
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    row = _keep(roster.principal, name="sales.csv")
    listed = client.get("/erp-files", headers=_as("user", OWNER)).json()
    assert listed["available"] is True and [f["handle"] for f in listed["files"]] == [row.handle]
    assert not [e for e, _ in audit_rows if e == "erp_file_downloaded"]
    got = client.get(f"/erp-files/{row.id}/download", headers=_as("user", OWNER))
    assert got.status_code == 200 and got.content == _csv()
    assert "attachment" in got.headers["content-disposition"] and "sales.csv" in got.headers["content-disposition"]
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["content-security-policy"] == "sandbox" and got.headers["cache-control"] == "no-store"
    assert got.headers["content-type"].startswith("text/csv")
    assert [d["handle"] for e, d in audit_rows if e == "erp_file_downloaded"] == [row.handle]
    assert client.delete(f"/erp-files/{row.id}", headers=_as("user", OWNER)).status_code == 204
    assert client.get(f"/erp-files/{row.id}/download", headers=_as("user", OWNER)).status_code == 404


def test_another_owners_file_answers_as_a_missing_one(
    client: TestClient, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("openexecutive.api.caller.signing_on", lambda: True)
    theirs = _keep(roster.teammate)
    missing = client.get(f"/erp-files/{'c' * 32}/download", headers=_as("user", OWNER))
    for got in (
        client.get(f"/erp-files/{theirs.id}/download", headers=_as("user", OWNER)),
        client.get(f"/erp-files/{theirs.id}/download", headers=_as("open")),
        client.delete(f"/erp-files/{theirs.id}", headers=_as("user", OWNER)),
    ):
        assert (got.status_code, got.json()) == (missing.status_code, missing.json())
    assert client.get("/erp-files", headers=_as("user", OWNER)).json()["files"] == []
    assert erp_files.get_file(roster.teammate, theirs.id) == theirs
    # The teammate, by their own signed sign-in, gets it.
    assert client.get(f"/erp-files/{theirs.id}/download", headers=_as("user", TEAM)).status_code == 200


def test_a_teammate_on_local_login_as_the_operator_or_from_a_host_page_is_refused(
    client: TestClient, roster: SimpleNamespace,
) -> None:
    theirs = _keep(roster.teammate)
    mine = _keep(roster.principal)
    # Signing off: a teammate's email is the request's word only.
    for headers in ({"x-caller-email": TEAM}, _as("operator", TEAM), _as("open", TEAM)):
        assert client.get("/erp-files", headers=headers).json() == {"available": False, "files": []}
        assert client.get(f"/erp-files/{theirs.id}/download", headers=headers).status_code == 404
    # A host origin's page never: the principal's own file included.
    host = _as("open", OWNER, HOST_SURFACE)
    assert client.get("/erp-files", headers=host).json() == {"available": False, "files": []}
    assert client.get(f"/erp-files/{mine.id}/download", headers=host).status_code == 404
    assert client.delete(f"/erp-files/{mine.id}", headers=host).status_code == 404
    assert erp_files.count() == 2


def test_an_expired_file_is_refused_before_the_sweep(
    client: TestClient, roster: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _keep(roster.principal, as_of=_now_iso(days=-6))
    real = erp_files.datetime

    class Later(real):  # type: ignore[valid-type, misc]
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return real.now(tz) + timedelta(days=1, minutes=1)

    monkeypatch.setattr(erp_files, "datetime", Later)
    assert client.get(f"/erp-files/{row.id}/download", headers=_as("open")).status_code == 404
    assert client.get("/erp-files", headers=_as("open")).json()["files"] == []
    assert erp_files.data_path(row).exists()
