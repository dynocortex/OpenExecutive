"""Share a document by link: one read-only page anyone holding the link can
open, with no sign-in (the Documents page's **Share by link**).

A share is one row per document (``artifact_shares``, in the alerts store's
database, beside the drafted documents): the document's composite id (``artifact_records``), an
unguessable key (``secrets.token_urlsafe``, 192 bits) and who shared it.
The link is ``public_path(key)`` on the app's own address.

* **That one version.** A link opens the exact document it was made for. A
  revised version is a new document (``supersedes_id``) and needs its own
  share, so a link never starts showing text its sharer has not seen.
* **Who may share.** The person the document belongs to, and the principal
  for the team's documents (``may_share``); always only a document they can
  open. A link into another app (``format == "link"``) keeps that app's own
  sharing and is never shared here.
* **Stop is at once.** ``stop_share`` deletes the row; the next open of the
  link answers not found. Deleting the document stops it too. While the
  document is archived the link answers not found, and it works again on
  restore.
* **It ends with its sharer.** A link only opens while the person who shared
  it is still on the team and could still open and share the document
  themselves. The first open after that deletes it (``load_shared``), so it
  never comes back if they return, and sharing the document again makes a
  new link (``share``).
* **On the record.** Sharing and stopping each write an audit row
  (``document_shared`` / ``document_share_stopped``), private to the person
  the document belongs to (the team's: visible as the team's).
* **A switch for the whole install.** ``SHARE_LINKS_ENABLED`` off
  (``links_on``): ``share`` refuses (``SHARE_LINKS_OFF``), ``load_shared``
  answers not found for every key, and the Documents page offers no Share
  by link. Rows are kept, so the links work again when it is turned on.
* **Nothing else leaks.** ``load_shared`` returns the one record; the public
  route turns it into the title, kind and text only, never who made it,
  which workflow, or any id.
"""
from __future__ import annotations

import logging
import re
import secrets
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Literal

from openexecutive.alerts.store import _get_conn
from openexecutive.orchestrator.artifact_records import (
    ArtifactNotFound,
    ArtifactRecord,
    MalformedArtifactId,
    Viewer,
    load_artifact,
    parse_artifact_id,
)

logger = logging.getLogger(__name__)

# What a key looks like: token_urlsafe(24) is 32 URL-safe characters. The
# public route refuses anything else before touching the database.
KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{32}")
_KEY_BYTES = 24


SHARE_LINKS_OFF = "Sharing by link is turned off on this workspace."


def links_on() -> bool:
    """Whether share links are on for this install (``SHARE_LINKS_ENABLED``)."""
    from openexecutive.config import get_settings

    return bool(get_settings().share_links_enabled)


def state_line() -> str:
    """The API's start-up line for the switch: "share links: on" or "share
    links: off", with no other setting in it."""
    return "share links: on" if links_on() else "share links: off"


# Its own logger, held at INFO, so the start-up line is written whatever
# LOG_LEVEL is: it goes out through the "openexecutive" logger's handler
# (propagation doesn't check the parent's level).
STATE_LOGGER = "openexecutive.share_links"


def log_state() -> None:
    """Write ``state_line`` once, at INFO, whatever ``LOG_LEVEL`` is."""
    state_logger = logging.getLogger(STATE_LOGGER)
    state_logger.setLevel(logging.INFO)
    state_logger.info(state_line())


class ShareRefused(ValueError):
    """The document can't be shared by link (a link into another app, or an
    archived one). The message is plain words for the page."""


def initialize_db() -> None:
    """Make the table. Only sharing does this; the reads (the list page, a
    public open) never write, and a missing table means no links yet."""
    with _get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS artifact_shares (
                artifact_id  TEXT PRIMARY KEY,
                share_key    TEXT NOT NULL UNIQUE,
                shared_by    INTEGER,
                created_at   TEXT NOT NULL
            )
            """
        )


def _no_table(exc: sqlite3.OperationalError) -> bool:
    return "no such table" in str(exc)


def public_path(key: str) -> str:
    """Where a share opens, relative to the app's own address."""
    return f"/shared/{key}"


