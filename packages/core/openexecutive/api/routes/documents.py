from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from openexecutive.api.models import (
    CompanyDocContent,
    DocumentUploadResponse,
    SyncedDocContent,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# Every type ``knowledge.loader.extract_text_from_file`` reads (legacy binary
# .xls is left out: openpyxl reads only .xlsx/.xlsm).
ALLOWED_EXTENSIONS = {".pdf", ".docx", ".doc", ".xlsx", ".xlsm", ".csv", ".md", ".txt"}
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
# The upload is copied to its staging file this many bytes at a time, so the
# process never holds a whole (up to 50 MB) document in memory.
_COPY_CHUNK_BYTES = 1024 * 1024
_ALERT_EXCERPT_BYTES = 8000


async def _stage_upload(file: UploadFile, suffix: str) -> Path:
    """Copy the upload to a temp file in pieces and return its path.

    Raises 413 as soon as it passes ``MAX_UPLOAD_BYTES``, removing the
    partial copy."""
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            size = 0
            while chunk := await file.read(_COPY_CHUNK_BYTES):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="File too large (max 50MB)")
                tmp.write(chunk)
        except BaseException:
            tmp.close()
            tmp_path.unlink(missing_ok=True)
            raise
    return tmp_path


def unreadable_document_error(name: str, exc: Exception) -> HTTPException:
    """422 for a document its parser could not read, in words a person can
    act on; 503 when every parser was busy and the file was never tried.
    Only the exception's type is logged: its message can quote the file."""
    from openexecutive.knowledge.isolated import IsolatedError, ParserBusy, WorkerStopped

    kind = exc.kind if isinstance(exc, IsolatedError) else type(exc).__name__
    logger.warning("documents: could not read %r (%s)", name, kind)
    if isinstance(exc, ParserBusy):
        return HTTPException(
            status_code=503,
            detail="Documents are being read right now. Try again in a minute.",
            headers={"Retry-After": "30"},
        )
    if isinstance(exc, WorkerStopped):
        reason = "it is too large or took too long to read"
    elif kind == "LegacyWordDocument":
        reason = "it is an old Word .doc file. Save it as .docx and upload it again"
    else:
        reason = "the file may be damaged, or not the type its name says"
    return HTTPException(status_code=422, detail=f"Could not read {name}: {reason}.")


def _read_head(path: Path, size: int) -> bytes:
    with path.open("rb") as f:
        return f.read(size)


# ---------------------------------------------------------------------------
# Documents tagged to an ERP record (knowledge/record_docs.py). A tagged
# document is listed, opened, deleted or uploaded over only for someone who
# may read its record, checked as them (knowledge/record_check.py); to anyone
# else it is not there: the same 404 as a document that doesn't exist. Only
# its uploader or the principal tags or untags it, verified as themselves.
# ---------------------------------------------------------------------------

_NOT_FOUND = "Document not found"
_TAGS_UNREADABLE = "Documents can't be listed right now. Try again in a moment."


def _own_page(request: Request | None) -> bool:
    """Whether this app's own pages made the request (no Sec-Fetch-Site, or
    one a page of this app sends), as GET /today's ``_queue_for`` decides. A
    record check runs only then: a cross-site GET with the person's cookie
    is answered as if every tagged document were hidden, so it never makes
    the ERP read, or the gateway's row a refused one writes."""
    if request is None:
        return False
    from openexecutive.api.main import _OWN_PAGE_FETCH_SITES

    site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    return not site or site in _OWN_PAGE_FETCH_SITES


def _viewer(request: Request | None) -> Any:
    """Who this request checks records as (``record_check.request_viewer``),
    or None: also None for a request no page of this app made."""
    if request is None or not _own_page(request):
        return None
    from openexecutive.knowledge.record_check import request_viewer

    return request_viewer(request)


def _row_of(filename: str) -> Any:
    from openexecutive.knowledge import record_docs

    try:
        return record_docs.get_row(filename)
    except Exception:
        logger.warning("documents: the tags couldn't be read", exc_info=True)
        raise HTTPException(status_code=503, detail=_TAGS_UNREADABLE) from None


async def _may_read_tagged(viewer: Any, tag: Any) -> bool:
    """Whether ``viewer`` may read ``tag``'s record: never with the switch
    off, never without a verified viewer."""
    from openexecutive.knowledge import record_check, record_docs

    if viewer is None or tag is None or not record_docs.switch_on():
        return False
    return await record_check.may_read(viewer, tag.doctype, tag.name)


def _may_tag(viewer: Any, row: Any) -> bool:
    """Whether ``viewer`` may tag or untag a document: its uploader, or the
    principal. A document from before uploads were recorded has no
    uploader, so only the principal may."""
    if viewer is None:
        return False
    if viewer.principal:
        return True
    uploaded_by = getattr(row, "uploaded_by", None)
    return uploaded_by is not None and uploaded_by == viewer.person_id


def _audit_tag(event: str, summary: str, viewer: Any, filename: str, doctype: str, request: Request) -> None:
    """One row per tag and untag, the tagger's own: the file's name, the
    DocType and who did it, never the record's name. The principal reads a
    teammate's as the action only (api.routes.audit._redact)."""
    from openexecutive.api import caller as api_caller
    from openexecutive.audit import log_event

    log_event(
        event,
        summary,
        actor=api_caller.actor(request),
        details={"filename": filename[:200], "doctype": doctype, "by": viewer.person_id},
        private_to_person=viewer.person_id,
    )


