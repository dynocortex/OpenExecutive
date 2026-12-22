"""Company documents tagged to an ERP record: what is kept, and where the
document's text lives.

A person who uploaded a document, or the principal, may tag it to one ERP
record (a customer, an order, a contract...). A tagged document leaves the
company's general search: no chat turn, panel turn, specialist, Knowledge
page search or unattended pass retrieves it. It is read only through its
record, by ``documents_about`` and the Knowledge page, and only by people who
may read that record in the ERP, checked as them (``knowledge.record_check``).

**The record that lasts** is the ``document_records`` table in the shared
SQLite database, which a client slot saves and restores with the rest of a
company's state. It keeps one row per document: who uploaded it (from the
first upload under its name on; older documents have none, so only the
principal may tag them) and its tag, if any.

**For search,** a tagged document's chunks live in their own collection,
``ChromaDBStore.RECORD_COLLECTION``, each carrying its tag as
``erp_company``, ``erp_doctype`` and ``erp_name``. Tagging moves them there
from the company collection; untagging moves them back. The collection is the
boundary, as it is for every isolated source (``knowledge.store``).

**Every path that reaches** ``company/docs`` **reads the table first:** an
upload, the boot's reconcile, a client slot's restore, the fixture loader,
the demo reset and ``save_file`` index a document through
``index_document``, which puts a tagged one in its own collection and never
the company's; ``read_document`` and a Python job refuse a tagged document by
name unless the asker passes the record check. Otherwise a restart, a restore
or a read by name would put it back where everyone reaches it.

Order, so a crash never opens a document: tagging writes the row first and
then moves the chunks; untagging clears the row first and then moves them
back. Either way a half-done move is finished by the boot's reconcile
(``reconcile``), and until then the document is hidden, never open: the
general search and the Knowledge page's search drop any company-collection
hit whose document is tagged (``without_tagged``). Tagging, untagging and
uploading over one name run one at a time (``document_lock``).

``ERPNEXT_RECORD_TAGS`` off: nothing is tagged or looked up, and documents
already tagged stay in their own collection, hidden from every search, until
it is on again or the principal removes their tags, which still works.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from openexecutive.knowledge.store import ChromaDBStore

logger = logging.getLogger(__name__)

TABLE = "document_records"
TABLES: tuple[str, ...] = (TABLE,)
RECORD_COLLECTION = ChromaDBStore.RECORD_COLLECTION
COMPANY_COLLECTION = ChromaDBStore.COMPANY_COLLECTION
# The chunk type of a tagged document's chunks, beside its three keys.
RECORD_TYPE = "record_doc"
TAG_KEYS = ("erp_company", "erp_doctype", "erp_name")

# The DocTypes a document may be tagged to, each for a reader of it: parties
# (a party's story, contract terms), sales and purchase documents (disputes,
# year-end support), journals and assets (year-end support), projects, and
# contracts. Never a sensitive DocType: oe_connector refuses those anyway.
TAG_DOCTYPES: tuple[str, ...] = (
    "Customer",
    "Supplier",
    "Sales Order",
    "Delivery Note",
    "Sales Invoice",
    "Purchase Order",
    "Purchase Receipt",
    "Purchase Invoice",
    "Journal Entry",
    "Asset",
    "Project",
    "Contract",
)
# The ones whose record belongs to a company, read when tagged. A party
# belongs to none.
COMPANY_DOCTYPES = frozenset({
    "Sales Order", "Delivery Note", "Sales Invoice", "Purchase Order", "Purchase Receipt",
    "Purchase Invoice", "Journal Entry", "Asset", "Project",
})
# The submittable ones: the check reads every docstatus of them, so a
# submitted or cancelled record is found as a draft is.
SUBMITTABLE_DOCTYPES = frozenset({
    "Sales Order", "Delivery Note", "Sales Invoice", "Purchase Order", "Purchase Receipt",
    "Purchase Invoice", "Journal Entry", "Asset",
})
# The ERP's own bound on a record's name.
NAME_MAX = 140

TagSource = Literal["person", "proposed"]
TAG_SOURCES: frozenset[str] = frozenset({"person", "proposed"})

_lock = threading.RLock()


@dataclass(frozen=True)
class RecordTag:
    """One document's tag: the record it is about (``doctype`` and ``name``,
    with the ``company`` the ERP gave it when tagged, "" for a party), who
    tagged it and when, and how (``person``: by hand; ``proposed``: a
    proposal they said yes to)."""

    filename: str
    doctype: str
    name: str
    company: str = ""
    tagged_by: int | None = None
    tagged_at: str = ""
    source: str = "person"


@dataclass(frozen=True)
class DocRow:
    """What the table keeps of one document: who uploaded it (None before
    uploads were recorded) and its tag, if any."""

    filename: str
    uploaded_by: int | None
    tag: RecordTag | None


def switch_on() -> bool:
    """``ERPNEXT_RECORD_TAGS``. Fails closed."""
    try:
        from openexecutive.config import get_settings

        return get_settings().erpnext_record_tags is True
    except Exception:
        return False


def valid_record_name(name: object) -> bool:
    """Whether ``name`` may name an ERP record: 1 to NAME_MAX printable
    characters with no leading or trailing space."""
    return (
        isinstance(name, str) and 0 < len(name) <= NAME_MAX and name == name.strip() and name.isprintable()
    )


def valid_filename(name: object) -> bool:
    """A company document's bare name, as the documents routes take it."""
    return isinstance(name, str) and bool(name) and not name.startswith(".") and Path(name).name == name