def may_share(rec: ArtifactRecord, viewer: Viewer) -> bool:
    """Whether ``viewer`` (who can already open ``rec``) may share it: its
    owner, or the principal for one with no owner (the team's, or the
    principal's own drafts). Never a link into another app, and never a
    demo person: they may read their own documents, not share them."""
    if rec.format == "link":
        return False
    if viewer.person_id is None or viewer.demo:
        return False
    if rec.owner_person_id is None:
        return viewer.is_principal
    return rec.owner_person_id == viewer.person_id


def share_keys(artifact_ids: Iterable[str]) -> dict[str, str]:
    """``{artifact id: key}`` for those of ``artifact_ids`` that are shared."""
    ids = list(dict.fromkeys(artifact_ids))
    if not ids:
        return {}
    found: dict[str, str] = {}
    # SQLite caps bound parameters; the list page holds at most a few hundred.
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        try:
            with _get_conn() as conn:
                rows = conn.execute(
                    "SELECT artifact_id, share_key FROM artifact_shares "
                    f"WHERE artifact_id IN ({', '.join('?' * len(chunk))})",
                    chunk,
                ).fetchall()
        except sqlite3.OperationalError as exc:
            if _no_table(exc):
                return {}
            raise
        found.update({r["artifact_id"]: r["share_key"] for r in rows})
    return found


ERP_SHARE_REFUSAL = "A document made from ERP data stays in the app: it isn't shared by link."


def erp_attach_refusal(artifact_id: str) -> str:
    """What an email told it can't attach ``artifact_id`` (``built_on_erp``)
    hears: it stays in the app as it does for a link, and it points at what
    works, never at pasting it into the email."""
    return (
        f"{artifact_id} was made from ERP data, and a document made from ERP data stays in the app: it is never "
        "emailed as a file. Tell the person they can download it from their Documents page and send it "
        "themselves; don't paste it into the email instead"
    )

_ERP_READS_TABLE = "artifact_erp_read_marks"


def mark_drafted_on_erp(external_id: str) -> None:
    """Record that the drafted document with ``external_id`` (its alert row's
    own id, known before the row is written) comes from a conversation that
    read ERPNext (``audit.erpnext_reads``): its text may restate what the
    asker alone could see, so it is never shared by link. Written before the
    document, so it never exists unmarked. Raises when it can't be recorded."""
    with _get_conn() as conn:
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS {_ERP_READS_TABLE} ("  # noqa: S608 — constant table name
            "external_id TEXT PRIMARY KEY, marked_at TEXT NOT NULL)"
        )
        conn.execute(
            f"INSERT OR IGNORE INTO {_ERP_READS_TABLE} (external_id, marked_at) VALUES (?, ?)",  # noqa: S608
            (external_id, datetime.now(UTC).isoformat()),
        )


def drafted_on_erp(artifact_id: str) -> bool:
    """Whether document ``artifact_id`` carries that mark. A workflow run's
    document (``run:``) does when ERPNext was read outside someone's own turn
    while it ran, or when that can't be told (``audit.erpnext_reads
    .run_read_erpnext``). Raises on a database error, so a caller can fail
    closed; no table yet is no."""
    if artifact_id.startswith("run:"):
        from openexecutive.audit.erpnext_reads import run_read_erpnext

        return run_read_erpnext(artifact_id.split(":", 1)[1])
    if not artifact_id.startswith("alert:"):
        return False
    from openexecutive.alerts.store import get_alert

    alert = get_alert(int(artifact_id.split(":", 1)[1]))
    if alert is None or not alert.external_id:
        return False
    try:
        with _get_conn() as conn:
            row = conn.execute(
                f"SELECT 1 FROM {_ERP_READS_TABLE} WHERE external_id = ?", (alert.external_id,)  # noqa: S608
            ).fetchone()
    except sqlite3.OperationalError as exc:
        if _no_table(exc):
            return False
        raise
    return row is not None


def _erp_state(artifact_id: str) -> bool | None:
    """Whether ``artifact_id`` was made from ERP data, or None when that
    couldn't be read just now."""
    try:
        from openexecutive.orchestrator.erp_files import made_from_erp

        return made_from_erp(artifact_id) or drafted_on_erp(artifact_id)
    except Exception:
        logger.warning("artifact_shares: couldn't tell whether %s was made from ERP data", artifact_id, exc_info=True)
        return None