async def _refuse_standing_link(viewer: Any, path: Path, detail: str) -> None:
    """403 to anyone but the principal when ``path`` is a standing rule."""
    if not viewer.principal and await asyncio.to_thread(_is_standing_file, path):
        raise HTTPException(status_code=403, detail=detail)


def _is_standing_file(path: Path) -> bool:
    from openexecutive.knowledge.standing_rules import standing_file

    return standing_file(path)


def _audit_standing(event: str, summary: str, filename: str, request: Request | None) -> None:
    """One row per delete or replacement of a standing rule (the owner's
    alone): it reached every person's turn, so its going is on the record."""
    from openexecutive.api import caller as api_caller
    from openexecutive.audit import log_event

    log_event(event, summary, actor=api_caller.actor(request), details={"filename": filename[:200]})


def _tag_out(tag: Any) -> dict[str, Any]:
    return {
        "doctype": tag.doctype,
        "name": tag.name,
        "company": tag.company,
        "tagged_at": tag.tagged_at,
        "source": tag.source,
    }


async def _requested_tag(
    erp_doctype: str, erp_name: str, viewer: Any
) -> tuple[str, str, str] | None:
    """The record an upload asks to be tagged to, checked: ``(doctype,
    name, company)``, or None when none was asked. 400 for a DocType or name
    that can't be one, 404 when ``viewer`` may not read it (the same for one
    that doesn't exist), 409 while tags are off, 403 for no verified viewer."""
    from openexecutive.knowledge import record_check, record_docs

    if not erp_doctype and not erp_name:
        return None
    if erp_doctype not in record_docs.TAG_DOCTYPES or not record_docs.valid_record_name(erp_name):
        raise HTTPException(status_code=400, detail="Choose a record from the list.")
    if not record_docs.switch_on():
        raise HTTPException(status_code=409, detail="Linking documents to ERP records is off here.")
    if viewer is None:
        raise HTTPException(status_code=403, detail="Only a signed-in person can link a document to a record.")
    found = await record_check.readable(viewer, erp_doctype, [erp_name])
    if erp_name not in found:
        raise HTTPException(status_code=404, detail="That record wasn't found in the ERP.")
    return erp_doctype, erp_name, found[erp_name]


@router.post("/documents", response_model=DocumentUploadResponse)
async def upload_document(
    file: UploadFile,
    # `Form(...)` (not a bare default) so FastAPI reads `domain` from the
    # multipart body the UI sends. A bare `domain: str = "general"` is parsed
    # as a query param, so the form field is dropped and every upload lands
    # under "general" — invisible to domain-filtered specialist retrieval.
    domain: str = Form("general"),
    # A record to tag the new document to (knowledge/record_docs.py): both or
    # neither, and only for its uploader, who must be able to read it.
    erp_doctype: str = Form(""),
    erp_name: str = Form(""),
    request: Request = None,  # type: ignore[assignment]
) -> DocumentUploadResponse:
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided")

    # Strip directory components to prevent path traversal (e.g. "../../etc/passwd.md")
    safe_filename = Path(file.filename).name
    if not safe_filename or safe_filename.startswith("."):
        raise HTTPException(status_code=400, detail="Invalid filename")

    ext = Path(safe_filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type: {ext}. Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
        )

    # Reject an unknown domain rather than indexing under it. Specialist
    # retrieval filters on these exact values, so a typo ("finanace") would
    # return 200 and then make the document permanently unretrievable — a
    # silent, delayed failure with no way to notice it from the API.
    from openexecutive.knowledge.loader import UPLOAD_DOMAINS

    if domain not in UPLOAD_DOMAINS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown domain: {domain}. Allowed: {', '.join(sorted(UPLOAD_DOMAINS))}",
        )

    if safe_filename != safe_filename.strip(". ") or ":" in safe_filename:
        # A name a Windows folder would read as another one ("a.pdf.",
        # "a.pdf::$DATA") never reaches the docs folder.
        raise HTTPException(status_code=400, detail="Invalid filename")
    from openexecutive.knowledge import record_docs

    # One tag, untag or upload of this name at a time.
    async with record_docs.document_lock(safe_filename):
        return await _upload_checked(file, domain, erp_doctype, erp_name, request, safe_filename, ext)


