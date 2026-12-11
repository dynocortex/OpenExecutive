"""A person's own files of ERP rows: the store behind ``erp:`` handles.

A file is made by ``erp_file`` (``orchestrator.erp_file_tools``) from one
export of ERP rows, read once as its person in the ERP
(``erpnext_caller.export_run``), and kept here for them alone.

- **Where:** one metadata table, ``erp_files``, in the shared database, and
  the bytes on disk under ``<company folder>/erp_files/<32 hex>/``, one
  folder per file, made readable by this process's user alone. The folder
  name ``erp_files`` is used for nothing else: backups leave it out by that
  name, so a file is never in one.
- **Whose:** the person who made it, by People id and the email the export
  was signed as. Nobody else sees it, the principal included. Every read
  checks both against People now, so a row whose email changed (a reused
  row, an address edited to someone else's) opens for nobody and the sweep
  deletes it; anyone else's file answers as one that doesn't exist.
- **The handle:** ``erp:<32 hex>``, random. It can't be guessed, and the
  owner is checked anyway.
- **How long:** ``KEEP_DAYS`` from the export's ``as_of`` (never later than
  when it was made), never extended by use. Every open and download checks
  the date first, so an expired file is refused before the sweep deletes it.
  The sweep (``maybe_sweep``, from the scheduler) deletes by the date each
  folder holds on disk too, so a file whose row sits in a parked client slot
  goes as well, and a folder with no row here goes once it is past
  ``ORPHAN_GRACE``.
- **Deleted at once:** when its owner deletes it, when they are archived or
  suspended (``delete_for_person``), when a client slot is switched or the
  operator stops files altogether (``delete_all``).
- **Caps:** ``MAX_FILES_PER_PERSON`` and ``MAX_BYTES_PER_PERSON`` a person,
  ``MAX_BYTES_TOTAL`` for the install. Past either a new file is refused.
- **The audit** keeps metadata, never rows: each row is private to the
  file's owner. ``erp_file_made`` carries the handle, the source, the column
  names, the grain, counts, the digest and the dates; the others carry the
  handle and a code only, since the sweep writes them with nobody watching.
  The process log carries codes and counts only.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# The folder's name under the company folder. Backups exclude it by name, so
# it must stay exactly this and name nothing else.
ERP_FILES_DIR = "erp_files"
TABLE = "erp_files"
# Documents drafted on a turn that ran a job on ERP files, and the files a
# document lists by reference (``mark_artifact``): never mailed as files.
ARTIFACT_TABLE = "erp_file_artifacts"
# Conversations in which a job ran on ERP files: every document drafted in one
# later is marked too, since the job's output stays in its history.
JOB_CONVERSATIONS_TABLE = "erp_file_job_conversations"
TABLES: tuple[str, ...] = (TABLE, ARTIFACT_TABLE, JOB_CONVERSATIONS_TABLE)
HANDLE_PREFIX = "erp:"
FILE_ID = re.compile(r"[0-9a-f]{32}")
HANDLE = re.compile(r"erp:([0-9a-f]{32})")
KEEP_DAYS = 7
MAX_FILES_PER_PERSON = 10
MAX_BYTES_PER_PERSON = 100 * 2**20
MAX_BYTES_TOTAL = 500 * 2**20
SWEEP_EVERY = timedelta(hours=1)
NAME_MAX = 80
_DATA = "data.csv"
_META = "meta.json"
_lock = threading.Lock()
_last_sweep: datetime | None = None


class FileRefused(Exception):
    """A file that may not be kept; ``code`` is a short code for the log and
    the audit row."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ErpFile:
    id: str
    owner_person_id: int
    owner_email: str
    name: str
    label: dict[str, Any]
    bytes: int
    sha256: str
    as_of: str
    expires_at: str
    created_at: str

    @property
    def handle(self) -> str:
        return HANDLE_PREFIX + self.id


# --------------------------------------------------------------------------- #
# Where
# --------------------------------------------------------------------------- #


def root() -> Path:
    from openexecutive.config import get_settings

    return get_settings().company_profile_path.parent / ERP_FILES_DIR


