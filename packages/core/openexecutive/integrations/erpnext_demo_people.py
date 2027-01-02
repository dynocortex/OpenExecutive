"""The demo admin console's view of OpenExecutive's demo people.

oe_connector's demo admin console (its ``docs/demo/demo-admin-console-plan.md``,
step 10) shows each demo person's questions today and, when it deletes a demo
user, archives their OpenExecutive Person too, so Delete removes all three
accounts (Keycloak, ERPNext, OpenExecutive). Two routes:

- ``POST /webhook/erpnext/demo-people``, body ``{}``: every non-archived demo
  person (``Person.demo``), suspended ones too, as ``email``, ``name``,
  ``questions_today`` (today's UTC count, ``people/demo.py``) and
  ``suspended``, with the day's ``limit`` (``DEMO_DAILY_QUESTIONS``).
- ``POST /webhook/erpnext/demo-people/archive``, body ``{"email": ...}``: archive
  the demo person with that address. A bare 404 for anyone this route may not
  touch (nobody, the principal, a teammate, a contact, a demo row the directory
  doesn't manage, live or archived), so it tells no one apart from nobody;
  ``{"archived": false, "reason": "already"}`` for an archived demo person.
  With ``{"subject": ...}`` instead, the person's sign-in id, it finds them
  by that and always answers 200 ``{"result": ...}``: ``archived``,
  ``already``, ``unknown`` or ``refused`` (the email form goes once the demo
  app has moved to this one). The console deletes the Keycloak user first:
  while it still exists, the next directory sync would add the person again,
  as a new row.
- ``POST /webhook/erpnext/demo-people/archive-ended``, body exactly
  ``{"subject": ...}``: the demo app's hourly run archives someone whose demo
  access ended, signed by the site itself (``sub`` is ""). It archives only a
  demo, directory-managed person, never the principal, suspended at least
  ``ENDED_AFTER_DAYS`` days ago, all asserted in the UPDATE itself
  (``people.store.archive_ended_demo_person``), and always answers 200
  ``{"result": ...}``: ``archived``, ``already``, ``unknown``, ``too_early``,
  ``refused`` or ``on_hold``. Under a legal hold (``CHAT_TURN_TEXT_DAYS=keep``,
  or a hold that can't be read) it answers ``on_hold`` for everyone before
  anyone is looked up and changes nothing; the next run after the hold
  archives them. Any other status means "no answer" to the demo app, which
  stops and tries again.

Both archive routes find a person by sign-in id among archived rows too, a
live row before an archived one, give one answer for everyone refused, and
then archive as any archive does (``people.store._after_archive``). Audited
``demo_person_archived`` with ``by`` (``console`` or ``hourly_run``), a
refusal ``demo_person_archive_refused``: the person's number only, never the
sign-in id, name or email, private to the principal. The contract is shared
with the demo app byte for byte: ``tests/fixtures/erpnext/demo_people_archive_vector.json``.

**Who is asking.** oe_connector signs each request as it signs the panel's
(``erpnext_panel.verify_panel_assertion``: the ``oe_connector_panel_private_key``
/ ``ERPNEXT_PANEL_PUBLIC_KEYS`` pair, over the exact body, used once), with an
audience of each route's own, so no other assertion can be replayed here. The
console is the principal's alone, so ``sub`` must be the principal's email, or
the request is refused (403). That email is ERPNext's word, which an ERPNext
administrator can change, so these routes stay narrow: the most a forged claim
can do is read demo people's counts, or archive a demo, directory-managed
person, whom the console's Delete removes from Keycloak and ERPNext anyway.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Request, Response
from fastapi.responses import JSONResponse

from openexecutive.api.caller import CallerKeysError, JtiLedger
from openexecutive.api.owner_words import ACCOUNT_OWNER
from openexecutive.integrations import erpnext_panel
from openexecutive.integrations.erpnext_panel import (
    PanelRefused,
    panel_keys,
    verify_panel_assertion,
)

logger = logging.getLogger(__name__)

router = APIRouter()

PATH = "/webhook/erpnext/demo-people"
ARCHIVE_PATH = "/webhook/erpnext/demo-people/archive"
ASSERTION_HEADER = erpnext_panel.ASSERTION_HEADER
# Kept in step with oe_connector's demo admin console (panel.mint's audience).
AUDIENCE = "openexecutive-erpnext-demo-people"
ARCHIVE_AUDIENCE = "openexecutive-erpnext-demo-people-archive"
ENDED_PATH = "/webhook/erpnext/demo-people/archive-ended"
ENDED_AUDIENCE = "openexecutive-erpnext-demo-people-archive-ended"
# The demo app ends access, then asks to archive no sooner than this.
ENDED_AFTER_DAYS = 7
# A Keycloak user id, or another directory's: letters, digits and hyphens.
_SUBJECT_RE = re.compile(r"[A-Za-z0-9-]{1,64}")

MAX_BODY_BYTES = 4096
MAX_EMAIL_LEN = 254

_ledger = JtiLedger()


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=status)


async def _read_capped(request: Request) -> bytes | None:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            return None
    return bytes(body)


async def _verified_site(request: Request) -> tuple[bytes, None] | tuple[None, JSONResponse]:
    """The request body once the site itself signed it, naming nobody (the
    demo app's hourly run); else the answer."""
    try:
        keys = panel_keys()
    except CallerKeysError:
        logger.error("ERPNEXT_PANEL_PUBLIC_KEYS is malformed; refusing the demo app's run")
        return None, _error(503, "not_configured", "The demo admin console is not set up on OpenExecutive.")
    if not keys:
        return None, _error(503, "not_configured", "The demo admin console is not set up on OpenExecutive.")
    body = await _read_capped(request)
    if body is None:
        return None, _error(413, "too_large", "The request is too large.")
    tokens = request.headers.getlist(ASSERTION_HEADER)
    try:
        if len(tokens) != 1:
            raise PanelRefused("missing" if not tokens else "duplicate_header")
        verify_panel_assertion(
            tokens[0].strip(),
            keys=keys,
            body=body,
            now=int(time.time()),
            ledger=_ledger,
            audience=ENDED_AUDIENCE,
            with_subject=False,
        )
    except PanelRefused as refused:
        logger.warning("demo app's run refused reason=%s", refused.reason)
        return None, _error(401, "unauthorized", "This request was not signed by the ERPNext site.")
    return body, None


def _subject(body: bytes) -> str | None:
    """The sign-in id of a body that is exactly ``{"subject": "<id>"}``."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or set(data) != {"subject"}:
        return None
    subject = data["subject"]
    return subject if isinstance(subject, str) and _SUBJECT_RE.fullmatch(subject) else None


Result = Literal["archived", "already", "unknown", "too_early", "refused", "on_hold"]


def _standing(person: Any) -> Result | None:
    """What a found person is to these routes, before any change: refused
    (checked first, so an archived former teammate is refused too), already,
    or None when they may be archived."""
    if person.id is None or person.is_principal or not person.demo or not person.directory_managed:
        return "refused"
    if person.archived:
        return "already"
    return None


def _on_hold() -> bool:
    """A legal hold, or one that can't be read: either way nothing changes."""
    try:
        from openexecutive.audit.text_retention import on_hold

        return on_hold()
    except Exception:
        logger.warning("demo people: couldn't read the legal hold; nothing archived", exc_info=True)
        return True


def _archive_by_subject(subject: str, *, ended: bool, background: BackgroundTasks) -> Result:
    from openexecutive.audit import log_event
    from openexecutive.people import registry, store

    person = store.find_person_by_directory_subject_any(subject)
    if person is None:
        return "unknown"
    standing = _standing(person)
    by = "hourly_run" if ended else "console"
    actor = "erpnext_demo_job" if ended else "erpnext_demo_admin"
    if standing == "refused":
        # Written after the response, so a refusal takes no longer than any
        # other answer. The person's number only.
        background.add_task(
            log_event,
            "demo_person_archive_refused",
            f"the demo app asked to archive person #{person.id}, who isn't a demo person it may archive",
            actor=actor,
            details={"person_id": person.id, "by": by},
            private=True,
        )
        return "refused"
    if standing == "already":
        return "already"
    assert person.id is not None
    if ended:
        cutoff = datetime.now(UTC) - timedelta(days=ENDED_AFTER_DAYS)
        archived = store.archive_ended_demo_person(person.id, suspended_before=cutoff)
    else:
        archived = store.archive_demo_person(person.id)
    registry.invalidate()
    if not archived:
        # Not archived in the UPDATE itself: changed since it was read, or
        # (the hourly run) not suspended long enough.
        now = store.find_person_by_directory_subject_any(subject)
        later = _standing(now) if now is not None else "unknown"
        if later is not None:
            return later
        return "too_early" if ended else "refused"
    log_event(
        "demo_person_archived",
        f"demo person #{person.id} archived by the demo app's {'hourly run' if ended else 'console'}",
        actor=actor,
        details={"person_id": person.id, "by": by},
        private=True,
    )
    return "archived"


async def _verified_principal(request: Request, audience: str) -> tuple[bytes, None] | tuple[None, JSONResponse]:
    """The request body once its signature names the principal; else the answer."""
    try:
        keys = panel_keys()
    except CallerKeysError:
        logger.error("ERPNEXT_PANEL_PUBLIC_KEYS is malformed; refusing the demo admin console")
        return None, _error(503, "not_configured", "The demo admin console is not set up on OpenExecutive.")
    if not keys:
        return None, _error(503, "not_configured", "The demo admin console is not set up on OpenExecutive.")
    body = await _read_capped(request)
    if body is None:
        return None, _error(413, "too_large", "The request is too large.")
    tokens = request.headers.getlist(ASSERTION_HEADER)
    try:
        if len(tokens) != 1:
            raise PanelRefused("missing" if not tokens else "duplicate_header")
        email = verify_panel_assertion(
            tokens[0].strip(),
            keys=keys,
            body=body,
            now=int(time.time()),
            ledger=_ledger,
            audience=audience,
            with_subject=True,
        )
    except PanelRefused as refused:
        logger.warning("demo admin console refused reason=%s", refused.reason)
        return None, _error(401, "unauthorized", "This request was not signed by the ERPNext site.")
    from openexecutive.people.store import find_principal_person, normalize_email

    principal = find_principal_person()
    if principal is None or normalize_email(principal.email or "") != email:
        logger.warning("demo admin console refused: the signed user is not the principal")
        from openexecutive.audit import log_event

        log_event(
            "demo_person_archive_refused" if audience == ARCHIVE_AUDIENCE else "demo_admin_refused",
            "the ERPNext site signed a demo admin console request for someone other than the principal",
            actor="erpnext_demo_admin",
            details={"route": audience},
            private=True,
        )
        return None, _error(403, "forbidden", f"Only {ACCOUNT_OWNER} may use the demo admin console.")
    return body, None


@router.post(PATH)
async def demo_people(request: Request) -> JSONResponse:
    _, refused = await _verified_principal(request, AUDIENCE)
    if refused is not None:
        return refused
    from openexecutive.config import get_settings
    from openexecutive.people.demo import questions_today
    from openexecutive.people.store import list_people

    people: list[dict[str, Any]] = [
        {
            "email": person.email or "",
            "name": person.full_name,
            "questions_today": questions_today(person.id),
            "suspended": person.suspended,
        }
        for person in list_people(include_suspended=True)
        if person.demo and person.id is not None
    ]
    return JSONResponse({"limit": get_settings().demo_daily_questions, "people": people})


@router.post(ARCHIVE_PATH, response_model=None)
async def archive_demo_person(request: Request, background: BackgroundTasks) -> Response:
    body, refused = await _verified_principal(request, ARCHIVE_AUDIENCE)
    if refused is not None:
        return refused
    assert body is not None
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return _error(400, "bad_request", "The body must be JSON.")
    if isinstance(data, dict) and "subject" in data:
        subject = _subject(body)
        if subject is None:
            return _error(400, "bad_request", 'The body must be exactly {"subject": "<sign-in id>"}.')
        return JSONResponse({"result": _archive_by_subject(subject, ended=False, background=background)})
    raw = data.get("email") if isinstance(data, dict) else None
    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_EMAIL_LEN:
        return _error(400, "bad_request", "The body must name an email.")
    from openexecutive.audit import log_event
    from openexecutive.people import registry, store

    address = store.normalize_email(raw)
    person = store.find_person_by_own_address(address)
    # One answer for everyone this route may not touch, live or archived: a
    # bare 404, so it can't tell the principal, a teammate, a contact or a
    # former member from nobody (security review, Oct 28, 2026).
    if person is None or person.id is None or person.is_principal or not person.demo or not person.directory_managed:
        if person is not None and person.id is not None:
            # Written after the response, so this 404 takes no longer than
            # nobody's: its timing mustn't tell them apart either.
            background.add_task(
                log_event,
                "demo_person_archive_refused",
                f"the demo admin console asked to archive person #{person.id}, who isn't a demo person",
                actor="erpnext_demo_admin",
                details={"person_id": person.id},
                private=True,
            )
        return Response(status_code=404)
    if person.archived:
        return JSONResponse({"archived": False, "reason": "already"})
    archived = store.archive_demo_person(person.id)
    registry.invalidate()
    if not archived:
        # Changed since it was read: no longer a demo person, or archived meanwhile.
        return Response(status_code=404)

    log_event(
        "demo_person_archived",
        f"demo person #{person.id} archived by the demo admin console",
        actor="erpnext_demo_admin",
        details={"person_id": person.id},
        private=True,
    )
    return JSONResponse({"archived": True})



@router.post(ENDED_PATH)
async def archive_ended_demo_person(request: Request, background: BackgroundTasks) -> JSONResponse:
    body, refused = await _verified_site(request)
    if refused is not None:
        return refused
    assert body is not None
    subject = _subject(body)
    if subject is None:
        return _error(400, "bad_request", 'The body must be exactly {"subject": "<sign-in id>"}.')
    # Before anyone is looked up: one answer for everyone, and no change.
    if _on_hold():
        return JSONResponse({"result": "on_hold"})
    return JSONResponse({"result": _archive_by_subject(subject, ended=True, background=background)})