async def _upload_checked(
    file: UploadFile, domain: str, erp_doctype: str, erp_name: str, request: Request,
    safe_filename: str, ext: str,
) -> DocumentUploadResponse:
    """``POST /documents`` once no tag or untag of the same name can run
    beside it: the tag checks, then the upload."""
    from openexecutive.config import get_settings as _settings
    from openexecutive.knowledge import record_docs

    docs_path = _settings().company_profile_path.parent / "docs" / safe_filename
    existed = docs_path.exists()
    row = _row_of(safe_filename)
    current = row.tag if row is not None else None
    asked = bool(erp_doctype or erp_name)
    # Who uploads, verified as themselves (record_check.request_viewer): only
    # they are kept as its uploader, so only they (or the principal) may tag
    # it later. An upload nobody is verified for has no uploader.
    viewer = await asyncio.to_thread(_viewer, request)
    if current is not None and not (await _may_read_tagged(viewer, current) and _may_tag(viewer, row)):
        # Uploading over a tagged document takes someone who may read its
        # record, and its uploader or the principal. To anyone else it is a
        # name that can't be used, never a document they learn about.
        raise HTTPException(
            status_code=403,
            detail="A document with this name can't be replaced. Rename the file and upload it again.",
        )
    # A standing rule reaches every person's turn, and only the owner adds
    # one, so only the owner replaces one: anyone else's upload over it would
    # take the flag off, or put their own words in its place.
    from openexecutive.api.routes.people import caller_is_principal

    replacing_rule = existed and await asyncio.to_thread(_is_standing_file, docs_path)
    if replacing_rule and not caller_is_principal(request):
        raise HTTPException(status_code=403, detail="Only the account owner can replace a standing rule.")
    # Uploading over any document replaces it for everyone, as a delete does:
    # its uploader's or the principal's (``_deleter``).
    replaced_by: int | None = None
    if existed:
        may_replace, replaced_by = await asyncio.to_thread(_deleter, request, viewer, row)
        if not may_replace:
            raise HTTPException(
                status_code=403,
                detail="Only the person who uploaded this document, or the owner, can replace it. "
                "Rename the file and upload it again.",
            )
    if asked and existed and not _may_tag(viewer, row):
        raise HTTPException(
            status_code=403, detail="Only the person who uploaded this document, or the owner, can link it.",
        )
    wanted = await _requested_tag(erp_doctype, erp_name, viewer)
    tag = current
    if wanted is not None:
        tag = record_docs.new_tag(
            safe_filename, wanted[0], wanted[1], company=wanted[2],
            by=viewer.person_id if viewer is not None else None,
        )

    tmp_path = await _stage_upload(file, ext)

    # A standing rule (knowledge.standing_rules) reaches every person's turn,
    # so only the owner may add one; anyone else's flag is refused.
    if ext in (".md", ".markdown", ".txt"):
        from openexecutive.knowledge.standing_rules import (
            HEAD_BYTES,
            is_standing,
            split_front_matter,
        )

        front = (await asyncio.to_thread(_read_head, tmp_path, HEAD_BYTES)).decode("utf-8", errors="replace")
        if is_standing(split_front_matter(front)[0]) and not caller_is_principal(request):
            tmp_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=403,
                detail="Only the account owner can add a standing rule (front matter always: true).",
            )

    try:
        from openexecutive.config import get_settings
        from openexecutive.knowledge.isolated import IsolatedError
        from openexecutive.knowledge.store import ChromaDBStore

        settings = get_settings()
        store = (
            request.app.state.store
            if request and hasattr(request.app.state, "store")
            else ChromaDBStore(persist_directory=settings.vector_store_path)
        )

        # Who uploaded it (a new document only), before it is indexed. A tag
        # asked for here is kept only once its chunks are in their own
        # collection (below), so a failed upload never leaves a tagged row
        # over text that is still in the company's collection.
        uploader = viewer.person_id if viewer is not None else None
        try:
            await asyncio.to_thread(record_docs.note_upload, safe_filename, uploader, new=not existed)
        except Exception:
            logger.warning("documents: the upload's row couldn't be written", exc_info=True)
            raise HTTPException(status_code=503, detail="The document couldn't be added right now.") from None
        # `source_name` — NOT tmp_path.name. The temp file is only a staging
        # buffer so the PDF/DOCX extractors have a real path to open; the
        # document's identity is the name the user uploaded it under. Deriving
        # identity from the random temp name instead gives every re-upload
        # fresh chunk ids (so the id-keyed upsert never collides and the
        # collection grows without bound) and stores a `filename` that the
        # DELETE endpoint below can never match. Indexed where its tag puts
        # it (knowledge/record_docs.py).
        try:
            chunks_indexed = await record_docs.index_document(
                tmp_path,
                store,
                domain=domain,
                source_name=safe_filename,
                busy_raises=True,
                tag=tag,
            )
        except IsolatedError as exc:
            # A Word/Excel parse that failed, died or ran out of time, or any
            # file every parser was too busy to try (a PDF otherwise never
            # raises: it comes back empty, with a note).
            if not existed:
                await asyncio.to_thread(record_docs.forget, safe_filename)
            raise unreadable_document_error(safe_filename, exc) from exc
        if wanted is not None and tag is not None:
            try:
                await asyncio.to_thread(record_docs.save_tag_row, tag)
            except Exception:
                logger.warning("documents: the upload's tag couldn't be kept", exc_info=True)
                record_docs.drop_document(store, safe_filename)
                if not existed:
                    await asyncio.to_thread(record_docs.forget, safe_filename)
                raise HTTPException(status_code=503, detail="The document couldn't be added right now.") from None

        company_docs_dir = settings.company_profile_path.parent / "docs"
        company_docs_dir.mkdir(parents=True, exist_ok=True)
        dest = company_docs_dir / safe_filename
        await asyncio.to_thread(shutil.copyfile, tmp_path, dest)
        if replacing_rule:
            _audit_standing("standing_rule_replaced", "Replaced a standing rule", safe_filename, request)
        elif existed:
            _audit_document("document_replaced", "Replaced a company document", safe_filename, replaced_by, request)
        if wanted is not None and tag is not None and viewer is not None:
            _audit_tag("record_tag_set", "Linked a document to an ERP record", viewer, safe_filename, tag.doctype, request)

        # Fire the proactive-alerts pipeline. Body is a best-effort excerpt
        # for triage context; PDFs/docx won't decode cleanly and that's fine —
        # the triage prompt still sees source, title, and domain. Never for a
        # document tagged to an ERP record: an alert would show its name and
        # words to people who may not read that record.
        try:
            if tag is not None:
                raise _NoAlert
            from openexecutive.alerts.models import AlertEvent
            from openexecutive.alerts.pipeline import schedule_evaluation

            excerpt = ""
            if ext in {".md", ".txt", ".csv"}:
                head = await asyncio.to_thread(_read_head, tmp_path, _ALERT_EXCERPT_BYTES)
                excerpt = head.decode("utf-8", errors="replace")
            else:
                excerpt = f"Newly ingested {ext} document: {safe_filename} (domain: {domain})"

            schedule_evaluation(
                AlertEvent(
                    source="document",
                    external_id=safe_filename,
                    title=safe_filename,
                    body=excerpt,
                )
            )
        except _NoAlert:
            pass
        except Exception:
            # Never let an alert failure 500 the upload.
            import logging

            logging.getLogger(__name__).exception(
                "Failed to schedule alert evaluation for document upload"
            )

    finally:
        tmp_path.unlink(missing_ok=True)

    return DocumentUploadResponse(
        filename=safe_filename,
        chunks_indexed=chunks_indexed,
        domain=domain,
        status="indexed",
    )