def _root_is_link() -> bool:
    """Whether the store's folder is a link: never used, chmodded or
    removed through (``ERP_FILES_DIR`` must be a real folder)."""
    return root().is_symlink()


def _remove_path(path: Path) -> None:
    """Remove a file's folder, or a link in its place without following it."""
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def _folder(file_id: str) -> Path:
    if FILE_ID.fullmatch(file_id) is None:
        raise ValueError("not a file id")
    return root() / file_id


def file_id_of(handle: object) -> str | None:
    """The id an ``erp:`` handle names, or None for anything else."""
    if not isinstance(handle, str):
        return None
    match = HANDLE.fullmatch(handle.strip())
    return match.group(1) if match else None


# --------------------------------------------------------------------------- #
# Dates
# --------------------------------------------------------------------------- #


def _utc(text: str) -> datetime | None:
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        return None
    return when.astimezone(UTC)


def _iso(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def expires_for(as_of: str, now: datetime) -> datetime | None:
    """When a file read at ``as_of`` (ISO 8601 with its offset) expires:
    ``KEEP_DAYS`` after it, or after ``now`` if it claims a later time. None
    when ``as_of`` names no instant."""
    read = _utc(as_of)
    if read is None:
        return None
    return min(read, now.astimezone(UTC)) + timedelta(days=KEEP_DAYS)


def _expired(row: ErpFile, now: datetime) -> bool:
    ends = _utc(row.expires_at)
    return ends is None or ends <= now.astimezone(UTC)


# --------------------------------------------------------------------------- #
# The table
# --------------------------------------------------------------------------- #


def _db() -> Path:
    from openexecutive.memory import episodic

    return Path(episodic.DB_PATH)


def _create(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE} ("
        "id TEXT PRIMARY KEY, owner_person_id INTEGER NOT NULL, owner_email TEXT NOT NULL, "
        "name TEXT NOT NULL, label TEXT NOT NULL, "
        "bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, as_of TEXT NOT NULL, expires_at TEXT NOT NULL, "
        "created_at TEXT NOT NULL)"
    )
    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_owner ON {TABLE} (owner_person_id)")
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {ARTIFACT_TABLE} ("
        "artifact_id TEXT PRIMARY KEY, owner_person_id INTEGER NOT NULL, from_job INTEGER NOT NULL, "
        "handles TEXT NOT NULL)"
    )
    conn.execute(f"CREATE TABLE IF NOT EXISTS {JOB_CONVERSATIONS_TABLE} (session_id TEXT PRIMARY KEY)")


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    path = _db()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    try:
        _create(conn)
        yield conn
        conn.commit()
    finally:
        conn.close()


def _row(values: tuple[Any, ...]) -> ErpFile | None:
    try:
        label = json.loads(values[4])
    except (TypeError, ValueError):
        label = {}
    if not isinstance(label, dict):
        label = {}
    return ErpFile(
        id=str(values[0]), owner_person_id=int(values[1]), owner_email=str(values[2]), name=str(values[3]),
        label=label, bytes=int(values[5]), sha256=str(values[6]), as_of=str(values[7]),
        expires_at=str(values[8]), created_at=str(values[9]),
    )


_COLUMNS = "id, owner_person_id, owner_email, name, label, bytes, sha256, as_of, expires_at, created_at"


def _all_rows() -> list[ErpFile]:
    if not _db().exists():
        return []
    with _connect() as conn:
        found = [_row(r) for r in conn.execute(f"SELECT {_COLUMNS} FROM {TABLE}").fetchall()]
    return [r for r in found if r is not None]


def _current_email(person_id: int) -> str:
    """``person_id``'s email in People now, lowercased; "" when there is
    none or the roster can't be read (nothing opens then)."""
    try:
        from openexecutive.people.store import get_person

        person = get_person(person_id)
    except Exception:
        return ""
    email = getattr(person, "email", None)
    return email.strip().lower() if isinstance(email, str) and "@" in email else ""


def _owned_rows(person_id: int, email: str | None = None) -> list[ErpFile]:
    """``person_id``'s rows whose email is still theirs: ``email`` when the
    caller has just read and verified it in People (a route), else read now."""
    email = (email or "").strip().lower() or _current_email(person_id)
    if not email:
        return []
    return [r for r in _person_rows(person_id) if r.owner_email == email]


def _person_rows(person_id: int) -> list[ErpFile]:
    if not _db().exists():
        return []
    with _connect() as conn:
        found = [
            _row(r) for r in conn.execute(
                f"SELECT {_COLUMNS} FROM {TABLE} WHERE owner_person_id = ? ORDER BY created_at DESC, id",
                (person_id,),
            ).fetchall()
        ]
    return [r for r in found if r is not None]


# --------------------------------------------------------------------------- #
# The audit
# --------------------------------------------------------------------------- #


def _audit(event: str, summary: str, owner: int | None, details: dict[str, Any]) -> None:
    """One audit row, private to the file's owner (or, with none known, kept
    private altogether). Never raises."""
    try:
        from openexecutive.audit import log_event

        log_event(
            event, summary, actor="erp_files", details=details,
            private=owner is None, private_to_person=owner,
        )
    except Exception:
        logger.warning("erp_files: couldn't write the audit row (%s)", event)


def audit_refused(owner: int | None, code: str, handle: str = "") -> None:
    """``erp_file_refused``: a handle (when there was one) and a code."""
    details: dict[str, Any] = {"code": code}
    if handle:
        details["handle"] = handle
    _audit("erp_file_refused", "Refused an ERP file", owner, details)


# --------------------------------------------------------------------------- #
# Keeping a file
# --------------------------------------------------------------------------- #


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(data)


def _room_refusal(person_id: int, new_bytes: int, rows: list[ErpFile]) -> str | None:
    mine = [r for r in rows if r.owner_person_id == person_id]
    if len(mine) >= MAX_FILES_PER_PERSON:
        return "erp-file-cap-count"
    if sum(r.bytes for r in mine) + new_bytes > MAX_BYTES_PER_PERSON:
        return "erp-file-cap-bytes"
    if sum(r.bytes for r in rows) + new_bytes > MAX_BYTES_TOTAL:
        return "erp-file-cap-total"
    return None


def room_refusal(person_id: int, new_bytes: int = 0, *, now: datetime | None = None) -> str | None:
    """Why ``person_id`` may not keep another file of ``new_bytes`` now (a
    short code), or None. Expired files are let go first."""
    moment = now or datetime.now(UTC)
    with _lock:
        rows = [r for r in _all_rows() if not _expired(r, moment)]
        return _room_refusal(person_id, new_bytes, rows)


def safe_name(name: object, fallback: str) -> str:
    """A file name for the download: letters, digits, dot, dash, underscore
    and space, at most ``NAME_MAX``, ending ``.csv``."""
    raw = name if isinstance(name, str) and name.strip() else fallback
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "-", raw).strip(" .-") or "erp-file"
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    if cleaned.lower().endswith(".csv"):
        cleaned = cleaned[:-4].rstrip(" .-") or "erp-file"
    return cleaned[: NAME_MAX - 4] + ".csv"