# --------------------------------------------------------------------------- #
# The table
# --------------------------------------------------------------------------- #


def _db() -> Path:
    from openexecutive.memory import episodic

    return Path(episodic.DB_PATH)


def _create(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE} ("
        "filename TEXT PRIMARY KEY, uploaded_by INTEGER, erp_company TEXT NOT NULL DEFAULT '', "
        "erp_doctype TEXT, erp_name TEXT, tagged_by INTEGER, tagged_at TEXT NOT NULL DEFAULT '', "
        "source TEXT NOT NULL DEFAULT '')"
    )
    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_record ON {TABLE} (erp_doctype, erp_name)")


@contextmanager
def _connect(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(db_path or _db()), timeout=10)
    try:
        _create(conn)
        yield conn
        conn.commit()
    finally:
        conn.close()


def _read(sql: str, params: tuple[Any, ...] = (), db_path: Path | None = None) -> list[tuple[Any, ...]]:
    """Rows of a read, never creating the database or the table: no
    database, or no table yet, is no rows. Raises on a database error."""
    path = db_path or _db()
    if not path.exists():
        return []
    with _lock:
        conn = sqlite3.connect(str(path), timeout=10)
        try:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (TABLE,)
            ).fetchone() is None:
                return []
            return list(conn.execute(sql, params).fetchall())
        finally:
            conn.close()


def _row(raw: tuple[Any, ...]) -> DocRow:
    filename, uploaded_by, company, doctype, name, tagged_by, tagged_at, source = raw
    tag = None
    if isinstance(doctype, str) and doctype and isinstance(name, str) and name:
        tag = RecordTag(
            str(filename), doctype, name, str(company or ""),
            int(tagged_by) if isinstance(tagged_by, int) else None, str(tagged_at or ""), str(source or "person"),
        )
    return DocRow(str(filename), int(uploaded_by) if isinstance(uploaded_by, int) else None, tag)


_COLUMNS = "filename, uploaded_by, erp_company, erp_doctype, erp_name, tagged_by, tagged_at, source"


def get_row(filename: str, *, db_path: Path | None = None) -> DocRow | None:
    """The table's row for ``filename``, or None. Raises on a database
    error: a caller that can't read it fails closed.

    Matched without case too: on a folder that ignores case (macOS, a
    Windows mount) ``SECRET.PDF`` opens ``Secret.pdf``, so a tagged row under
    any spelling of the name wins over an untagged exact one."""
    raws = _read(
        f"SELECT {_COLUMNS} FROM {TABLE} WHERE filename = ? COLLATE NOCASE",  # noqa: S608
        (filename,), db_path,
    )
    rows = [_row(r) for r in raws]
    tagged = [r for r in rows if r.tag is not None]
    exact = [r for r in rows if r.filename == filename]
    if tagged:
        return next((r for r in tagged if r.filename == filename), tagged[0])
    return exact[0] if exact else (rows[0] if rows else None)