class _NoAlert(Exception):
    """No alert for this upload."""


def _store(request: Request | None) -> Any:
    from openexecutive.config import get_settings
    from openexecutive.knowledge.store import ChromaDBStore

    if request is not None and hasattr(request.app.state, "store"):
        return request.app.state.store
    return ChromaDBStore(persist_directory=get_settings().vector_store_path)


def _upload_domains(store: Any) -> dict[str, str]:
    """filename → domain for uploaded documents, from their chunks' metadata.

    The domain is only a label on the list; a store that cannot be read
    leaves the list untagged rather than failing it.
    """
    from openexecutive.knowledge.store import ChromaDBStore

    domains: dict[str, str] = {}
    try:
        rows = store.iter_chunk_metadata(ChromaDBStore.COMPANY_COLLECTION)
    except Exception:
        logger.exception("documents: could not read upload domains")
        return domains
    for _cid, md in rows:
        filename, domain = md.get("filename"), md.get("domain")
        if isinstance(filename, str) and isinstance(domain, str):
            domains.setdefault(filename, domain)
    return domains


@router.get("/documents")
async def list_documents(request: Request = None) -> dict:  # type: ignore[assignment]
    from openexecutive.config import get_settings
    from openexecutive.knowledge import record_check, record_docs
    from openexecutive.knowledge.loader import list_company_docs

    settings = get_settings()
    docs_dir = settings.company_profile_path.parent / "docs"
    docs = list_company_docs(docs_dir)
    try:
        tagged = await asyncio.to_thread(record_docs.tags) if docs else {}
        uploaded = await asyncio.to_thread(record_docs.uploaders) if docs else {}
    except Exception:
        logger.warning("documents: the tags couldn't be read", exc_info=True)
        raise HTTPException(status_code=503, detail=_TAGS_UNREADABLE) from None
    switch = record_docs.switch_on()
    viewer = await asyncio.to_thread(_viewer, request) if docs and (tagged or switch) else None
    # A tagged document is listed only for someone who may read its record.
    visible = await record_check.visible_tags(viewer, tagged)
    docs = [doc for doc in docs if doc["filename"] not in tagged or doc["filename"] in visible]
    domains = await asyncio.to_thread(_upload_domains, _store(request)) if docs else {}
    # Which are standing rules, in every chat turn (knowledge.standing_rules).
    from openexecutive.knowledge.standing_rules import standing_names

    standing = await asyncio.to_thread(standing_names, docs_dir) if docs else frozenset()
    # Only the owner deletes a standing rule, counted in turns or not.
    from openexecutive.api.routes.people import caller_is_principal

    owner = bool(docs) and await asyncio.to_thread(caller_is_principal, request)
    rules = (
        frozenset() if owner or not docs else frozenset(await asyncio.to_thread(
            lambda: {doc["filename"] for doc in docs if _is_standing_file(docs_dir / doc["filename"])}
        ))
    )
    may_tag_any = switch and viewer is not None

    def tag_rights(name: str) -> bool:
        if not may_tag_any or viewer is None:
            return False
        if viewer.principal:
            return True
        return uploaded.get(name) is not None and uploaded.get(name) == viewer.person_id

    # Who may delete which (``_deleter``): the principal any, as principal-only
    # routes resolve them; anyone else, verified, what they uploaded.
    deleter = await asyncio.to_thread(_viewer, request) if docs and viewer is None else viewer
    principal_deletes = bool(docs) and (
        (deleter is not None and deleter.principal) or await asyncio.to_thread(_principal_or_unclaimed, request)
    )

    def delete_rights(name: str) -> bool:
        if principal_deletes:
            return True
        return deleter is not None and uploaded.get(name) is not None and uploaded.get(name) == deleter.person_id

    out: dict[str, Any] = {
        "documents": [
            {
                **doc, "source": "upload", "domain": domains.get(doc["filename"]),
                "standing": doc["filename"] in standing,
                "record": _tag_out(tagged[doc["filename"]]) if doc["filename"] in tagged else None,
                "may_tag": tag_rights(doc["filename"]),
                "may_delete": delete_rights(doc["filename"]) and doc["filename"] not in rules,
            }
            for doc in docs
        ],
        "record_tags": {
            "enabled": bool(may_tag_any),
            "doctypes": list(record_docs.TAG_DOCTYPES) if may_tag_any else [],
        },
    }
    if viewer is not None and viewer.principal:
        # How many tagged documents the principal can't open, never their
        # names: they may still remove those tags.
        out["record_tags"]["hidden"] = sum(1 for name in tagged if name not in visible)
    return out


class RecordSearchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doctype: str = Field(max_length=40)
    text: str = Field(min_length=1, max_length=60)


class RecordTagIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doctype: str = Field(max_length=40)
    name: str = Field(min_length=1, max_length=140)


# Searches a person may make an hour (in this process).
SEARCHES_PER_HOUR = 120
_searches: dict[int, list[float]] = {}


def _take_search(person_id: int) -> bool:
    import time

    now = time.monotonic()
    kept = [t for t in _searches.get(person_id, []) if now - t < 3600]
    if len(kept) >= SEARCHES_PER_HOUR:
        _searches[person_id] = kept
        return False
    kept.append(now)
    _searches[person_id] = kept
    return True


def _tagging_viewer(request: Request) -> Any:
    """The verified person a tag request comes from; 409 while tags are
    off, 403 for anyone not verified as themselves (a host origin's page
    included)."""
    from openexecutive.knowledge import record_docs

    if not record_docs.switch_on():
        raise HTTPException(status_code=409, detail="Linking documents to ERP records is off here.")
    viewer = _viewer(request)
    if viewer is None:
        raise HTTPException(status_code=403, detail="Only a signed-in person can link a document to a record.")
    return viewer


@router.post("/documents/records/search")
async def search_records(body: RecordSearchIn, request: Request) -> dict:
    """Up to 10 records of one DocType whose names start with what the
    person typed, read as them in the ERP, so it shows only what the ERP
    shows them. A POST, so what they type stays out of access logs; it
    writes nothing."""
    from openexecutive.knowledge import record_check, record_docs

    viewer = await asyncio.to_thread(_tagging_viewer, request)
    if body.doctype not in record_docs.TAG_DOCTYPES:
        raise HTTPException(status_code=400, detail="Choose a kind of record from the list.")
    text = body.text.strip()
    if not record_check.valid_search_text(text):
        return {"records": []}
    if viewer.person_id is None or not _take_search(viewer.person_id):
        raise HTTPException(status_code=429, detail="That's a lot of searches. Try again in a while.")
    found = await record_check.search(viewer, body.doctype, text)
    if found is None:
        raise HTTPException(status_code=503, detail="The ERP couldn't be searched just now. Try again in a moment.")
    return {"records": [{"name": name} for name in found]}


@router.post("/documents/records/release")
async def release_hidden_tags(request: Request) -> dict:
    """The principal's: remove the tags of every tagged document they can't
    open (its record renamed or deleted, or out of their reach, or every
    one while tags are off), so each returns to everyone's search. Never
    names them."""
    from openexecutive.knowledge import record_check, record_docs

    viewer = await asyncio.to_thread(_viewer, request)
    if viewer is None or not viewer.principal:
        raise HTTPException(status_code=403, detail="Only the owner can do this.")
    try:
        tagged = await asyncio.to_thread(record_docs.tags)
    except Exception:
        raise HTTPException(status_code=503, detail=_TAGS_UNREADABLE) from None
    # Only those the ERP answered they can't read: a check that couldn't be
    # made (the ERP unreachable) never opens a document. With tags off no
    # check can be made, and every tag may be removed.
    if record_docs.switch_on():
        hidden = sorted(await record_check.surely_unreadable(viewer, tagged))
    else:
        hidden = sorted(tagged)
    store = _store(request)
    released = []
    for name in hidden:
        # Tagged again since the list was read: left as it is.
        now = _row_of(name)
        if now is None or now.tag != tagged[name]:
            continue
        await record_docs.remove_tag(store, name)
        released.append(name)
    hidden = released
    if hidden:
        from openexecutive.api import caller as api_caller
        from openexecutive.audit import log_event

        # The count only: these are documents the principal can't open.
        log_event(
            "record_tag_removed",
            "Removed the links to ERP records of documents the owner can't open",
            actor=api_caller.actor(request),
            details={"count": len(hidden), "by": viewer.person_id},
            private_to_person=viewer.person_id,
        )
    return {"released": len(hidden)}


@router.post("/documents/{filename}/record")
async def tag_document(filename: str, body: RecordTagIn, request: Request) -> dict:
    """Tag a company document to one ERP record: its uploader or the
    principal, verified as themselves, who may read the record (checked as
    them). It leaves everyone's general search, and is listed and opened
    only for people who may read that record."""
    from openexecutive.knowledge import record_docs

    _bare(filename)
    viewer = await asyncio.to_thread(_tagging_viewer, request)
    path = _docs_dir() / filename
    row = _row_of(filename)
    if not path.exists() or (row is not None and row.tag is not None and not await _may_read_tagged(viewer, row.tag)):
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    if not _may_tag(viewer, row):
        raise HTTPException(
            status_code=403, detail="Only the person who uploaded this document, or the owner, can link it.",
        )
    # A standing rule reaches every turn, and only the owner adds one: only
    # the owner may take it out of them by linking it.
    # By what the file says (``_is_standing_file``), as deleting and
    # replacing it check: one a turn doesn't count (too long, or already
    # linked) is still a standing rule.
    await _refuse_standing_link(viewer, path, "Only the owner can link a standing rule.")
    wanted = await _requested_tag(body.doctype, body.name, viewer)
    if wanted is None:  # pragma: no cover — the body requires both
        raise HTTPException(status_code=400, detail="Choose a record from the list.")
    tag = record_docs.new_tag(filename, wanted[0], wanted[1], company=wanted[2], by=viewer.person_id)

    async def recheck() -> None:
        # Again under the document's lock: an upload may have replaced it.
        if not path.exists() or not _may_tag(viewer, _row_of(filename)):
            raise HTTPException(status_code=404, detail=_NOT_FOUND)
        await _refuse_standing_link(viewer, path, "Only the owner can link a standing rule.")

    await record_docs.set_tag(_store(request), tag, recheck=recheck)
    _audit_tag("record_tag_set", "Linked a document to an ERP record", viewer, filename, tag.doctype, request)
    return {"filename": filename, "record": _tag_out(tag)}