def keep(person_id: int, owner_email: str, name: str, label: dict[str, Any], data: bytes, sha256: str,
         as_of: str, *, now: datetime | None = None, expires_by: str | None = None) -> ErpFile:
    """Keep one file for ``person_id``: its bytes on disk, its label in the
    table, and an ``erp_file_made`` row. Raises ``FileRefused`` past a cap or
    for an ``as_of`` that names no instant, and on a write that fails (with
    nothing left behind)."""
    moment = now or datetime.now(UTC)
    ends = expires_for(as_of, moment)
    if ends is not None and expires_by is not None:
        # A job's result goes when the earliest of its sources does.
        cap = _utc(expires_by)
        ends = min(ends, cap) if cap is not None else None
    if ends is None or ends <= moment.astimezone(UTC):
        raise FileRefused("erp-file-as-of")
    email = owner_email.strip().lower()
    if "@" not in email:
        raise FileRefused("erp-file-owner")
    with _lock:
        rows = [r for r in _all_rows() if not _expired(r, moment)]
        refused = _room_refusal(person_id, len(data), rows)
        if refused is not None:
            raise FileRefused(refused)
        # The person, read once, under the lock an archive's or a
        # suspension's deletion takes too (delete_for_person): one that
        # landed while the export was fetched refuses here, and one landing
        # after waits for this write and then deletes it.
        try:
            from openexecutive.people.store import get_person

            owner = get_person(person_id)
        except Exception:
            owner = None
        if not _holds_files(owner, email):
            raise FileRefused("erp-file-owner")
        if _root_is_link():
            logger.warning("erp_files: refusing a store folder that is a link (erp-file-unsafe-root)")
            raise FileRefused("erp-file-unsafe-root")
        file_id = secrets.token_hex(16)
        folder = _folder(file_id)
        row = ErpFile(
            id=file_id, owner_person_id=person_id, owner_email=email, name=name,
            label={**label, "handle": HANDLE_PREFIX + file_id, "name": name, "expires": _iso(ends)},
            bytes=len(data), sha256=sha256, as_of=as_of, expires_at=_iso(ends), created_at=_iso(moment),
        )
        try:
            root().mkdir(mode=0o700, parents=True, exist_ok=True)
            # An existing folder keeps its mode under mkdir: tighten it.
            os.chmod(root(), 0o700)
            folder.mkdir(mode=0o700)
            _write_private(folder / _DATA, data)
            _write_private(folder / _META, json.dumps(
                {"expires_at": row.expires_at, "owner_person_id": person_id},
            ).encode("utf-8"))
            with _connect() as conn:
                conn.execute(
                    f"INSERT INTO {TABLE} ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (row.id, row.owner_person_id, row.owner_email, row.name, json.dumps(row.label, ensure_ascii=False),
                     row.bytes, row.sha256, row.as_of, row.expires_at, row.created_at),
                )
        except Exception:
            shutil.rmtree(folder, ignore_errors=True)
            logger.warning("erp_files: couldn't keep a file (erp-file-write)")
            raise FileRefused("erp-file-write") from None
    found_source, found_columns = label.get("source"), label.get("columns")
    source: dict[str, Any] = found_source if isinstance(found_source, dict) else {}
    columns: list[Any] = found_columns if isinstance(found_columns, list) else []
    _audit("erp_file_made", "Made an ERP file", person_id, {
        "handle": row.handle,
        "source": {"kind": source.get("kind"), "name": source.get("name")},
        "columns": [c.get("field") for c in columns if isinstance(c, dict)],
        "grain": label.get("grain"),
        "grain_doctype": label.get("grain_doctype"),
        "rows": label.get("rows"),
        "bytes": row.bytes,
        "sha256": row.sha256,
        "truncated": label.get("truncated"),
        "as_of": row.as_of,
        "expires": row.expires_at,
    })
    logger.info("erp_files: made one (bytes=%d)", row.bytes)
    return row


