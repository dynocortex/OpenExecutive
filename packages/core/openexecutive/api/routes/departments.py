"""FastAPI routes for Departments + their Goals.

Phase 1 surface — no behaviour change to the chat path; this exists so the
UI (Phase 5) can list, read, edit a department charter / authority / cadences,
and CRUD its Goals. The cached registry is invalidated after every mutation
so the principal sees their own edit immediately.

Phase E renamed the OKR endpoints to /goals. The legacy /okrs paths remain
as deprecated aliases for one release (RFC 8594 Deprecation/Sunset/Link
headers, same shape as Phase A's /morning-brief).
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from openexecutive.api.demo_gate import refuse_demo_reader
from openexecutive.api.owner_words import ACCOUNT_OWNER
from openexecutive.api.principal_gate import caller_is_the_principal, member_only, principal_only
from openexecutive.departments import registry, store
from openexecutive.departments.cadence import (
    CADENCE_FORMATS_HINT,
    is_valid_cadence_spec,
    next_check_in_at,
    reschedule_check_in,
)
from openexecutive.departments.models import (
    TEAM_PROGRESS_MAX_CHARS,
    TEAM_PROGRESS_TOO_LONG,
    DepartmentCharter,
    DepartmentState,
    Goal,
    GoalStatus,
    PeriodType,
)
from openexecutive.departments.store import _UNSET

logger = logging.getLogger(__name__)

router = APIRouter()


# --------------------------------------------------------------------------- #
# Deprecation headers (mirrors api/routes/today.py legacy alias style)
# --------------------------------------------------------------------------- #

# 90 days from the Phase E ship date.
_GOAL_ALIAS_SUNSET = "Fri, 22 Aug 2026 00:00:00 GMT"


def _set_deprecated_headers(response: Response, successor: str) -> None:
    response.headers["Deprecation"] = "true"
    response.headers["Sunset"] = _GOAL_ALIAS_SUNSET
    response.headers["Link"] = f'<{successor}>; rel="successor-version"'


# --------------------------------------------------------------------------- #
# Request bodies (only fields a client may set; server-managed timestamps and
# slugs are NOT exposed here, so Pydantic's `exclude_unset` semantics map
# naturally onto partial updates).
# --------------------------------------------------------------------------- #

class DepartmentCreate(BaseModel):
    title: str = Field(min_length=1, max_length=128)
    mission: str = Field(default="", max_length=1024)


class DepartmentPatch(BaseModel):
    title: str | None = None
    charter: DepartmentCharter | None = None
    head_person_id: int | None = None
    head_persona_slug: str | None = None
    cadences: dict[str, str] | None = None
    headcount: int | None = None
    budget_usd: float | None = None
    # Department-scoped broadcast channels. Each is independently
    # nullable — the request distinguishes "field omitted" (leave as-is)
    # from "field explicitly null" (clear back to NULL) via _UNSET in
    # the route handler below.
    slack_channel_id: str | None = None
    discord_channel_id: str | None = None
    telegram_chat_id: str | None = None
    # Named external entities the department wants watched (strong grounding
    # for the research watch policy). Sending `[]` clears the list.
    watched_entities: list[str] | None = Field(default=None, max_length=50)

    @field_validator("watched_entities")
    @classmethod
    def _clean_watched_entities(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in value:
            name = " ".join(raw.split())
            if not name:
                continue
            if len(name) > 128:
                raise ValueError("watched entity names must be 128 characters or fewer")
            key = name.casefold()
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(name)
        return cleaned


class DepartmentDetail(DepartmentState):
    """One department as its page reads it: the state plus when its next
    check-in is queued (ISO-8601 UTC, ``None`` when none is: the check-in is
    off, the workspace is solo, or the scheduler has not queued it yet)."""

    next_check_in_at: str | None = None


def _with_level(state: DepartmentState) -> DepartmentState:
    """``state`` showing the level its work runs at: Approvals
    (``authority.department_level``), not the "How it acts" it once stored."""
    from openexecutive.departments.authority import department_level

    config = state.config.model_copy(update={"authority_level": department_level(state.config.slug)})
    return state.model_copy(update={"config": config})


def _detail(state: DepartmentState) -> DepartmentDetail:
    return DepartmentDetail(
        **_with_level(state).model_dump(),
        next_check_in_at=next_check_in_at(state.config.slug),
    )


class GoalCreate(BaseModel):
    """Only `key_result` (the goal itself) is required. A missing or blank
    `period_value` is filled with the current period for `period_type`, and
    `target` may be left empty. Text is stripped first, so whitespace alone
    counts as blank."""

    model_config = ConfigDict(str_strip_whitespace=True)

    period_type: PeriodType = "quarter"
    period_value: str | None = Field(default=None, max_length=64)
    key_result: str = Field(min_length=1, max_length=512)
    target: str = Field(default="", max_length=512)
    current: str = Field(default="", max_length=512)
    status: GoalStatus = "on_track"
    # Who the goal is on. Unset = the department's lead, else the principal.
    owner_person_id: int | None = None


class GoalCreateInArea(GoalCreate):
    """A goal that may name its department in words: an existing one by slug
    or title, else a new one of that name. Blank = no department."""

    area: str = Field(default="", max_length=80)


class GoalPatch(BaseModel):
    # Stripped first, so a whitespace-only goal or period is rejected like "".
    model_config = ConfigDict(str_strip_whitespace=True)

    period_type: PeriodType | None = None
    period_value: str | None = Field(default=None, min_length=1, max_length=64)
    key_result: str | None = Field(default=None, min_length=1, max_length=512)
    target: str | None = Field(default=None, max_length=512)
    current: str | None = Field(default=None, max_length=512)
    status: GoalStatus | None = None
    # Sent as null to clear: no owner of its own / no department.
    owner_person_id: int | None = None
    department_slug: str | None = None


class GoalView(Goal):
    """A goal as the Goals page reads it: who it is on (its own owner, else
    its department's lead, else the principal) and its department's title."""

    owner_id: int | None = None
    owner_name: str = ""
    department_title: str | None = None
    # Names of the watch-list items that are for this goal.
    watching: list[str] = []


def _translate_legacy_body(body: dict) -> dict:
    """Map the legacy `quarter` key to `period_value` so a client that hasn't
    updated keeps working through the /okrs alias's Sunset date.

    Acts on a shallow copy so the input dict is not mutated. If both keys are
    present, the new `period_value` wins (the legacy alias is best-effort
    compatibility, not authoritative).
    """
    translated = dict(body)
    if "quarter" in translated:
        translated.setdefault("period_value", translated.pop("quarter"))
        translated.setdefault("period_type", "quarter")
    return translated


# --------------------------------------------------------------------------- #
# Read routes
# --------------------------------------------------------------------------- #

# The departments and goals are read by the principal and the active team:
# a demo person (refuse_demo_reader, first), a signed-in email on no People
# entry, a service call and a suspended entry get 403 (api.principal_gate).
_MEMBER_ONLY = Depends(member_only(f"Only {ACCOUNT_OWNER} and the team can see the departments and goals."))

# What the departments and goals are is the principal's to change: adding,
# renaming, retargeting, moving, closing and deleting (api.principal_gate).
# A teammate may still report a goal's progress and whether it is on track
# (PATCH with only `current` and `status`, never "done" and never on a goal
# that is done), as they can in chat (update_department_goal).
PRINCIPAL_ONLY_DETAIL = f"Only {ACCOUNT_OWNER} can change the departments and goals."
_PRINCIPAL_ONLY = Depends(principal_only(PRINCIPAL_ONLY_DETAIL))
_REFUSE_DEMO = Depends(refuse_demo_reader)
PROGRESS_ONLY_DETAIL = (
    f"Only {ACCOUNT_OWNER} can change a goal itself, mark it done or reopen it. "
    "You can report its progress and whether it is on track."
)
_PROGRESS_FIELDS = frozenset({"current", "status"})


def _audit_write(
    request: Request, event: str, *, department: str | None = None,
    goal_id: int | None = None, fields: Iterable[object] = (),
) -> None:
    """One audit row per department or goal change: who (principal or
    teammate, and their People id), the route, the object's id and the names
    of the fields sent. No values and no free text. Private, like the other
    rows that name a person's change (a teammate reads it only as theirs)."""
    from openexecutive.api.routes.chat import _resolve_caller_person_id

    try:
        from openexecutive.audit import log_event as audit_log

        principal = caller_is_the_principal(request)
        # A route called as a function in a chat turn (app_control's do_in_app)
        # has no HTTP method or matched route: it is named for that tool.
        route = getattr(request, "scope", {}).get("route")
        method = getattr(request, "method", "")
        details: dict[str, object] = {
            "route": f"{method} {getattr(route, 'path', '')}" if method else "do_in_app",
            "person_id": _resolve_caller_person_id(request),
            "fields": sorted(str(f) for f in fields),
        }
        if department is not None:
            details["department_slug"] = department
        if goal_id is not None:
            details["goal_id"] = goal_id
        audit_log(
            event, event.replace("_", " ").capitalize(),
            actor="principal" if principal else "teammate",
            details=details, department=department, private=True,
        )
    except Exception:  # noqa: BLE001 - the change already landed.
        logger.warning("%s audit row failed", event, exc_info=True)

@router.get(
    "/departments", response_model=list[DepartmentState],
    dependencies=[Depends(refuse_demo_reader), _MEMBER_ONLY],
)
def list_departments() -> list[DepartmentState]:
    """List all departments with their Goals."""
    # Read straight through the store (not the cache) so the API view is always
    # fresh; the registry cache is for the per-turn prompt-block path only.
    return [_with_level(state) for state in store.list_departments()]


@router.get(
    "/departments/{slug}", response_model=DepartmentDetail,
    dependencies=[Depends(refuse_demo_reader), _MEMBER_ONLY],
)
def get_department(slug: str) -> DepartmentDetail:
    state = store.get_department(slug)
    if state is None:
        raise HTTPException(status_code=404, detail="Unknown department")
    return _detail(state)


# --------------------------------------------------------------------------- #
# Department mutation
# --------------------------------------------------------------------------- #

@router.post("/departments", response_model=DepartmentState, status_code=status.HTTP_201_CREATED, dependencies=[_REFUSE_DEMO, _PRINCIPAL_ONLY])
def create_department(body: DepartmentCreate, request: Request) -> DepartmentState:
    """Create a new custom department. Slug is auto-derived from title."""
    try:
        state = store.create_department(body.title, mission=body.mission)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    registry.invalidate()
    _audit_write(request, "department_created", department=state.config.slug,
                 fields=body.model_fields_set)
    return state


@router.delete("/departments/{slug}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[_REFUSE_DEMO, _PRINCIPAL_ONLY])
def delete_department(slug: str, request: Request) -> Response:
    """Delete a department and all its Goals."""
    if store.get_department(slug) is None:
        raise HTTPException(status_code=404, detail="Unknown department")
    store.delete_department(slug)
    registry.invalidate()
    _audit_write(request, "department_deleted", department=slug)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/departments/{slug}", response_model=DepartmentDetail, dependencies=[_REFUSE_DEMO, _PRINCIPAL_ONLY])
def patch_department(slug: str, patch: DepartmentPatch, request: Request) -> DepartmentDetail:
    before = store.get_department(slug)
    if before is None:
        raise HTTPException(status_code=404, detail="Unknown department")

    raw = patch.model_dump(exclude_unset=True)
    if not raw:
        return _detail(before)

    # An unparseable spec would be stored and then silently skipped by the
    # scheduler, so reject it here. Only an exactly empty spec means "no
    # cadence" (the scheduler's own check is `if not spec`).
    for name, spec in (patch.cadences or {}).items():
        if spec and not is_valid_cadence_spec(spec):
            raise HTTPException(
                status_code=422,
                detail=f"Invalid {name} cadence {spec!r}: use {CADENCE_FORMATS_HINT}.",
            )

    # A department head is chased by check-ins and routed approvals, so a new
    # head must be a team member. One of the principal's contacts gets exactly
    # the answer an id that does not exist gets — no name, nothing that tells
    # the caller (any signed-in user may PATCH a department) a contact is
    # there. An unchanged head is not re-checked, so saving the other settings
    # never fails over a head set before this rule.
    if (
        "head_person_id" in raw
        and patch.head_person_id is not None
        and patch.head_person_id != _must_get(slug).config.head_person_id
    ):
        from openexecutive.people.store import get_person

        head = get_person(patch.head_person_id)
        if head is None or head.kind != "team":
            raise HTTPException(
                status_code=422,
                detail=f"person_id {patch.head_person_id} is not on the team.",
            )

    store.update_department(
        slug,
        title=patch.title,
        charter=patch.charter,
        # Use _UNSET when the field was not present in the request so "not
        # provided" and "explicitly null (clear)" are distinguishable.
        head_person_id=patch.head_person_id if "head_person_id" in raw else _UNSET,
        head_persona_slug=patch.head_persona_slug,
        cadences=patch.cadences,
        headcount=patch.headcount,
        budget_usd=patch.budget_usd,
        slack_channel_id=patch.slack_channel_id if "slack_channel_id" in raw else _UNSET,
        discord_channel_id=patch.discord_channel_id if "discord_channel_id" in raw else _UNSET,
        telegram_chat_id=patch.telegram_chat_id if "telegram_chat_id" in raw else _UNSET,
        watched_entities=patch.watched_entities,
    )
    registry.invalidate()
    _audit_write(request, "department_updated", department=slug, fields=raw)
    # A changed check-in cadence takes effect now: the pending check-in on the
    # old schedule is cancelled and the next one on the new schedule queued
    # (none when it was switched off with an empty spec).
    if (
        patch.cadences is not None
        and patch.cadences.get("check_in", "") != before.config.cadences.get("check_in", "")
    ):
        try:
            reschedule_check_in(slug)
        except Exception:  # noqa: BLE001 - the edit is saved; a failed re-time keeps the old row.
            logger.exception("departments.patch: could not re-time %r's check-in", slug)
    return _detail(_must_get(slug))


# --------------------------------------------------------------------------- #
# Goal routes (primary)
# --------------------------------------------------------------------------- #

def _current_period_value(period_type: str) -> str:
    """The current period's label in the user's zone — what the goal editor
    and `create_goal` fill in when no period is given."""
    from openexecutive.orchestrator.department_tools import (
        _today_local,
        default_period_value,
    )

    try:
        today = _today_local()
    except Exception:  # noqa: BLE001 - a zone read must not fail the create.
        today = datetime.now(UTC).date()
    return default_period_value(period_type, today)


def _check_owner(person_id: int | None) -> None:
    if person_id is None:
        return
    from openexecutive.people import store as people_store

    person = people_store.get_person(person_id)
    # A goal is owned by someone on the team, never an outside contact.
    if person is None or not person.active or person.kind != "team":
        raise HTTPException(status_code=422, detail="Unknown owner")


def _create_goal(slug: str | None, body: GoalCreate, request: Request) -> Goal:
    if slug is not None and store.get_department(slug) is None:
        raise HTTPException(status_code=404, detail="Unknown department")
    _check_owner(body.owner_person_id)
    period_value = (body.period_value or "").strip() or _current_period_value(body.period_type)
    goal_id = store.insert_goal(
        slug,
        owner_person_id=body.owner_person_id,
        period_type=body.period_type,
        period_value=period_value,
        key_result=body.key_result,
        target=body.target,
        current=body.current,
        status=body.status,
    )
    goal = store.get_goal(goal_id)
    if goal is None:
        # Inserted but missing on read-back — only plausible cause is a
        # concurrent delete; surface as 500 so the UI can refresh.
        raise HTTPException(status_code=500, detail="Goal vanished after insert")
    registry.invalidate()
    _audit_write(request, "goal_created", department=slug, goal_id=goal_id, fields=body.model_fields_set)
    return goal


def _patch_goal(slug: str | None, goal_id: int, body: GoalPatch, request: Request) -> Goal:
    """``slug`` None = the department-free ``/goals/{id}`` route, which may
    reach any goal; a department route reaches only that department's.
    Anyone but the principal may send only progress (``_PROGRESS_FIELDS``)."""
    existing = store.get_goal(goal_id)
    if existing is None or (slug is not None and existing.department_slug != slug):
        raise HTTPException(status_code=404, detail="Unknown Goal for department")
    sent = body.model_fields_set
    if not caller_is_the_principal(request) and (
        not sent <= _PROGRESS_FIELDS or body.status == "done" or existing.status == "done"
    ):
        raise HTTPException(status_code=403, detail=PROGRESS_ONLY_DETAIL)
    if (
        "current" in sent and len((body.current or "").strip()) > TEAM_PROGRESS_MAX_CHARS
        and not caller_is_the_principal(request)
    ):
        raise HTTPException(status_code=422, detail=TEAM_PROGRESS_TOO_LONG)
    moves: dict[str, object] = {}
    if "owner_person_id" in sent:
        _check_owner(body.owner_person_id)
        moves["owner_person_id"] = body.owner_person_id
    if "department_slug" in sent:
        if body.department_slug and store.get_department(body.department_slug) is None:
            raise HTTPException(status_code=422, detail="Unknown department")
        moves["department_slug"] = body.department_slug or None
    # A person changing the status grades the goal: it counts as checked, so
    # a goal they move back to on track doesn't read "not checked yet".
    # Stamped before update_goal sets updated_at, so the edit stays newer
    # than the stamp and the next check-in or goal review still grades it.
    if body.status is not None and body.status != existing.status:
        moves["last_reviewed_at"] = datetime.now(UTC).isoformat()
    store.update_goal(
        goal_id,
        period_type=body.period_type,
        period_value=body.period_value,
        key_result=body.key_result,
        target=body.target,
        current=body.current,
        status=body.status,
        **moves,  # type: ignore[arg-type]
    )
    updated = store.get_goal(goal_id)
    if updated is None:
        raise HTTPException(status_code=404, detail="Goal vanished mid-update")
    registry.invalidate()
    _audit_write(request, "goal_updated", department=updated.department_slug, goal_id=goal_id, fields=sent)
    return updated


def _delete_goal_impl(slug: str | None, goal_id: int, request: Request) -> None:
    existing = store.get_goal(goal_id)
    if existing is None or (slug is not None and existing.department_slug != slug):
        raise HTTPException(status_code=404, detail="Unknown Goal for department")
    store.delete_goal(goal_id)
    registry.invalidate()
    _audit_write(request, "goal_deleted", department=existing.department_slug, goal_id=goal_id)


@router.post(
    "/departments/{slug}/goals",
    response_model=Goal,
    status_code=status.HTTP_201_CREATED,
    dependencies=[_REFUSE_DEMO, _PRINCIPAL_ONLY],
)
def create_goal(slug: str, body: GoalCreate, request: Request) -> Goal:
    return _create_goal(slug, body, request)


# What the team works on is not a demo person's to read.
@router.get("/goals", response_model=list[GoalView], dependencies=[Depends(refuse_demo_reader), _MEMBER_ONLY])
def list_all_goals(request: Request) -> list[GoalView]:
    """Every goal, with or without a department, with its owner resolved. A
    demo person reads no other demo person as an owner and the principal by
    role only (people.demo), as on Home."""
    from openexecutive.departments.goals import list_goal_views

    watching = _watching_by_goal()
    views = [
        GoalView(
            **v.goal.model_dump(),
            owner_id=v.owner_id,
            owner_name=v.owner_name,
            department_title=v.department_title,
            watching=watching.get(v.goal.id or 0, []),
        )
        for v in list_goal_views()
    ]
    return _goals_for_demo_viewer(request, views)


def _goals_for_demo_viewer(request: Request, views: list[GoalView]) -> list[GoalView]:
    """``views`` as the caller may read them. For a demo caller: an owner who
    is another demo person is left out, and the principal is named by role.
    Fails closed: when the roster can't be read, nothing is shown."""
    from openexecutive.api import caller as api_caller
    from openexecutive.api.routes.chat import _resolve_caller_person_id
    from openexecutive.api.routes.today import principal_by_role_for
    from openexecutive.people.demo import is_demo_person
    from openexecutive.people.store import list_people

    caller = _resolve_caller_person_id(request)
    if caller is None:
        # Someone signed in whom the roster can't place (or can't be read
        # for) is no one's to show the principal's goals to, once there is a
        # principal; before one, everyone signed in may see them.
        if not api_caller.signed_in(request):
            return views
        try:
            from openexecutive.people.store import find_principal_person

            claimed = find_principal_person() is not None
        except Exception:
            logger.warning("goals: reading the principal failed — withholding the goals", exc_info=True)
            return []
        return [] if claimed else views
    if not is_demo_person(caller):
        return views
    try:
        others = {
            p.id for p in list_people(include_archived=True, include_suspended=True)
            if p.demo and p.id != caller
        }
    except Exception:
        logger.warning("goals: reading the demo people failed — leaving owners out", exc_info=True)
        others = None
    for view in views:
        if others is None or view.owner_id in others:
            view.owner_id, view.owner_name = None, ""
    shown = principal_by_role_for(caller, views)
    # The principal's name couldn't be checked: their texts could hold it.
    return [] if shown is None else shown


class GoalWeekLine(BaseModel):
    text: str
    at: str


class GoalWaitingLine(BaseModel):
    text: str
    at: str
    # The card on Home (``/?card=<id>``), when it can be found.
    card_id: int | None = None


class GoalWeekOut(BaseModel):
    done: list[GoalWeekLine]
    waiting: list[GoalWaitingLine]


class GoalWeeksOut(BaseModel):
    # Goal id (as a string, JSON keys) -> what was done for it.
    goals: dict[str, GoalWeekOut]


# "See everything" reads this far back.
GOAL_ACTIVITY_DAYS = 90


def _goal_weeks(goal_ids: list[int], request: Request, days: int) -> GoalWeeksOut:
    """What the Executive did for each goal (``departments.goal_week``), as
    the caller may see it: the owner sees everything, anyone else the
    shared lines and their own."""
    from openexecutive.api.routes.chat import _resolve_caller_person_id
    from openexecutive.api.routes.people import caller_is_principal
    from openexecutive.departments.goal_week import goal_week

    principal = caller_is_principal(request)
    viewer = None if principal else _resolve_caller_person_id(request)
    weeks = goal_week(goal_ids, days=days, principal=principal, viewer=viewer)
    return GoalWeeksOut(goals={
        str(goal_id): GoalWeekOut(
            done=[GoalWeekLine(text=line.text, at=line.at) for line in week.done],
            waiting=[GoalWaitingLine(text=w.text, at=w.at, card_id=w.card_id) for w in week.waiting],
        )
        for goal_id, week in weeks.items()
    })


@router.get("/goals/week", response_model=GoalWeeksOut)
def goals_this_week(request: Request) -> GoalWeeksOut:
    """For every goal, what the Executive did for it in the last seven days
    and what waits on the owner: the Goals page's "What I did for this goal
    this week"."""
    ids = [g.id for g in store.list_all_goals() if g.id is not None]
    return _goal_weeks(ids, request, 7)


@router.get("/goals/{goal_id}/activity", response_model=GoalWeekOut)
def goal_activity(goal_id: int, request: Request) -> GoalWeekOut:
    """Everything the Executive did for one goal in the last 90 days: the
    Goals page's "See everything"."""
    if store.get_goal(goal_id) is None:
        raise HTTPException(status_code=404, detail="Goal not found")
    return _goal_weeks([goal_id], request, GOAL_ACTIVITY_DAYS).goals[str(goal_id)]


def _watching_by_goal() -> dict[int, list[str]]:
    """``{goal id: names of its watches}``; empty when the watch list can't
    be read (the goals still list)."""
    try:
        from openexecutive.monitoring import store as watch_store
        from openexecutive.monitoring.describe import watch_title

        return {
            goal_id: [watch_title(item) for item in items]
            for goal_id, items in watch_store.watches_for_goals().items()
        }
    except Exception:
        logger.debug("goals: watch list unavailable", exc_info=True)
        return {}


@router.post("/goals", response_model=Goal, status_code=status.HTTP_201_CREATED, dependencies=[_REFUSE_DEMO, _PRINCIPAL_ONLY])
def create_goal_in_area(body: GoalCreateInArea, request: Request) -> Goal:
    """Add a goal. With ``area`` blank it has no department; a named area is
    matched to an existing department by slug or title, else created (like
    ``POST /departments``, with no specialist; its goals are then graded by
    the weekly goal review, ``departments.goal_review``)."""
    title = body.area.strip()
    store.initialize_db()
    slug: str | None = None
    if title:
        known = [d.config for d in store.list_departments()]
        match = store.match_department(title, known)
        if match is None:
            try:
                match = store.create_department(title).config
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            registry.invalidate()
            _audit_write(request, "department_created", department=match.slug, fields=("title",))
        slug = match.slug
    return _create_goal(slug, GoalCreate.model_validate(body.model_dump(exclude={"area"})), request)


@router.patch(
    "/goals/{goal_id}", response_model=Goal,
    dependencies=[Depends(refuse_demo_reader), _MEMBER_ONLY],
)
def patch_any_goal(goal_id: int, body: GoalPatch, request: Request) -> Goal:
    """Edit a goal wherever it is, including moving it between departments
    (``department_slug``, null = none) or owners (``owner_person_id``)."""
    return _patch_goal(None, goal_id, body, request)


@router.delete("/goals/{goal_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[_REFUSE_DEMO, _PRINCIPAL_ONLY])
def delete_any_goal(goal_id: int, request: Request) -> Response:
    _delete_goal_impl(None, goal_id, request)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch(
    "/departments/{slug}/goals/{goal_id}", response_model=Goal,
    dependencies=[Depends(refuse_demo_reader), _MEMBER_ONLY],
)
def patch_goal(slug: str, goal_id: int, body: GoalPatch, request: Request) -> Goal:
    return _patch_goal(slug, goal_id, body, request)


@router.delete(
    "/departments/{slug}/goals/{goal_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[_REFUSE_DEMO, _PRINCIPAL_ONLY],
)
def delete_goal(slug: str, goal_id: int, request: Request) -> Response:
    _delete_goal_impl(slug, goal_id, request)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------- #
# Legacy /okrs aliases — deprecated, removed at Sunset
# --------------------------------------------------------------------------- #

@router.post(
    "/departments/{slug}/okrs",
    response_model=Goal,
    status_code=status.HTTP_201_CREATED,
    deprecated=True,
    summary="Deprecated alias for POST /departments/{slug}/goals",
    dependencies=[_REFUSE_DEMO, _PRINCIPAL_ONLY],
)
def create_okr_alias(slug: str, body: dict, response: Response, request: Request) -> Goal:
    _set_deprecated_headers(response, f"/departments/{slug}/goals")
    try:
        parsed = GoalCreate(**_translate_legacy_body(body))
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _create_goal(slug, parsed, request)


@router.patch(
    "/departments/{slug}/okrs/{okr_id}",
    response_model=Goal,
    deprecated=True,
    summary="Deprecated alias for PATCH /departments/{slug}/goals/{goal_id}",
    dependencies=[Depends(refuse_demo_reader), _MEMBER_ONLY],
)
def patch_okr_alias(slug: str, okr_id: int, body: dict, response: Response, request: Request) -> Goal:
    _set_deprecated_headers(response, f"/departments/{slug}/goals/{okr_id}")
    try:
        parsed = GoalPatch(**_translate_legacy_body(body))
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _patch_goal(slug, okr_id, parsed, request)


@router.delete(
    "/departments/{slug}/okrs/{okr_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    deprecated=True,
    summary="Deprecated alias for DELETE /departments/{slug}/goals/{goal_id}",
    dependencies=[_REFUSE_DEMO, _PRINCIPAL_ONLY],
)
def delete_okr_alias(slug: str, okr_id: int, response: Response, request: Request) -> Response:
    _delete_goal_impl(slug, okr_id, request)
    # Even with 204 the response body is empty; headers still ride along.
    response.status_code = status.HTTP_204_NO_CONTENT
    _set_deprecated_headers(response, f"/departments/{slug}/goals/{okr_id}")
    return response


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _must_get(slug: str) -> DepartmentState:
    state = store.get_department(slug)
    if state is None:
        # Should be impossible — caller verified existence — but raising 500
        # is more honest than returning a synthetic empty state.
        raise HTTPException(status_code=500, detail="Department vanished")
    return state