# One tag, untag or upload of a document at a time (in this process), so
# none of them reads a row the other is about to change.
_doc_locks: dict[str, asyncio.Lock] = {}


def document_lock(filename: str) -> asyncio.Lock:
    """The lock that serialises tagging, untagging and uploading over
    ``filename`` (keyed without case, as ``get_row`` matches)."""
    key = filename.casefold()
    lock = _doc_locks.get(key)
    if lock is None:
        lock = _doc_locks[key] = asyncio.Lock()
    return lock


def tags(*, db_path: Path | None = None) -> dict[str, RecordTag]:
    """Every tagged document's tag, by filename. Raises on a database error:
    a caller that can't tell which documents are tagged fails closed."""
    raws = _read(
        f"SELECT {_COLUMNS} FROM {TABLE} WHERE erp_doctype IS NOT NULL AND erp_doctype != ''",  # noqa: S608
        (), db_path,
    )
    out: dict[str, RecordTag] = {}
    for raw in raws:
        row = _row(raw)
        if row.tag is not None:
            out[row.filename] = row.tag
    return out


def tagged_names(*, db_path: Path | None = None) -> frozenset[str]:
    """The names of the tagged documents. Raises on a database error."""
    return frozenset(tags(db_path=db_path))


def without_tagged(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Company-collection search hits without any whose document is tagged:
    the backstop behind the collection boundary, for a move a failure or a
    race left half done. When the tags can't be read, no hit at all."""
    if not rows:
        return rows
    try:
        tagged = {n.casefold() for n in tagged_names()}
    except Exception:
        logger.warning("record_docs: the tags couldn't be read; leaving company documents out", exc_info=True)
        return []
    return [r for r in rows if str((r.get("metadata") or {}).get("filename") or "").casefold() not in tagged]


def uploaders(*, db_path: Path | None = None) -> dict[str, int]:
    """Who uploaded each document, where it was recorded."""
    raws = _read(f"SELECT filename, uploaded_by FROM {TABLE} WHERE uploaded_by IS NOT NULL", (), db_path)  # noqa: S608
    return {str(f): int(p) for f, p in raws if isinstance(p, int)}


def documents_tagged_to(doctype: str, name: str, *, db_path: Path | None = None) -> list[RecordTag]:
    """The documents tagged to one record, the latest tagged first."""
    raws = _read(
        f"SELECT {_COLUMNS} FROM {TABLE} WHERE erp_doctype = ? AND erp_name = ? "  # noqa: S608
        "ORDER BY tagged_at DESC, filename",
        (doctype, name), db_path,
    )
    return [row.tag for row in map(_row, raws) if row.tag is not None]


def note_upload(filename: str, person_id: int | None, *, new: bool, db_path: Path | None = None) -> None:
    """Record who uploaded ``filename``. Only a new document takes its
    uploader: uploading over an existing one never makes the new uploader
    its owner, so nobody can take over, and then hide, a colleague's
    document by uploading a file of the same name. Nothing when the
    database isn't there yet (the API creates it at boot)."""
    if not (db_path or _db()).exists():
        return
    with _lock, _connect(db_path) as conn:
        if new:
            # A row left by a document deleted outside the routes is dropped
            # with its tag: a new document starts untagged.
            conn.execute(f"DELETE FROM {TABLE} WHERE filename = ?", (filename,))  # noqa: S608
            conn.execute(
                f"INSERT INTO {TABLE} (filename, uploaded_by) VALUES (?, ?)",  # noqa: S608
                (filename, person_id),
            )
        else:
            conn.execute(f"INSERT OR IGNORE INTO {TABLE} (filename) VALUES (?)", (filename,))  # noqa: S608


def _set_tag_row(tag: RecordTag, db_path: Path | None = None) -> None:
    with _lock, _connect(db_path) as conn:
        conn.execute(f"INSERT OR IGNORE INTO {TABLE} (filename) VALUES (?)", (tag.filename,))  # noqa: S608
        conn.execute(
            f"UPDATE {TABLE} SET erp_company = ?, erp_doctype = ?, erp_name = ?, tagged_by = ?, "  # noqa: S608
            "tagged_at = ?, source = ? WHERE filename = ?",
            (tag.company, tag.doctype, tag.name, tag.tagged_by, tag.tagged_at, tag.source, tag.filename),
        )


def save_tag_row(tag: RecordTag, *, db_path: Path | None = None) -> None:
    """Keep ``tag`` in the table without moving any chunks: for a document
    tagged as it is uploaded, indexed straight into its own collection."""
    _set_tag_row(tag, db_path)


def _clear_tag_row(filename: str, db_path: Path | None = None) -> None:
    with _lock, _connect(db_path) as conn:
        conn.execute(
            f"UPDATE {TABLE} SET erp_company = '', erp_doctype = NULL, erp_name = NULL, tagged_by = NULL, "  # noqa: S608
            "tagged_at = '', source = '' WHERE filename = ?",
            (filename,),
        )


def forget(filename: str, *, db_path: Path | None = None) -> None:
    """Drop ``filename``'s row: its document was deleted."""
    if not (db_path or _db()).exists():
        return
    with _lock, _connect(db_path) as conn:
        conn.execute(f"DELETE FROM {TABLE} WHERE filename = ?", (filename,))  # noqa: S608


def clear_tags(filenames: Iterable[str], *, db_path: Path | None = None) -> int:
    """Clear the tags of ``filenames`` (the demo reset's, for the documents
    it loads). Returns how many were tagged."""
    names = sorted(set(filenames))
    if not names or not (db_path or _db()).exists():
        return 0
    cleared = 0
    with _lock, _connect(db_path) as conn:
        for name in names:
            cur = conn.execute(
                f"UPDATE {TABLE} SET erp_company = '', erp_doctype = NULL, erp_name = NULL, "  # noqa: S608
                "tagged_by = NULL, tagged_at = '', source = '' WHERE filename = ? AND erp_doctype IS NOT NULL",
                (name,),
            )
            cleared += cur.rowcount or 0
    return cleared


def prune(live: Iterable[str], *, db_path: Path | None = None) -> int:
    """Drop the rows of documents no longer on disk. Returns how many."""
    keep = set(live)
    if not (db_path or _db()).exists():
        return 0
    with _lock, _connect(db_path) as conn:
        names = [str(r[0]) for r in conn.execute(f"SELECT filename FROM {TABLE}").fetchall()]  # noqa: S608
        gone = [n for n in names if n not in keep]
        for name in gone:
            conn.execute(f"DELETE FROM {TABLE} WHERE filename = ?", (name,))  # noqa: S608
    return len(gone)


def clear_all(*, db_path: Path | None = None) -> None:
    """Every row gone (a reset to an empty company)."""
    if not (db_path or _db()).exists():
        return
    with _lock, _connect(db_path) as conn:
        conn.execute(f"DELETE FROM {TABLE}")  # noqa: S608


# --------------------------------------------------------------------------- #
# The collections
# --------------------------------------------------------------------------- #


def _tag_metadata(tag: RecordTag) -> dict[str, Any]:
    return {"erp_company": tag.company, "erp_doctype": tag.doctype, "erp_name": tag.name, "type": RECORD_TYPE}


def _ids(store: Any, collection: str, filename: str) -> list[str]:
    return [cid for cid, _md in store.iter_chunk_metadata(collection, where={"filename": filename}) or []]


def _chunks(store: Any, collection: str, filename: str) -> list[tuple[str, str, dict[str, Any]]]:
    ids = _ids(store, collection, filename)
    return list(store.get_documents_by_ids(collection, ids) or []) if ids else []


def _drop(store: Any, collection: str, filename: str) -> None:
    """Every chunk of ``filename`` out of ``collection``: by id, then by its
    name for any the first pass missed."""
    ids = _ids(store, collection, filename)
    if ids and store.delete_by_ids(collection, ids) != len(ids):
        store.delete_documents(collection=collection, where={"filename": filename})


def _move(store: Any, filename: str, *, to_records: RecordTag | None) -> int:
    """Move ``filename``'s chunks into the records' collection with
    ``to_records``'s keys, or (None) back into the company's without them.
    Written first and deleted second, as the attachment migration does, so
    a crash leaves a copy for the reconcile, never no copy. Returns the
    chunks moved."""
    source, dest = (COMPANY_COLLECTION, RECORD_COLLECTION) if to_records else (RECORD_COLLECTION, COMPANY_COLLECTION)
    rows = _chunks(store, source, filename)
    if not rows:
        return 0
    metadatas: list[dict[str, Any]] = []
    for _cid, _text, md in rows:
        moved = {k: v for k, v in md.items() if k not in TAG_KEYS}
        if to_records is not None:
            moved.update(_tag_metadata(to_records))
        elif moved.get("type") == RECORD_TYPE:
            moved.pop("type")
        metadatas.append(moved)
    store.add_documents(
        texts=[text for _cid, text, _md in rows], metadatas=metadatas,
        ids=[cid for cid, _text, _md in rows], collection=dest,
    )
    _drop(store, source, filename)
    return len(rows)


def docs_dir() -> Path:
    from openexecutive.config import get_settings

    return get_settings().company_profile_path.parent / "docs"


async def index_document(
    path: Path,
    store: Any,
    *,
    domain: str | None = None,
    source_name: str | None = None,
    busy_raises: bool = False,
    tag: RecordTag | None = None,
) -> int:
    """Index a company document from disk where its tag puts it: a tagged
    one (``tag``, else the table's) in the records' collection with its tag
    on every chunk, any other in the company's. Its chunks in the other
    collection are dropped. Every path that indexes ``company/docs`` comes
    here. When the table can't be read, the document is indexed as tagged
    nowhere and kept out of the company's collection: hidden, never open."""
    from openexecutive.knowledge.loader import ingest_file

    name = source_name or path.name
    if tag is None:
        try:
            row = get_row(name)
        except Exception:
            logger.warning("record_docs: the tags couldn't be read; %r is left out of search", name, exc_info=True)
            return 0
        tag = row.tag if row is not None else None
    if tag is not None:
        written = await ingest_file(
            path=path, store=store, domain=domain, collection=RECORD_COLLECTION, source_name=name,
            extra_metadata=_tag_metadata(tag), busy_raises=busy_raises,
        )
        _drop(store, COMPANY_COLLECTION, name)
        return written
    written = await ingest_file(
        path=path, store=store, domain=domain, collection=COMPANY_COLLECTION, source_name=name,
        busy_raises=busy_raises,
    )
    # Tagged while it was being read: its chunks go where the tag puts them.
    try:
        now = get_row(name)
    except Exception:
        now = None
        logger.warning("record_docs: the tags couldn't be read again; %r is taken out of search", name, exc_info=True)
        _drop(store, COMPANY_COLLECTION, name)
        return 0
    if now is not None and now.tag is not None:
        with _lock:
            _move(store, name, to_records=now.tag)
        return written
    try:
        # A copy left in the records' collection by an untag cut short:
        # hidden there anyway, so a failure here opens nothing.
        _drop(store, RECORD_COLLECTION, name)
    except Exception:
        logger.warning("record_docs: couldn't clear %r from the records' collection", name, exc_info=True)
    return written


def drop_document(store: Any, filename: str) -> None:
    """``filename``'s chunks out of both collections (it was deleted)."""
    _drop(store, COMPANY_COLLECTION, filename)
    _drop(store, RECORD_COLLECTION, filename)


async def set_tag(
    store: Any, tag: RecordTag, *, recheck: Callable[[], Awaitable[None]] | None = None,
) -> RecordTag:
    """Tag a document: the row first, then its chunks into the records'
    collection (re-read from disk when the company's held none). The caller
    has checked who may tag it and that they read the record; ``recheck``,
    when given, runs again under the document's lock, so an upload that
    landed meanwhile is seen (it raises to refuse)."""
    async with document_lock(tag.filename):
        if recheck is not None:
            await recheck()
        return await _set_tag(store, tag)


async def _set_tag(store: Any, tag: RecordTag) -> RecordTag:
    _set_tag_row(tag)
    with _lock:
        moved = _move(store, tag.filename, to_records=tag)
        if not moved:
            # Nothing to move: retag in place, or index it from disk.
            existing = _chunks(store, RECORD_COLLECTION, tag.filename)
            if existing:
                store.add_documents(
                    texts=[t for _c, t, _m in existing],
                    metadatas=[{**{k: v for k, v in md.items() if k not in TAG_KEYS}, **_tag_metadata(tag)}
                               for _c, _t, md in existing],
                    ids=[c for c, _t, _m in existing], collection=RECORD_COLLECTION,
                )
    if not moved and not _chunks(store, RECORD_COLLECTION, tag.filename):
        path = docs_dir() / tag.filename
        if path.is_file():
            await index_document(path, store, domain="general", tag=tag)
    return tag


async def remove_tag(
    store: Any, filename: str, *, recheck: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Untag a document: the row first, then its chunks back into the
    company's collection (re-read from disk when the records' held none).
    The record check's cached answers for its record are dropped.
    ``recheck`` runs under the lock first, as for ``set_tag``."""
    async with document_lock(filename):
        if recheck is not None:
            await recheck()
        await _remove_tag(store, filename)


async def _remove_tag(store: Any, filename: str) -> None:
    try:
        was = get_row(filename)
    except Exception:
        was = None
    _clear_tag_row(filename)
    with _lock:
        moved = _move(store, filename, to_records=None)
    if not moved and not _chunks(store, COMPANY_COLLECTION, filename):
        path = docs_dir() / filename
        if path.is_file():
            await index_document(path, store, domain="general", tag=None)
    try:
        from openexecutive.knowledge import record_check

        if was is not None and was.tag is not None:
            record_check.forget_record(was.tag.doctype, was.tag.name)
        else:
            record_check.clear_cache()
    except Exception:
        logger.debug("record_docs: the check's cache couldn't be dropped", exc_info=True)


def new_tag(filename: str, doctype: str, name: str, *, company: str, by: int | None, source: str = "person") -> RecordTag:
    """A tag as it is kept, stamped now (UTC)."""
    return RecordTag(
        filename, doctype, name, company, by,
        datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        source if source in TAG_SOURCES else "person",
    )


async def reconcile(store: Any, docs: Path, tagged: dict[str, RecordTag] | None = None) -> tuple[int, int]:
    """The boot's repair, after ``loader.reconcile_company_docs``: every
    tagged document's chunks moved out of the company collection into the
    records' (a tag whose move didn't finish), any tagged document with no
    chunks there indexed into it, and the records' chunks of a document that
    is no longer tagged (an untag whose move didn't finish) or no longer on
    disk moved back or dropped. Returns ``(moved, indexed)``."""
    if not docs.is_dir():
        return 0, 0
    if tagged is None:
        tagged = tags()
    live = {p.name for p in docs.iterdir() if p.is_file() and not p.name.startswith(".")}
    moved = indexed = 0
    in_company = {
        str(md.get("filename")) for _cid, md in store.iter_chunk_metadata(COMPANY_COLLECTION)
        if isinstance(md.get("filename"), str)
    }
    in_records: dict[str, dict[str, Any]] = {}
    for _cid, md in store.iter_chunk_metadata(RECORD_COLLECTION):
        name = md.get("filename")
        if isinstance(name, str):
            in_records.setdefault(name, md)
    for name, tag in sorted(tagged.items()):
        if name in in_company:
            with _lock:
                moved += _move(store, name, to_records=tag)
        md = in_records.get(name)
        if md is not None and tuple(md.get(k) for k in TAG_KEYS[1:]) != (tag.doctype, tag.name):
            # Chunks under another record's keys (a retag cut short).
            with _lock:
                existing = _chunks(store, RECORD_COLLECTION, name)
                store.add_documents(
                    texts=[t for _c, t, _m in existing],
                    metadatas=[{**{k: v for k, v in m.items() if k not in TAG_KEYS}, **_tag_metadata(tag)}
                               for _c, _t, m in existing],
                    ids=[c for c, _t, _m in existing], collection=RECORD_COLLECTION,
                )
        if name in live and name not in in_company and name not in in_records:
            try:
                if await index_document(docs / name, store, domain="general", tag=tag):
                    indexed += 1
            except Exception:
                logger.exception("record_docs: index failed: %s", name)
    for name in sorted(set(in_records) - set(tagged)):
        with _lock:
            if name in live:
                moved += _move(store, name, to_records=None)
            else:
                _drop(store, RECORD_COLLECTION, name)
    return moved, indexed