def unkept(person_id: int, name: str, label: dict[str, Any], data: bytes, sha256: str, as_of: str,
           *, now: datetime | None = None) -> ErpFile:
    """The row ``keep`` would make, kept nowhere and audited nowhere: for an
    eval's stand-in (``erp_file_tools.eval_files``) alone."""
    moment = now or datetime.now(UTC)
    ends = expires_for(as_of, moment) or moment
    file_id = secrets.token_hex(16)
    return ErpFile(
        id=file_id, owner_person_id=person_id, owner_email="", name=name,
        label={**label, "handle": HANDLE_PREFIX + file_id, "name": name, "expires": _iso(ends)},
        bytes=len(data), sha256=sha256, as_of=as_of, expires_at=_iso(ends), created_at=_iso(moment),
    )


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #


def list_files(person_id: int, *, email: str | None = None, now: datetime | None = None) -> list[ErpFile]:
    """``person_id``'s own unexpired files, newest first. Writes nothing.
    ``email``: theirs, as the caller just verified it in People."""
    moment = now or datetime.now(UTC)
    return [r for r in _owned_rows(person_id, email) if not _expired(r, moment)]


def get_file(
    person_id: int, file_id: str, *, email: str | None = None, now: datetime | None = None,
) -> ErpFile | None:
    """``person_id``'s own file ``file_id``, unexpired and still on disk; None
    for anyone else's, an expired or a missing one alike."""
    if not isinstance(file_id, str) or FILE_ID.fullmatch(file_id) is None:
        return None
    moment = now or datetime.now(UTC)
    for row in _owned_rows(person_id, email):
        if row.id == file_id:
            if _expired(row, moment) or not _readable(row):
                return None
            return row
    return None