@router.delete("/documents/{filename}/record")
async def untag_document(filename: str, request: Request) -> dict:
    """Remove a document's tag: its uploader or the principal, who may read
    its record. It returns to everyone's general search. (The principal
    removes the tags of documents they can't open with
    ``POST /documents/records/release``.)"""
    from openexecutive.knowledge import record_docs

    _bare(filename)
    viewer = await asyncio.to_thread(_viewer, request)
    if viewer is None:
        raise HTTPException(status_code=403, detail="Only a signed-in person can change a document's link.")
    row = _row_of(filename)
    if (
        not (_docs_dir() / filename).exists() or row is None or row.tag is None
        or not await _may_read_tagged(viewer, row.tag)
    ):
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    if not _may_tag(viewer, row):
        raise HTTPException(
            status_code=403, detail="Only the person who uploaded this document, or the owner, can change its link.",
        )
    path = _docs_dir() / filename

    async def recheck() -> None:
        # Unlinking a standing rule puts it back into every turn: the
        # owner's alone, as linking it is. Under the lock, after any upload.
        if not path.exists() or not _may_tag(viewer, _row_of(filename)):
            raise HTTPException(status_code=404, detail=_NOT_FOUND)
        await _refuse_standing_link(viewer, path, "Only the owner can change a standing rule's link.")

    await record_docs.remove_tag(_store(request), filename, recheck=recheck)
    _audit_tag("record_tag_removed", "Removed a document's link to an ERP record", viewer, filename, row.tag.doctype, request)
    return {"filename": filename, "record": None}


def _windows_alias(name: str) -> bool:
    """A name a Windows folder reads as another one: a trailing dot or space
    ("a.pdf.") or a stream ("a.pdf::$DATA"). Never a document's own name."""
    return name != name.rstrip(". ") or ":" in name


def _bare(filename: str) -> None:
    safe = Path(filename).name
    if not safe or safe.startswith(".") or safe != filename or _windows_alias(safe):
        raise HTTPException(status_code=400, detail="Invalid filename")


def _docs_dir() -> Path:
    from openexecutive.config import get_settings

    return get_settings().company_profile_path.parent / "docs"


# ---------------------------------------------------------------------------
# Connected sources (Google Drive, OneDrive, Notion): read-only lists, a viewer, and a
# "Sync now" that runs one tick of the same sync the scheduler runs. Files
# from these sources are managed where they live — removing one from the
# shared folder / Notion integration is what drops it from the knowledge base.
#
# Declared before ``/documents/{filename}`` so "sources", "drive",
# "onedrive" and "notion" are never read as an uploaded file's name.
# ---------------------------------------------------------------------------

SourceId = Literal["drive", "onedrive", "notion"]
_SOURCE_LABELS: dict[str, str] = {"drive": "Google Drive", "onedrive": "OneDrive", "notion": "Notion"}
# A manual sync this soon after the last tick is refused: the sync is
# incremental, so a second run finds nothing new and only spends API quota.
SYNC_COOLDOWN_S = 60
# The running manual sync per source. It doubles as the strong reference the
# event loop doesn't keep, and it marks a sync as started before its task has
# taken the module's run lock, so two "Sync now" requests can't both start one.
_SYNC_TASKS: dict[str, asyncio.Task[Any]] = {}


def _source_module(source: str) -> Any:
    if source == "drive":
        from openexecutive.knowledge import drive_sync

        return drive_sync
    if source == "onedrive":
        from openexecutive.knowledge import onedrive_sync

        return onedrive_sync
    if source == "notion":
        from openexecutive.knowledge import notion_sync

        return notion_sync
    raise HTTPException(status_code=404, detail="Unknown source")


def _source_enabled(source: str) -> bool:
    from openexecutive.config import get_settings

    settings = get_settings()
    if source == "drive":
        return bool(settings.drive_sync_enabled)
    if source == "onedrive":
        return bool(settings.onedrive_sync_enabled)
    return bool(settings.notion_sync_enabled and settings.notion_api_key)


def _source_interval(source: str) -> int:
    from openexecutive.config import get_settings

    settings = get_settings()
    if source == "drive":
        return int(settings.drive_sync_interval_minutes)
    if source == "onedrive":
        return int(settings.onedrive_sync_interval_minutes)
    return int(settings.notion_sync_interval_minutes)


def _list_source(source: str) -> dict[str, Any]:
    module = _source_module(source)
    listing: dict[str, Any] = (
        module.list_synced_pages() if source == "notion" else module.list_synced_files()
    )
    if not _source_enabled(source):
        # Switched off: name no synced file (what was synced stays on disk
        # for when it's turned back on); the last run and error still show.
        listing = {**listing, "files": []}
    return listing


def _source_status(source: str) -> dict[str, Any]:
    listing = _list_source(source)
    return {
        "id": source,
        "label": _SOURCE_LABELS[source],
        "enabled": _source_enabled(source),
        "syncing": bool(_source_module(source).is_syncing()),
        "last_run": listing["last_run"],
        "last_error": listing["last_error"],
        "interval_minutes": _source_interval(source),
        "file_count": sum(1 for f in listing["files"] if f["indexed"]),
    }