def built_on_erp(artifact_id: str) -> bool:
    """Whether ``artifact_id`` was made from ERP data: ERP files or an ERP
    job (``orchestrator.erp_files``), drafted in a conversation that read
    ERPNext, or a workflow run's (``drafted_on_erp``). Such a document stays
    in the app: never shared by link, and never attached to an email
    (``mcp_gateway._expand_artifact_entries``, ``reply_card_tools``). Never
    raises: an error is yes."""
    return _erp_state(artifact_id) is not False


def share(composite_id: str, *, viewer: Viewer) -> str:
    """Share the document by link (or answer the link it already has) and
    return its key. ``ArtifactNotFound`` when ``viewer`` can't open it or
    may not share it, ``ShareRefused`` when it can't be shared."""
    rec = load_artifact(composite_id, viewer=viewer)
    if not may_share(rec, viewer):
        if rec.format == "link":
            raise ShareRefused("This one lives in another app. Share it from there.")
        raise ArtifactNotFound(f"Artifact {composite_id!r} not found")
    if not links_on():
        logger.info("artifact share refused: share links are off (artifact %s)", rec.id)
        raise ShareRefused(SHARE_LINKS_OFF)
    if rec.archived_at is not None:
        raise ShareRefused("Restore it first to share it.")
    if built_on_erp(rec.id):
        raise ShareRefused(ERP_SHARE_REFUSAL)
    initialize_db()
    with _get_conn() as conn:
        # Holds the write lock from the read on, so two shares at once (a
        # double click) can't both insert: the second waits, then answers
        # the first one's key.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT share_key, shared_by FROM artifact_shares WHERE artifact_id = ?", (rec.id,)
        ).fetchone()
        if row is not None and row["shared_by"] == viewer.person_id:
            return str(row["share_key"])
        # Someone else's link (a principal before this one): it no longer
        # counts, and this share is a new link.
        conn.execute("DELETE FROM artifact_shares WHERE artifact_id = ?", (rec.id,))
        key = secrets.token_urlsafe(_KEY_BYTES)
        conn.execute(
            "INSERT INTO artifact_shares (artifact_id, share_key, shared_by, created_at) "
            "VALUES (?, ?, ?, ?)",
            (rec.id, key, viewer.person_id, datetime.now(UTC).isoformat()),
        )
    logger.info("artifact share created (artifact %s)", rec.id)
    _audit("document_shared", f"Shared a document by link: {rec.title}", rec, viewer)
    return key


def stop_share(composite_id: str, *, viewer: Viewer) -> bool:
    """Take the document's link down. True when there was one.
    ``ArtifactNotFound`` when ``viewer`` can't open it or may not share it.

    The principal may stop any link, also on a document only its owner can
    open (a teammate's draft or run), so no link is ever left that nobody can
    take down: that one goes by its id alone, without opening the document,
    and its audit row names no title."""
    try:
        rec = load_artifact(composite_id, viewer=viewer)
    except ArtifactNotFound:
        if not viewer.is_principal:
            raise
        parse_artifact_id(composite_id)
        sharer = _link_sharer(composite_id)
        if sharer is None or not forget(composite_id):
            raise
        _audit_unopened(composite_id, sharer, viewer)
        return True
    if not may_share(rec, viewer) and not (viewer.is_principal and rec.format != "link"):
        raise ArtifactNotFound(f"Artifact {composite_id!r} not found")
    stopped = forget(rec.id)
    if stopped:
        _audit("document_share_stopped", f"Stopped sharing a document by link: {rec.title}", rec, viewer)
    return stopped


def live_links() -> list[dict[str, Any]]:
    """Every share link there is, for the principal to stop any of them:
    the document's id, who shared it and when. No title or body: the
    principal can't open a teammate's own document, and this list doesn't
    either."""
    try:
        with _get_conn() as conn:
            rows = conn.execute(
                "SELECT artifact_id, shared_by, created_at FROM artifact_shares ORDER BY created_at DESC"
            ).fetchall()
    except sqlite3.OperationalError as exc:
        if _no_table(exc):
            return []
        raise
    return [
        {"id": str(r["artifact_id"]), "shared_by": r["shared_by"], "created_at": r["created_at"]}
        for r in rows
    ]


def forget(artifact_id: str) -> bool:
    """Drop a document's link, whoever shared it (the document is being
    deleted). True when there was one."""
    try:
        with _get_conn() as conn:
            cur = conn.execute("DELETE FROM artifact_shares WHERE artifact_id = ?", (artifact_id,))
            return cur.rowcount > 0
    except sqlite3.OperationalError as exc:
        if _no_table(exc):
            return False
        raise