def _readable(row: ErpFile) -> bool:
    """Whether a file's bytes are where they belong: a real folder in a real
    store folder, never through a link."""
    folder = _folder(row.id)
    data = folder / _DATA
    return not _root_is_link() and not folder.is_symlink() and not data.is_symlink() and data.is_file()


def data_path(row: ErpFile) -> Path:
    return _folder(row.id) / _DATA


def note_downloaded(row: ErpFile) -> None:
    """``erp_file_downloaded``: the handle only."""
    _audit("erp_file_downloaded", "Downloaded an ERP file", row.owner_person_id, {"handle": row.handle})


# --------------------------------------------------------------------------- #
# Deleting
# --------------------------------------------------------------------------- #


def _remove(row: ErpFile, code: str) -> None:
    if not _root_is_link():
        _remove_path(_folder(row.id))
    with _connect() as conn:
        conn.execute(f"DELETE FROM {TABLE} WHERE id = ?", (row.id,))
    _audit("erp_file_deleted", "Deleted an ERP file", row.owner_person_id, {"handle": row.handle, "code": code})


def delete_file(person_id: int, file_id: str, *, email: str | None = None) -> bool:
    """Delete ``person_id``'s own file ``file_id`` (expired or not); False for
    anyone else's or a missing one."""
    if not isinstance(file_id, str) or FILE_ID.fullmatch(file_id) is None:
        return False
    with _lock:
        for row in _owned_rows(person_id, email):
            if row.id == file_id:
                _remove(row, "erp-file-deleted-by-owner")
                return True
    return False


def delete_for_person(person_id: int, code: str) -> int:
    """Delete every file of ``person_id`` (archived, suspended), whatever
    email it was made under; how many. Never raises: the sweep deletes what
    this leaves."""
    try:
        with _lock:
            rows = _person_rows(person_id)
            for row in rows:
                _remove(row, code)
    except Exception:
        logger.warning("erp_files: deleting a person's files failed (%s); the sweep retries", code)
        return 0
    if rows:
        logger.info("erp_files: deleted %d (%s)", len(rows), code)
    return len(rows)


def count() -> int:
    """How many files are kept (rows), expired or not."""
    return len(_all_rows())


def wipe_disk() -> bool:
    """Remove the whole folder: every file's bytes, whatever row names them.
    False, removing nothing, when the folder is a link (never followed)."""
    if _root_is_link():
        logger.warning("erp_files: the store folder is a link; left as it is (erp-file-unsafe-root)")
        return False
    shutil.rmtree(root(), ignore_errors=True)
    return True


def delete_all(code: str) -> int:
    """Delete every file of every person, their rows and the folder itself,
    with one audit row of counts (a client slot switched, or the operator
    stopping files); how many rows there were."""
    with _lock:
        rows = _all_rows()
        wiped = wipe_disk()
        if _db().exists():
            with _connect() as conn:
                conn.execute(f"DELETE FROM {TABLE}")
    if rows or not wiped:
        details: dict[str, Any] = {"code": code, "count": len(rows)}
        if not wiped:
            # Reported, never followed: an operator looks at what it points to.
            details["root"] = "erp-file-unsafe-root"
        _audit("erp_file_deleted", "Deleted every ERP file", None, details)
        logger.info("erp_files: deleted all (%s, count=%d, root_left=%s)", code, len(rows), not wiped)
    return len(rows)


def root_is_link() -> bool:
    """Whether the store's folder is a link, which nothing here follows."""
    return _root_is_link()


def _holds_files(person: Any, email: str) -> bool:
    """Whether ``person`` may hold files under ``email``: an active, non-demo
    team member whose email in People is still ``email``."""
    found = getattr(person, "email", None)
    return (
        person is not None and getattr(person, "active", False) is True
        and getattr(person, "kind", "") == "team" and getattr(person, "demo", False) is False
        and isinstance(found, str) and found.strip().lower() == email
    )


