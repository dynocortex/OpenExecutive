"""A person's own files of ERP rows (orchestrator/erp_files.py), on their
Documents page.

  GET    /erp-files                  the caller's own unexpired files
  GET    /erp-files/{id}/download    one of them, as a CSV attachment
  DELETE /erp-files/{id}             delete one of them

**Only the owner.** Every route answers for the person the request is
verified as (``owner_of``): the principal as Documents checks them, a
teammate only by their own signed sign-in, never the local operator acting
for them, local login's open mode, or a host origin's page. Anyone else's
file, an expired one and a missing one all answer 404 alike; the principal
never sees a teammate's.

The list writes nothing. The download is a GET that writes one
``erp_file_downloaded`` audit row, and serves the file as an attachment with
``nosniff``, a sandbox CSP and ``no-store``, as job results are. These
routes work whatever ``ERPNEXT_FILES`` says: an owner can still download and
delete their own until each expires.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel

from openexecutive.orchestrator import erp_files

router = APIRouter()
logger = logging.getLogger(__name__)

_NOT_FOUND = "No such file, or it has expired."


class ErpFileSummary(BaseModel):
    id: str
    handle: str
    name: str
    source_kind: str
    source_name: str
    grain: str
    company: str | None = None
    period_from: str | None = None
    period_to: str | None = None
    rows: int
    bytes: int
    truncated: bool
    as_of: str
    time_zone: str | None = None
    expires_at: str
    created_at: str


class ErpFileList(BaseModel):
    # False when the request isn't verified as a person who may hold files:
    # the page leaves the section out.
    available: bool
    files: list[ErpFileSummary]


def owner_of(request: Request) -> tuple[int, str] | None:
    """The People id and email of the person this request is verified as,
    who may hold files, or None (the store takes the email as read here, so
    a request reads People once): an active, non-demo team member with an email,
    verified as themselves (``erpnext_caller.verified_as``: the principal by
    their sign-in or local login, a teammate only by their own signed
    sign-in), never on a host origin's request. Never raises."""
    try:
        from openexecutive.api import caller as api_caller
        from openexecutive.orchestrator.erpnext_caller import verified_as
        from openexecutive.people.demo import is_demo_person
        from openexecutive.people.store import get_person

        if api_caller.from_host(request):
            return None
        who = api_caller.caller(request)
        pid = api_caller.person_id_for(who)
        person = get_person(pid) if pid is not None else None
        if (
            person is None or person.id is None or not person.active or person.kind != "team"
            or person.demo or is_demo_person(person.id)
        ):
            return None
        email = (person.email or "").strip().lower()
        if "@" not in email or not verified_as(person, email, who):
            return None
        return int(person.id), email
    except Exception:
        logger.warning("erp_files: who is asking couldn't be checked")
        return None


def _summary(row: erp_files.ErpFile) -> ErpFileSummary:
    label: dict[str, Any] = row.label
    source = label.get("source") if isinstance(label.get("source"), dict) else {}
    period = label.get("period") if isinstance(label.get("period"), dict) else {}
    return ErpFileSummary(
        id=row.id, handle=row.handle, name=row.name,
        source_kind=str((source or {}).get("kind") or ""), source_name=str((source or {}).get("name") or ""),
        grain=str(label.get("grain") or ""),
        company=label.get("company") if isinstance(label.get("company"), str) else None,
        period_from=(period or {}).get("from") if isinstance((period or {}).get("from"), str) else None,
        period_to=(period or {}).get("to") if isinstance((period or {}).get("to"), str) else None,
        rows=int(label.get("rows") or 0) if isinstance(label.get("rows"), int) else 0,
        bytes=row.bytes, truncated=label.get("truncated") is True, as_of=row.as_of,
        time_zone=label.get("time_zone") if isinstance(label.get("time_zone"), str) else None,
        expires_at=row.expires_at, created_at=row.created_at,
    )


@router.get("/erp-files")
def list_erp_files(request: Request) -> ErpFileList:
    owner = owner_of(request)
    if owner is None:
        return ErpFileList(available=False, files=[])
    pid, email = owner
    return ErpFileList(available=True, files=[_summary(r) for r in erp_files.list_files(pid, email=email)])


@router.get("/erp-files/{file_id}/download")
def download_erp_file(file_id: str, request: Request) -> FileResponse:
    owner = owner_of(request)
    row = erp_files.get_file(owner[0], file_id, email=owner[1]) if owner is not None else None
    if row is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    erp_files.note_downloaded(row)
    return FileResponse(
        erp_files.data_path(row),
        filename=row.name,
        # A CSV export is text/csv; anything else (a job's result, whose name
        # the job chose) goes as bytes, never a type a browser would render.
        media_type="text/csv" if row.name.lower().endswith(".csv") else "application/octet-stream",
        # no-store: the person's own ERP rows; keep them out of the browser's
        # disk cache, as job results and confidential downloads are.
        headers={"Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff",
                 "Cache-Control": "no-store"},
    )


@router.delete("/erp-files/{file_id}", status_code=204)
def delete_erp_file(file_id: str, request: Request) -> Response:
    owner = owner_of(request)
    if owner is None or not erp_files.delete_file(owner[0], file_id, email=owner[1]):
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    return Response(status_code=204)