@router.get("/documents/sources")
async def list_sources() -> dict:
    return {
        "sources": [
            await asyncio.to_thread(_source_status, source) for source in _SOURCE_LABELS
        ]
    }


@router.post("/documents/sources/{source}/sync", status_code=202)
async def sync_source(source: SourceId) -> dict:
    module = _source_module(source)
    if not _source_enabled(source):
        raise HTTPException(status_code=409, detail=f"{_SOURCE_LABELS[source]} is not connected")
    if module.is_syncing() or source in _SYNC_TASKS:
        raise HTTPException(status_code=409, detail="A sync is already running")
    # The cooldown runs from the latest of the last successful tick's start
    # and the end of the last tick in this process (failed ones included).
    last_run = (await asyncio.to_thread(_list_source, source))["last_run"]
    marks: list[datetime] = []
    if last_run:
        try:
            parsed = datetime.fromisoformat(last_run)
            marks.append(parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC))
        except (TypeError, ValueError):
            pass
    if (finished := module.last_finished_at()) is not None:
        marks.append(finished)
    if marks:
        elapsed = (datetime.now(UTC) - max(marks)).total_seconds()
        if 0 <= elapsed < SYNC_COOLDOWN_S:
            raise HTTPException(
                status_code=429,
                detail="Synced less than a minute ago. Try again shortly.",
                headers={"Retry-After": str(int(SYNC_COOLDOWN_S - elapsed) + 1)},
            )
    # Check again after the await above: another request may have started a
    # sync meanwhile. Nothing awaits between this check and registering the
    # task, so the two can't interleave.
    if module.is_syncing() or source in _SYNC_TASKS:
        raise HTTPException(status_code=409, detail="A sync is already running")
    runners = {
        "drive": "run_drive_sync",
        "onedrive": "run_onedrive_sync",
        "notion": "run_notion_sync",
    }
    runner = getattr(module, runners[source])
    task = asyncio.create_task(_run_manual_sync(source, runner))
    _SYNC_TASKS[source] = task
    task.add_done_callback(lambda _t: _SYNC_TASKS.pop(source, None))
    return {"source": source, "status": "started"}


async def _run_manual_sync(source: str, runner: Any) -> None:
    try:
        stats = await runner()
        logger.info("documents: manual %s sync %s", source, stats)
    except Exception:
        # The sync module has already recorded a user-facing last_error.
        logger.exception("documents: manual %s sync failed", source)


@router.get("/documents/drive")
async def list_drive_documents() -> dict:
    listing = await asyncio.to_thread(_list_source, "drive")
    return {"enabled": _source_enabled("drive"), **listing}