def _owner_refusal(row: ErpFile) -> bool:
    """Whether the file's owner may no longer hold it: not an active,
    non-demo team member (archived, suspended, made a contact), or no longer
    under the email it was made as. False when the roster can't be read:
    the next sweep decides."""
    try:
        from openexecutive.people.store import get_person

        person = get_person(row.owner_person_id)
    except Exception:
        return False
    return not _holds_files(person, row.owner_email)


# A folder with no row is one being written (its row follows within the
# write), or one left from a parked client slot or a failed write.
ORPHAN_GRACE = timedelta(minutes=10)


def _orphan_due(path: Path, now: datetime) -> bool:
    """Whether ``path``, under the store with no row here, goes now: past
    the date its own ``meta.json`` holds, or older than ``ORPHAN_GRACE``
    (anything that isn't a file's folder included)."""
    if FILE_ID.fullmatch(path.name) is not None and path.is_dir():
        try:
            meta = json.loads((path / _META).read_text(encoding="utf-8"))
            ends = _utc(str(meta.get("expires_at"))) if isinstance(meta, dict) else None
        except (OSError, ValueError):
            ends = None
        if ends is not None and ends <= now.astimezone(UTC):
            return True
    try:
        made = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    except OSError:
        return False
    return now.astimezone(UTC) - made > ORPHAN_GRACE


def sweep(now: datetime | None = None) -> dict[str, int]:
    """Delete what may no longer be kept: rows past their date, rows whose
    owner left, rows whose bytes are gone, and folders past the date they
    hold on disk, or with no row here past ``ORPHAN_GRACE`` (one from a
    parked client slot). Reads no ERP. Counts only."""
    moment = now or datetime.now(UTC)
    counts = {"expired": 0, "owner_gone": 0, "missing": 0, "orphan": 0}
    with _lock:
        rows = _all_rows()
        for row in rows:
            if _expired(row, moment):
                _remove(row, "erp-file-expired")
                counts["expired"] += 1
            elif _owner_refusal(row):
                _remove(row, "erp-file-owner-gone")
                counts["owner_gone"] += 1
            elif not _readable(row):
                _remove(row, "erp-file-missing")
                counts["missing"] += 1
        known = {r.id for r in rows}
        base = root()
        if _root_is_link():
            logger.warning("erp_files: the store folder is a link; its contents left alone (erp-file-unsafe-root)")
        elif base.is_dir():
            for folder in base.iterdir():
                if folder.is_symlink():
                    # A link in a file's place: removed, never followed.
                    folder.unlink(missing_ok=True)
                    counts["orphan"] += 1
                    continue
                if folder.name in known and folder.is_dir():
                    continue
                if _orphan_due(folder, moment):
                    _remove_path(folder)
                    counts["orphan"] += 1
    if any(counts.values()):
        logger.info("erp_files: sweep %s", counts)
    return counts


def maybe_sweep(now: datetime) -> dict[str, int]:
    """``sweep`` at most every ``SWEEP_EVERY``. Never raises."""
    global _last_sweep
    if _last_sweep is not None and now - _last_sweep < SWEEP_EVERY:
        return {}
    _last_sweep = now
    try:
        return sweep(now)
    except Exception:
        logger.warning("erp_files: sweep failed", exc_info=True)
        return {}


# --------------------------------------------------------------------------- #
# Opening one in a turn
# --------------------------------------------------------------------------- #


def turn_owner(session: Any) -> tuple[int, str] | None:
    """Who may open their own files on this turn: the turn's own speaker
    (People id and email), where they may make one (``export_turn``: their
    own attended turn in a conversation private to them, with the switch on
    for them), and while the mail lockdown doesn't hold. None anywhere else:
    a workflow, a follow-up, a brief, a watch job, the panel or a host page
    never opens one, whatever text carries the handle. Never raises."""
    try:
        from openexecutive.delegation.lockdown import mail_lock_holds
        from openexecutive.delegation.settings import turn_delegation
        from openexecutive.orchestrator import erpnext_caller

        if not erpnext_caller.export_turn(session):
            return None
        if mail_lock_holds(turn_delegation(session)):
            return None
        person = erpnext_caller.turn_speaker(session)
        email = getattr(person, "email", None)
        pid = getattr(person, "id", None)
        if not isinstance(pid, int) or not isinstance(email, str) or "@" not in email:
            return None
        return pid, email.strip().lower()
    except Exception:
        return None


