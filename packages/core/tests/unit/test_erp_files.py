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
    return erp_files.keep(owner, name, label, payload, hashlib.sha256(payload).hexdigest(), as_of or _now_iso())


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


def test_a_slot_switch_or_the_operator_deletes_every_file(roster: SimpleNamespace, store: Path) -> None:
    from openexecutive.clients import slots

    assert "erp_files" in slots._BLANK_WIPE_TABLES
    _keep(roster.principal)
    _keep(roster.teammate)
    assert erp_files.delete_all("erp-file-slot-switch") == 2
    assert erp_files.count() == 0 and not store.exists()