def load_shared(key: str) -> ArtifactRecord | None:
    """The document a link opens, or None: share links turned off, a key of
    the wrong shape, no such link, a document gone or archived, or a sharer who could no longer
    open or share it."""
    if not links_on() or not KEY_PATTERN.fullmatch(key or ""):
        return None
    try:
        with _get_conn() as conn:
            row = conn.execute(
                "SELECT artifact_id, shared_by FROM artifact_shares WHERE share_key = ?", (key,)
            ).fetchone()
    except sqlite3.OperationalError as exc:
        if _no_table(exc):
            return None
        raise
    if row is None or row["shared_by"] is None:
        return None
    artifact_id = str(row["artifact_id"])
    erp = _erp_state(artifact_id)
    if erp is None:
        # Couldn't be read just now: not this time, but the link stays.
        return None
    if erp:
        # Made from ERP data after it was shared: the link stops working.
        forget(artifact_id)
        return None
    sharer = _sharer(int(row["shared_by"]))
    if sharer is None:
        # The People list couldn't be read just now: not this time, but
        # the link stays.
        return None
    if sharer is False:
        forget(artifact_id)
        return None
    if sharer.demo:
        # Shared before its sharer joined the demo list: paused while they
        # are on it (a demo person shares nothing), back if they leave it.
        return None
    try:
        parse_artifact_id(artifact_id)
        rec = load_artifact(artifact_id, viewer=sharer)
    except (ArtifactNotFound, MalformedArtifactId):
        # Gone, or the sharer can't open it any more: the link ends.
        forget(artifact_id)
        return None
    if not may_share(rec, sharer):
        forget(artifact_id)
        return None
    if rec.archived_at is not None:
        # Paused while archived; it opens again on restore.
        return None
    return rec


def _audit(event_type: str, summary: str, rec: ArtifactRecord, viewer: Viewer) -> None:
    """An audit row for a share or a stop, private to the document's owner
    when it has one. Never fails the share."""
    try:
        from openexecutive.audit import log_event

        log_event(
            event_type,
            summary[:200],
            actor="user",
            details={"artifact_id": rec.id, "by_person_id": viewer.person_id},
            private=rec.owner_person_id is not None,
            private_to_person=rec.owner_person_id,
        )
    except Exception:
        logger.warning("artifact shares: couldn't write the audit row", exc_info=True)


def _link_sharer(artifact_id: str) -> int | None:
    """Who shared the document's link, or None when it has none."""
    try:
        with _get_conn() as conn:
            row = conn.execute(
                "SELECT shared_by FROM artifact_shares WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
    except sqlite3.OperationalError as exc:
        if _no_table(exc):
            return None
        raise
    return None if row is None or row["shared_by"] is None else int(row["shared_by"])


def _audit_unopened(artifact_id: str, sharer: int, viewer: Viewer) -> None:
    """The audit row for the principal stopping a link on a document they
    can't open: its id, no title, private to the person who shared it."""
    try:
        from openexecutive.audit import log_event

        log_event(
            "document_share_stopped",
            "Stopped a document's share link",
            actor="user",
            details={"artifact_id": artifact_id, "by_person_id": viewer.person_id},
            private=True,
            private_to_person=sharer,
        )
    except Exception:
        logger.warning("artifact shares: couldn't write the audit row", exc_info=True)


def _sharer(person_id: int) -> Viewer | Literal[False] | None:
    """The sharer as a viewer, from one read of the People list: False when
    they have left the team, None when the list can't be read right now (a
    busy database), which never ends a link."""
    from openexecutive.people.store import get_person

    try:
        person = get_person(person_id)
    except Exception:
        logger.warning("shares: couldn't read the People list", exc_info=True)
        return None
    if person is None or not person.active:
        return False
    is_principal = bool(person.is_principal)
    return Viewer(
        person_id=person_id,
        is_principal=is_principal,
        demo=bool(getattr(person, "demo", False)) and not is_principal,
    )


__all__ = [
    "KEY_PATTERN",
    "ShareRefused",
    "built_on_erp",
    "erp_attach_refusal",
    "drafted_on_erp",
    "forget",
    "mark_drafted_on_erp",
    "initialize_db",
    "live_links",
    "load_shared",
    "may_share",
    "public_path",
    "share",
    "share_keys",
    "stop_share",
]