def open_for_turn(file_id: str, session: Any) -> tuple[ErpFile, bytes]:
    """The turn's speaker's own file ``file_id`` and its bytes, or
    ``FileRefused`` (``erp-file-not-here`` off their own turn or while the
    lockdown holds, ``erp-file-missing`` for anyone else's, an expired or a
    missing one alike). Writes an ``erp_file_used`` row."""
    owner = turn_owner(session)
    if owner is None:
        raise FileRefused("erp-file-not-here")
    pid, email = owner
    row = get_file(pid, file_id, email=email)
    if row is None:
        raise FileRefused("erp-file-missing")
    try:
        data = data_path(row).read_bytes()
    except OSError:
        raise FileRefused("erp-file-missing") from None
    _audit("erp_file_used", "Used an ERP file", pid, {"handle": row.handle})
    return row, data


def owned_handle(handle: str, session: Any) -> ErpFile:
    """The turn's speaker's own unexpired file named by ``handle``, without
    reading it (a document listing it by reference), or ``FileRefused``."""
    file_id = file_id_of(handle)
    if file_id is None:
        raise FileRefused("erp-file-missing")
    owner = turn_owner(session)
    if owner is None:
        raise FileRefused("erp-file-not-here")
    row = get_file(owner[0], file_id, email=owner[1])
    if row is None:
        raise FileRefused("erp-file-missing")
    return row


# --------------------------------------------------------------------------- #
# Documents made from them
# --------------------------------------------------------------------------- #


def mark_artifact(artifact_id: str, owner_person_id: int, *, from_job: bool, handles: list[str]) -> None:
    """Record that a document was drafted on a turn whose jobs opened ERP
    files (``from_job``), or lists ERP files by reference (``handles``): mail
    refuses to attach it (``artifact_marked``). Raises on a write that fails,
    so the caller can refuse the document rather than leave it unmarked."""
    with _connect() as conn:
        conn.execute(
            f"INSERT OR REPLACE INTO {ARTIFACT_TABLE} (artifact_id, owner_person_id, from_job, handles) "
            "VALUES (?, ?, ?, ?)",
            (artifact_id, owner_person_id, 1 if from_job else 0, json.dumps(sorted(set(handles)))),
        )


def conversation_holds_erp_output() -> bool:
    """Whether the turn in progress ran a job on ERP files, or its
    conversation did in any turn (or read what one made). An unreadable
    record says yes. With no turn and no conversation (a workflow) it says
    no: that is safe because nothing brings a marked document's content into
    such a run (it is never indexed, and every read or search that could
    refuses without a conversation to record)."""
    from openexecutive.orchestrator import outside_content
    from openexecutive.orchestrator.schedule_tools import current_session

    state = outside_content.current()
    if state is not None and state.erp_jobs > 0:
        return True
    session_id = getattr(current_session.get(), "session_id", None)
    if not session_id:
        return False
    return conversation_ran_job(str(session_id))


def note_job_conversation(session_id: str) -> None:
    """Record that a job on ERP files ran in this conversation. Raises on a
    write that fails, so the caller can refuse the job."""
    with _connect() as conn:
        conn.execute(f"INSERT OR IGNORE INTO {JOB_CONVERSATIONS_TABLE} (session_id) VALUES (?)", (session_id,))


def conversation_ran_job(session_id: str | None) -> bool:
    """Whether a job on ERP files ran in this conversation, in any turn.
    Fails closed: unreadable says yes."""
    if not session_id:
        return False
    try:
        if not _db().exists():
            return False
        with _connect() as conn:
            return conn.execute(
                f"SELECT 1 FROM {JOB_CONVERSATIONS_TABLE} WHERE session_id = ?", (session_id,),
            ).fetchone() is not None
    except Exception:
        logger.warning("erp_files: couldn't read which conversations ran jobs; marking")
        return True