@router.get("/documents/drive/{file_id}", response_model=SyncedDocContent)
async def get_drive_document(file_id: str) -> SyncedDocContent:
    from openexecutive.knowledge.drive_sync import read_synced_file

    if not _source_enabled("drive"):
        raise HTTPException(status_code=404, detail="Document not found")
    doc = await asyncio.to_thread(read_synced_file, file_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found")
    return SyncedDocContent(**doc)


@router.get("/documents/onedrive")
async def list_onedrive_documents() -> dict:
    listing = await asyncio.to_thread(_list_source, "onedrive")
    return {"enabled": _source_enabled("onedrive"), **listing}


@router.get("/documents/onedrive/{file_key}", response_model=SyncedDocContent)
async def get_onedrive_document(file_key: str) -> SyncedDocContent:
    from openexecutive.knowledge.onedrive_sync import read_synced_file

    if not _source_enabled("onedrive"):
        raise HTTPException(status_code=404, detail="Document not found")
    doc = await asyncio.to_thread(read_synced_file, file_key)
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found")
    return SyncedDocContent(**doc)


@router.get("/documents/notion")
async def list_notion_documents() -> dict:
    listing = await asyncio.to_thread(_list_source, "notion")
    return {"enabled": _source_enabled("notion"), **listing}


@router.get("/documents/notion/{page_id}", response_model=SyncedDocContent)
async def get_notion_document(page_id: str) -> SyncedDocContent:
    from openexecutive.knowledge.notion_sync import read_synced_page

    if not _source_enabled("notion"):
        raise HTTPException(status_code=404, detail="Document not found")
    doc = await asyncio.to_thread(read_synced_page, page_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found")
    return SyncedDocContent(**doc)


@router.get("/documents/{filename}", response_model=CompanyDocContent)
async def get_document(
    filename: str,
    request: Request = None,  # type: ignore[assignment]
) -> CompanyDocContent:
    # Same sanitization as delete: reject anything that isn't a bare filename
    # so a crafted path can't escape the docs directory.
    safe = Path(filename).name
    if not safe or safe.startswith(".") or safe != filename or _windows_alias(safe):
        raise HTTPException(status_code=400, detail="Invalid filename")

    from openexecutive.config import get_settings
    from openexecutive.knowledge.isolated import IsolatedError
    from openexecutive.knowledge.loader import extract_text_from_file_async

    settings = get_settings()
    docs_dir = settings.company_profile_path.parent / "docs"
    path = docs_dir / safe
    if not path.exists():
        raise HTTPException(status_code=404, detail="Document not found")
    # A tagged document opens only for someone who may read its record.
    row = _row_of(safe)
    if row is not None and row.tag is not None:
        viewer = await asyncio.to_thread(_viewer, request)
        if not await _may_read_tagged(viewer, row.tag):
            raise HTTPException(status_code=404, detail=_NOT_FOUND)

    # Show the extracted text — exactly what gets chunked into the vector store
    # and retrieved by the Executive. Works uniformly across PDF/DOCX/MD/TXT; a
    # scanned PDF shows its converted text (knowledge/pdf_reader.py).
    try:
        content = await extract_text_from_file_async(path, busy_raises=True)
    except IsolatedError as exc:
        raise unreadable_document_error(safe, exc) from exc
    if not content.strip():
        content = "_No text could be read from this document._"
    return CompanyDocContent(filename=safe, content=content)


@router.delete("/documents/{filename}")
async def delete_document(
    filename: str,
    request: Request = None,  # type: ignore[assignment]
) -> dict:
    safe = Path(filename).name
    if not safe or safe.startswith(".") or safe != filename or _windows_alias(safe):
        raise HTTPException(status_code=400, detail="Invalid filename")

    from openexecutive.config import get_settings
    from openexecutive.knowledge import record_docs

    settings = get_settings()
    docs_dir = settings.company_profile_path.parent / "docs"
    path = docs_dir / safe
    # One upload or delete of this name at a time, so an upload can't make it
    # a standing rule between the check below and the delete.
    async with record_docs.document_lock(safe):
        if not path.exists():
            raise HTTPException(status_code=404, detail="Document not found")
        row = _row_of(safe)
        viewer = await asyncio.to_thread(_viewer, request)
        # A tagged document is deleted only by someone who may read its record.
        if row is not None and row.tag is not None and not await _may_read_tagged(viewer, row.tag):
            raise HTTPException(status_code=404, detail=_NOT_FOUND)
        # A standing rule reaches every person's turn: only the owner, who
        # alone adds one, deletes one.
        standing = await asyncio.to_thread(_is_standing_file, path)
        if standing:
            from openexecutive.api.routes.people import caller_is_principal

            if not caller_is_principal(request):
                raise HTTPException(status_code=403, detail="Only the account owner can delete a standing rule.")
        # And any document only by its uploader or the principal, as for its
        # link (``_may_tag``): it is gone from everyone's knowledge base.
        allowed, by = await asyncio.to_thread(_deleter, request, viewer, row)
        if not allowed:
            raise HTTPException(
                status_code=403, detail="Only the person who uploaded this document, or the owner, can delete it.",
            )
        _delete_document(request, settings, safe, path)
        if standing:
            _audit_standing("standing_rule_deleted", "Deleted a standing rule", safe, request)
        else:
            _audit_document("document_deleted", "Deleted a company document", safe, by, request)
        try:
            await asyncio.to_thread(record_docs.forget, safe)
        except Exception:
            logger.warning("documents: a deleted document's row couldn't be dropped", exc_info=True)
    return {"deleted": safe}


def _delete_document(request: Request | None, settings: Any, safe: str, path: Path) -> None:
    """Drop ``safe``'s chunks from both collections, then its file."""
    from openexecutive.knowledge.store import ChromaDBStore

    store = (
        request.app.state.store
        if request and hasattr(request.app.state, "store")
        else ChromaDBStore(persist_directory=settings.vector_store_path)
    )
    store.delete_documents(
        collection=ChromaDBStore.COMPANY_COLLECTION,
        where={"filename": safe},
    )
    store.delete_documents(
        collection=ChromaDBStore.RECORD_COLLECTION,
        where={"filename": safe},
    )
    path.unlink()

def _principal_or_unclaimed(request: Request | None) -> bool:
    """Whether the caller is the principal as every principal-only route
    resolves them, an install nobody has claimed yet included
    (``chat._caller_is_principal_or_unclaimed``). Fails closed."""
    if request is None:
        return False
    try:
        from openexecutive.api.routes.chat import _caller_is_principal_or_unclaimed

        return _caller_is_principal_or_unclaimed(request)
    except Exception:
        logger.warning("documents: who may delete couldn't be checked", exc_info=True)
        return False


def _deleter(request: Request | None, viewer: Any, row: Any) -> tuple[bool, int | None]:
    """Whether the caller may delete a company document, and their People
    id: its uploader or the principal (``_may_tag``), checked as the person
    this page's request verifies (``_viewer``); and the principal as every
    principal-only route resolves them too, an install nobody has claimed
    yet included (``chat._caller_is_principal_or_unclaimed``: local login,
    the CLI), since an upload there records no uploader. Fails closed."""
    if viewer is not None and _may_tag(viewer, row):
        return True, int(viewer.person_id)
    if not _principal_or_unclaimed(request):
        return False, None
    from openexecutive.people.store import find_principal_person

    try:
        principal = find_principal_person()
    except Exception:
        logger.warning("documents: the principal couldn't be read", exc_info=True)
        principal = None
    return True, principal.id if principal is not None else None


def _audit_document(event: str, summary: str, filename: str, by: int | None, request: Request | None) -> None:
    """One row per company document deleted or replaced: its name and who.
    The principal's to read in full (the document was everyone's), never
    cut to the action as a teammate's private row is. Never a reason to
    fail what is done."""
    try:
        from openexecutive.api import caller as api_caller
        from openexecutive.audit import log_event

        log_event(
            event,
            summary,
            actor=api_caller.actor(request) if request is not None else "system",
            details={"filename": filename[:200], "by": by},
            principal_only=True,
        )
    except Exception:
        logger.warning("documents: %s couldn't be audited", event, exc_info=True)