def artifact_handles(artifact_id: str, owner_person_id: int | None) -> tuple[bool, list[str]] | None:
    """A marked document's own mark (made after a job, and the files it
    lists), or None for an unmarked one: what a revision of it inherits. Its
    owner's alone: anyone else gets None. A row whose files can't be read
    counts as made after a job, so a revision is never left unmarked."""
    if not _db().exists() or owner_person_id is None:
        return None
    with _connect() as conn:
        found = conn.execute(
            f"SELECT from_job, handles FROM {ARTIFACT_TABLE} WHERE artifact_id = ? AND owner_person_id = ?",
            (artifact_id, owner_person_id),
        ).fetchone()
    if found is None:
        return None
    try:
        handles = [h for h in json.loads(found[1]) if isinstance(h, str)]
    except (TypeError, ValueError):
        return True, []
    return bool(found[0]), handles


def marked_among(artifact_ids: list[str]) -> set[str]:
    """Which of these documents stand on ERP files, in one read. Fails
    closed: an unreadable table says all of them."""
    if not artifact_ids:
        return set()
    try:
        if not _db().exists():
            return set()
        with _connect() as conn:
            found: set[str] = set()
            for start in range(0, len(artifact_ids), 500):
                batch = artifact_ids[start:start + 500]
                rows = conn.execute(
                    f"SELECT artifact_id FROM {ARTIFACT_TABLE} WHERE artifact_id IN "
                    f"({','.join('?' * len(batch))})", batch,
                ).fetchall()
                found.update(str(r[0]) for r in rows)
            return found
    except Exception:
        logger.warning("erp_files: couldn't read the documents' marks; treating all as marked")
        return set(artifact_ids)


def artifact_marked(artifact_id: str) -> bool:
    """Whether a document was made from ERP files or lists them. Fails
    closed: a table that can't be read says yes."""
    try:
        if not _db().exists():
            return False
        with _connect() as conn:
            return conn.execute(
                f"SELECT 1 FROM {ARTIFACT_TABLE} WHERE artifact_id = ?", (artifact_id,),
            ).fetchone() is not None
    except Exception:
        logger.warning("erp_files: couldn't read the documents' marks; refusing")
        return True


def made_from_erp(artifact_id: str) -> bool:
    """Whether ``artifact_id`` was made from ERP files or an ERP job (it has
    a row here), whoever asks. Raises on a database error, so a caller can
    fail closed."""
    if not _db().exists():
        return False
    with _connect() as conn:
        try:
            found = conn.execute(
                f"SELECT 1 FROM {ARTIFACT_TABLE} WHERE artifact_id = ?", (artifact_id,),  # noqa: S608
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return False
            raise
    return found is not None


def artifact_files(artifact_id: str, viewer_person_id: int | None) -> tuple[bool, list[dict[str, Any]]]:
    """Whether a document was made from ERP files, and the files it lists,
    each with its name and dates, or ``expired`` once it is gone: for its
    owner alone (``viewer_person_id``); anyone else gets nothing."""
    if not _db().exists():
        return False, []
    with _connect() as conn:
        found = conn.execute(
            f"SELECT owner_person_id, from_job, handles FROM {ARTIFACT_TABLE} WHERE artifact_id = ?",
            (artifact_id,),
        ).fetchone()
    if found is None:
        return False, []
    owner, from_job, raw = int(found[0]), bool(found[1]), found[2]
    if viewer_person_id is None or viewer_person_id != owner:
        return False, []
    try:
        handles = [h for h in json.loads(raw) if isinstance(h, str)]
    except (TypeError, ValueError):
        handles = []
    rows = {r.handle: r for r in list_files(owner)}
    listed: list[dict[str, Any]] = []
    for handle in handles:
        row = rows.get(handle)
        if row is None:
            listed.append({"handle": handle, "expired": True})
        else:
            listed.append({"handle": handle, "name": row.name, "as_of": row.as_of,
                           "expires_at": row.expires_at, "expired": False})
    return from_job, listed
