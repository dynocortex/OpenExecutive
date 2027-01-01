"""HTTP surface for the workflows package.

Endpoints:
- GET    /workflows                       List available workflows with metadata
- GET    /workflows/{name}                Get one workflow's metadata + input schema
- POST   /workflows/{name}/runs           Start a run; streams progress as SSE
                                          (403 for a principal-only one unless the principal,
                                          409 while paused for one that acts on its own)
- GET    /workflows/runs                  List recent runs across all workflows
- GET    /workflows/runs/{run_id}         Get a specific past run (with artifact)
- POST   /workflows/runs/{run_id}/rerun   Run a failed scheduled run again
- DELETE /workflows/runs/{run_id}         Delete a past run
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from openexecutive.api import caller as api_caller
from openexecutive.api.demo_gate import refuse_demo_reader
from openexecutive.api.owner_words import ACCOUNT_OWNER
from openexecutive.workflows import (
    get_workflow,
    list_workflows,
    run_control,
)
from openexecutive.workflows.dynamic_models import (
    TOOL_NAME_RE,
    ActionStepSpec,
    DynamicWorkflowDef,
)
from openexecutive.workflows.dynamic_store import (
    activate_if_unchanged,
    delete_definition,
    get_definition,
    get_owner,
    list_definitions,
    save_if_unchanged,
    set_active,
)
from openexecutive.workflows.gate import checkpoint_gate
from openexecutive.workflows.persistence import (
    complete_run,
    create_run,
    delete_run,
    fail_run,
    get_run,
    initialize_runs_db,
    list_runs,
    run_visible_to,
    stored_artifact,
)
from openexecutive.workflows.tool_catalog import resolve as resolve_tools_catalog
from openexecutive.workflows.tool_catalog import search as search_tools_catalog
from openexecutive.workflows.tool_catalog import validate_definition_and_tools
from openexecutive.workflows.wait_for_human import WaitForHumanEvent

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/workflows")
async def list_workflow_meta() -> dict[str, Any]:
    """Public catalog of available workflows."""
    return {"workflows": [w.meta().model_dump() for w in list_workflows()]}


@router.get("/workflows/runs")
async def list_workflow_runs(
    request: Request, workflow: str | None = None, limit: int = 100
) -> dict[str, Any]:
    """Recent runs across all workflows (or filtered by workflow name) that
    the caller may see (``_run_reader``): for the principal and an active,
    non-demo teammate the team's and their own (``persistence.run_visible_to``);
    for anyone else only the runs they started."""
    initialize_runs_db()
    caller, team = _run_reader(request)
    if team:
        runs = list_runs(workflow_name=workflow, limit=limit, visible_to=caller)
    elif caller is None:
        runs = []
    else:
        runs = list_runs(workflow_name=workflow, limit=limit, visible_to=caller, started_by=caller)
    return {"runs": runs}


def _caller_person_id(request: Request) -> int | None:
    from openexecutive.api.routes.chat import _resolve_caller_person_id

    return _resolve_caller_person_id(request)


def _run_reader(request: Request) -> tuple[int | None, bool]:
    """``(caller, team)``: the caller's People id, and whether they read the
    team's runs: the principal and an active, non-demo People entry do. A
    demo person, a suspended or archived entry, a signed-in email on no
    entry, a service call or a roster that can't be read does not
    (``today._audience_for``, which fails closed)."""
    from openexecutive.api.routes.today import _audience_for

    caller = _caller_person_id(request)
    audience = _audience_for(caller)
    return caller, audience is None or not audience.demo


def _visible_run(run_id: str, request: Request, *, awaited_may_see: bool = False) -> dict[str, Any]:
    """The run, or 404 — also for someone else's, so its existence is not
    revealed either. A caller who doesn't read the team's runs
    (``_run_reader``) sees only the runs they started; ``awaited_may_see``
    also lets them see the one waiting on them (to answer it)."""
    run = get_run(run_id)
    caller, team = _run_reader(request)
    if run is None or not run_visible_to(run, caller):
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    if not team:
        mine = caller is not None and run.get("owner_person_id") == caller
        awaited = awaited_may_see and caller is not None and run.get("awaiting_person_id") == caller
        if not (mine or awaited):
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    return run


@router.get("/workflows/runs/{run_id}")
async def get_workflow_run(run_id: str, request: Request) -> dict[str, Any]:
    """Full record of one run, including the artifact if complete.

    `resume_state_json` is replaced by a small `resume_progress` summary. The
    payload holds the full text of every step completed before the gate, and
    the run-detail page POLLS this endpoint while a run is unfinished — so
    returning it would re-send the whole run body every few seconds to render
    a progress list that only needs the step ids.
    """
    # The person a run waits on may open it to answer it (a sign-off card on
    # their Home links here), as POST …/decision lets them; once it no longer
    # waits, it's back to the run's own readers.
    run = _visible_run(run_id, request, awaited_may_see=True)
    caller, team = _run_reader(request)
    if not team and run.get("owner_person_id") != caller and run.get("status") != "awaiting_human":
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    run["resume_progress"] = _resume_progress(run.pop("resume_state_json", None))
    run["rerunnable"] = _rerunnable(run)
    return run


def _rerunnable(run: dict[str, Any]) -> bool:
    """Whether Run again can queue this run (a failed scheduled one), so the
    run page offers the button only where it works."""
    if run.get("status") != "error":
        return False
    from openexecutive.workflows.failure_alerts import RerunRefused, rerun_target

    try:
        rerun_target(run)
    except RerunRefused:
        return False
    return True


@router.delete("/workflows/runs/{run_id}")
async def delete_workflow_run(run_id: str, request: Request) -> dict[str, str]:
    """Delete a finished run. The principal's, or a teammate's for a run
    they started (a team run is the principal's alone, as with Stop); a run
    still going or waiting on someone is refused until it is stopped."""
    from openexecutive.api.routes.people import caller_is_principal
    from openexecutive.workflows.persistence import STOPPABLE

    run = _visible_run(run_id, request)
    owner = run.get("owner_person_id")
    caller = _caller_person_id(request)
    if not caller_is_principal(request) and (owner is None or owner != caller):
        raise HTTPException(status_code=403, detail="Only the owner can delete the team's runs.")
    if run.get("status") in STOPPABLE:
        raise HTTPException(status_code=409, detail="This run hasn't finished. Stop it first.")
    if not delete_run(run_id):
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    from openexecutive.audit import log_event as audit_log

    audit_log(
        "workflow_run_deleted",
        f"Deleted run {run_id}",
        actor="user",
        details={"run_id": run_id, "by_person_id": caller},
        private=True,
        private_to_person=owner if isinstance(owner, int) else None,
    )
    return {"status": "deleted", "run_id": run_id}


def _has_private_result(workflow_name: Any) -> bool:
    """Whether the workflow's runs are private to the principal
    (``Workflow.private_result``). One that no longer exists isn't."""
    try:
        return bool(getattr(get_workflow(str(workflow_name or "")), "private_result", False))
    except KeyError:
        return False


@router.post("/workflows/runs/{run_id}/stop")
async def stop_workflow_run(run_id: str, request: Request) -> dict[str, str]:
    """Stop a run that hasn't finished (Stop run on its page, Stop in Runs).

    Nothing more runs; what it already did stays done. Who may stop it is
    the principal, or a teammate for a run they started.
    """
    from openexecutive.api.routes.people import caller_is_principal
    from openexecutive.workflows.persistence import stop_run

    run = _visible_run(run_id, request)
    if not caller_is_principal(request):
        caller = _caller_person_id(request)
        if caller is None or run.get("owner_person_id") != caller:
            raise HTTPException(status_code=403, detail="Only the owner can stop the team's runs.")
    if not stop_run(run_id):
        raise HTTPException(status_code=409, detail="This run has already finished.")
    run_control.stop(run_id)
    from openexecutive.audit import log_event as audit_log

    audit_log(
        "workflow_run_stopped",
        f"Stopped: {run.get('title') or run.get('workflow_name')}",
        actor="user",
        details={"run_id": run_id},
        # The title of a report private to the principal can name a client.
        private=_has_private_result(run.get("workflow_name")),
    )
    return {"status": "stopped", "run_id": run_id}


@router.post("/workflows/runs/{run_id}/rerun")
def rerun_workflow_run(run_id: str, request: Request) -> dict[str, Any]:
    """Run a failed scheduled run again (the Run again on its Home card).

    A plain ``def`` so FastAPI runs it in the threadpool: ``queue_rerun``
    takes a threading lock around SQLite work, which must not block the
    event loop.

    Queues the same scheduled action, due now, which delivers the way the
    scheduled run would have. The principal may, and for a saved workflow
    also the person it delivers to. A run someone started from /jobs is
    started again from its page instead (409).
    """
    from openexecutive.api.routes.people import caller_is_principal
    from openexecutive.workflows.failure_alerts import (
        RerunRefused,
        queue_rerun,
        rerun_target,
    )

    run = _visible_run(run_id, request)
    try:
        _kind, _ref, assignee = rerun_target(run)
    except RerunRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    caller = _caller_person_id(request)
    if not caller_is_principal(request) and (assignee is None or caller != assignee):
        raise HTTPException(
            status_code=403, detail=f"Only {ACCOUNT_OWNER}, or the person it goes to, can run it again."
        )
    try:
        # Spent for whoever asked for it again (the scheduler binds them).
        action_id = queue_rerun(run, started_by=caller)
    except RerunRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    from openexecutive.audit import log_event as audit_log

    audit_log(
        "workflow_rerun",
        f"Run again: {run.get('title') or run.get('workflow_name')}",
        actor="user",
        details={"run_id": run_id, "action_id": action_id},
    )
    return {"status": "queued", "run_id": run_id, "action_id": action_id}


_WEB_DECISIONS = {"approve", "reject"}


@router.post("/workflows/runs/{run_id}/decision")
async def decide_workflow_run(run_id: str, request: Request) -> dict[str, Any]:
    """Answer a run waiting for a yes/no sign-off from the web app.

    The same resolution a chat reply produces, so the run resumes exactly as
    it would have. Only the person the run is waiting on — or the principal —
    may answer; free-text / numeric / document requests still need a reply in
    chat, since there is nothing here to parse.
    """
    from openexecutive.api.routes.chat import _resolve_caller_person_id
    from openexecutive.people.store import is_principal_or_self
    from openexecutive.workflows.resumer import apply_resolution
    from openexecutive.workflows.wait_for_human import WaitForHumanResolution

    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = {}
    decision = body.get("decision") if isinstance(body, dict) else None
    if decision not in _WEB_DECISIONS:
        raise HTTPException(status_code=422, detail="decision must be 'approve' or 'reject'")
    run = _visible_run(run_id, request, awaited_may_see=True)
    if run.get("status") != "awaiting_human":
        raise HTTPException(status_code=409, detail="This run isn't waiting for an answer.")
    try:
        gate = json.loads(run.get("state_json") or "{}")
    except json.JSONDecodeError:
        gate = {}
    if not isinstance(gate, dict) or gate.get("expected_reply_shape", "approve_reject") != "approve_reject":
        raise HTTPException(
            status_code=409, detail="This request needs a written reply — answer it in chat."
        )
    awaiting = run.get("awaiting_person_id")
    caller = _resolve_caller_person_id(request)
    if not is_principal_or_self(caller, awaiting):
        raise HTTPException(
            status_code=403, detail=f"Only the person this is waiting on, or {ACCOUNT_OWNER}, can answer."
        )
    assert caller is not None  # is_principal_or_self refuses an unresolved caller
    resolution = WaitForHumanResolution(
        run_id=run_id,
        reply_text=f"[{decision} from the web app]",
        source_channel="web",
        parsed_decision={"decision": decision, "note": "answered in the web app"},
        person_id=caller,
    )
    from openexecutive.workflows.persistence import RunInputNotRecorded

    try:
        applied = await apply_resolution(run_id, resolution)
    except RunInputNotRecorded:
        raise HTTPException(
            status_code=503, detail="Your answer couldn't be recorded just now. Try again in a moment."
        ) from None
    if not applied:
        raise HTTPException(status_code=409, detail="This run was answered already.")
    return {"status": "resolved", "run_id": run_id, "decision": decision}


# -----------------------------------------------------------------------------
# Dynamic (user-created) workflow CRUD. Declared BEFORE "/workflows/{name}" so
# the literal "custom" segment isn't captured by the {name} path parameter.
# -----------------------------------------------------------------------------


_TOOL_SEARCH_MAX_QUERY = 200


@router.get("/workflows/tools/search")
async def search_workflow_tools(q: str = "") -> dict[str, Any]:
    """Tools an action step can use that match ``q`` (built-ins + MCP gateway).

    Backs the advanced editor's tool picker. Literal path, declared before
    ``/workflows/{name}``.
    """
    query = q.strip()[:_TOOL_SEARCH_MAX_QUERY]
    if not query:
        return {"tools": []}
    return {"tools": [t.as_dict() for t in await search_tools_catalog(query)]}


_TOOL_DESCRIBE_MAX_NAMES = 32


@router.get("/workflows/tools/describe")
async def describe_workflow_tools(names: str = "") -> dict[str, Any]:
    """Exact-name lookup for a comma-separated list of tool names.

    Lets the review card and the advanced editor label each approved tool
    (description, reads-only) — the definition itself only stores names.
    Unknown names are simply absent from the result.
    """
    # Only well-formed, distinct names: each non-built-in one costs a gateway
    # search, so junk must not fan out into the shared MCP session.
    wanted = list(
        dict.fromkeys(n.strip() for n in names.split(",") if TOOL_NAME_RE.match(n.strip()))
    )[:_TOOL_DESCRIBE_MAX_NAMES]
    if not wanted:
        return {"tools": []}
    found = await resolve_tools_catalog(wanted)
    return {"tools": [found[n].as_dict() for n in wanted if n in found]}


def _with_owner(defn: DynamicWorkflowDef) -> dict[str, Any]:
    """A definition as the UI sees it: its fields plus who created it.

    ``owner_person_id`` is server-managed (a column, not a definition field),
    so a client echoing it back in a body has no effect.
    """
    return {**defn.model_dump(), "owner_person_id": get_owner(defn.name)}


def _refuse_unless_creator(
    defn: DynamicWorkflowDef, request: Request, owner_id: int | None, *, stored: bool = False,
) -> None:
    """403 when ``defn`` sends email as its creator or reads their mail and
    the caller isn't that creator, verified, or it reads and does what a run
    may not after reading mail (``workflow_email.save_refusal``)."""
    from openexecutive.delegation.workflow_email import save_refusal

    # The copy being replaced: only who may change it (an edit may be what
    # takes out a tool it may no longer list).
    refused = save_refusal(defn, api_caller.caller(request), owner_id, check_tools=not stored)
    if refused is not None:
        raise HTTPException(status_code=403, detail=refused)


def _delete_rule(request: Request) -> Callable[[int | None], bool]:
    """Who may delete, change or switch a custom workflow, with the caller
    looked up once: given a workflow's creator, whether the caller may. The
    person who created it may, and so may the principal. One with no recorded
    creator is the principal's, and an install with no principal yet is never
    locked out (``chat._caller_is_principal_or_unclaimed``). A saved
    workflow's steps run as its creator (``workflows.action_step``), so one
    teammate doesn't delete, rewrite or switch another's. Running stays
    shared: a run started by hand is the caller's own. Chat's changes keep the
    same rule (``orchestrator.workflow_change.may_read``). Fails closed.

    The delete half is ported from upstream OpenExecutive
    (ForeactLabs/OpenExecutive#843, Apache-2.0); change and switch are ours."""
    from openexecutive.api.routes.chat import (
        _caller_is_principal_or_unclaimed,
        _resolve_caller_person_id,
    )

    if _caller_is_principal_or_unclaimed(request):
        return lambda _owner: True
    try:
        caller = _resolve_caller_person_id(request)
    except Exception:
        logger.exception("workflows: caller lookup failed, change refused")
        caller = None
    return lambda owner: caller is not None and owner is not None and caller == owner


def _may_delete(name: str, request: Request) -> bool:
    """Whether the caller may delete, change or switch the custom workflow
    ``name`` (``_delete_rule``). Fails closed."""
    rule = _delete_rule(request)
    try:
        return rule(get_owner(name))
    except Exception:
        logger.exception("workflows: creator lookup failed, change refused")
        return False


NOT_YOURS_DETAIL = "Only the person who created this workflow or the account owner can change or delete it."


def _refuse_unless_may_change(name: str, request: Request) -> None:
    if not _may_delete(name, request):
        raise HTTPException(status_code=403, detail=NOT_YOURS_DETAIL)


# The workflow designer's definitions are not a demo person's to read.
@router.get("/workflows/custom", dependencies=[Depends(refuse_demo_reader)])
async def list_custom_workflows(request: Request) -> dict[str, Any]:
    """All dynamic definitions (active and inactive) for the builder UI, each
    with ``can_delete`` and ``can_change`` for this caller (``_delete_rule``;
    one rule, two names, so the UI can say which control it hides)."""
    rule = _delete_rule(request)
    definitions = []
    for d in list_definitions(active_only=False):
        row = _with_owner(d)
        allowed = rule(row["owner_person_id"])
        definitions.append({**row, "can_delete": allowed, "can_change": allowed})
    return {"definitions": definitions}


@router.post("/workflows/custom", status_code=201)
async def create_custom_workflow(request: Request) -> dict[str, Any]:
    """Create a new dynamic workflow definition from a builder-UI submission.

    The signed-in caller becomes its owner — the person asked to approve its
    first write to a new target.
    """
    from openexecutive.api.routes.chat import _resolve_caller_person_id

    defn = await _parse_definition(request)
    exists = f"A custom workflow named {defn.name!r} already exists"
    if get_definition(defn.name) is not None:
        raise HTTPException(status_code=409, detail=exists)
    errors = await validate_definition_and_tools(defn)
    if errors:
        raise HTTPException(status_code=422, detail=errors)
    owner_person_id = _resolve_caller_person_id(request)
    _refuse_unless_creator(defn, request, owner_person_id)
    # Insert-only: a create racing another save of the same name is a 409,
    # never a silent overwrite of someone else's workflow (or its owner).
    stored = save_if_unchanged(defn, None, owner_person_id=owner_person_id)
    if stored is None:
        raise HTTPException(status_code=409, detail=exists)
    _sync_cadence(stored)
    return _with_owner(stored)


@router.get("/workflows/custom/{name}", dependencies=[Depends(refuse_demo_reader)])
async def get_custom_workflow(name: str, request: Request) -> dict[str, Any]:
    """One definition, with ``can_delete`` and ``can_change`` for this caller
    as the list gives them, so a page never offers what the server refuses."""
    defn = get_definition(name)
    if defn is None:
        raise HTTPException(status_code=404, detail=f"Custom workflow {name!r} not found")
    row = _with_owner(defn)
    allowed = _delete_rule(request)(row["owner_person_id"])
    return {**row, "can_delete": allowed, "can_change": allowed}


@router.put("/workflows/custom/{name}")
async def update_custom_workflow(name: str, request: Request) -> dict[str, Any]:
    # The row the caller is checked against is the row replaced: the write
    # below lands only if it is still this one (a delete and a colleague's
    # create of the same name during the awaits makes it a 409).
    before = get_definition(name)
    if before is None:
        raise HTTPException(status_code=404, detail=f"Custom workflow {name!r} not found")
    _refuse_unless_may_change(name, request)
    defn = await _parse_definition(request)
    if defn.name != name:
        raise HTTPException(
            status_code=422, detail="definition name does not match the path name"
        )
    errors = await validate_definition_and_tools(defn)
    if errors:
        raise HTTPException(status_code=422, detail=errors)
    # Sending as its creator: only they may change it, keeping it or adding it.
    owner = get_owner(name)
    _refuse_unless_creator(defn, request, owner)
    _refuse_unless_creator(before, request, owner, stored=True)
    stored = save_if_unchanged(defn, before)
    if stored is None:
        raise HTTPException(
            status_code=409,
            detail="This workflow changed while saving, so nothing was changed. Open it again.",
        )
    _sync_cadence(stored)
    return stored.model_dump()


@router.delete("/workflows/custom/{name}")
async def delete_custom_workflow(name: str, request: Request) -> dict[str, str]:
    from openexecutive.workflows.dynamic_cadence import cancel_cadence_rows

    if get_definition(name) is None:
        raise HTTPException(status_code=404, detail=f"Custom workflow {name!r} not found")
    _refuse_unless_may_change(name, request)
    cancel_cadence_rows(name)
    if not delete_definition(name):
        raise HTTPException(status_code=404, detail=f"Custom workflow {name!r} not found")
    return {"status": "deleted", "name": name}


@router.get("/workflows/custom/{name}/targets", dependencies=[Depends(refuse_demo_reader)])
async def list_approved_targets(name: str) -> dict[str, Any]:
    """Where this workflow's tool steps may write without asking again."""
    from openexecutive.workflows.approved_targets import list_targets

    if get_definition(name) is None:
        raise HTTPException(status_code=404, detail=f"Custom workflow {name!r} not found")
    return {"targets": list_targets(name)}


@router.delete("/workflows/custom/{name}/targets")
async def forget_approved_target(name: str, value: str, request: Request) -> dict[str, str]:
    """Forget one approved target; the next write there asks again. Its
    creator's or the principal's, like every other change (``_delete_rule``)."""
    from openexecutive.workflows.approved_targets import forget

    if get_definition(name) is None:
        raise HTTPException(status_code=404, detail=f"Custom workflow {name!r} not found")
    _refuse_unless_may_change(name, request)

    if not forget(name, value):
        raise HTTPException(status_code=404, detail="That target isn't approved for this workflow")
    return {"status": "forgotten", "name": name}


# Fields a reviewer can't see or that the server manages; the rest is what the
# review card shows, and what an activation must match.
_REVIEW_EXCLUDE = {"is_active", "created_at", "updated_at"}


def _reviewed_matches(stored: DynamicWorkflowDef, reviewed: Any) -> bool:
    """True when ``reviewed`` (the definition the user looked at) is ``stored``."""
    try:
        seen = DynamicWorkflowDef.model_validate(reviewed)
    except ValidationError:
        return False
    return seen.model_dump(exclude=_REVIEW_EXCLUDE) == stored.model_dump(exclude=_REVIEW_EXCLUDE)


@router.post("/workflows/custom/{name}/save-edit")
async def save_designer_edit(name: str, request: Request) -> dict[str, Any]:
    """Save the draft of a conversation that edits ``name``.

    The conversation is opened by ``POST /workflows/designer/edit``. This saves
    that session's own draft, never a definition the client sends, and only
    when it is the ``definition`` the user reviewed (a message that landed
    after the card loaded is a 409, so the click saves only what was shown)
    and the stored workflow is still the version the conversation opened on:
    an edit started before someone changed it or switched it off is a 409,
    not a silent overwrite. The stored on/off state is kept. Declared under
    ``/workflows/custom`` so whatever limits writes to custom workflows covers
    it too.
    """
    from openexecutive.api.routes import workflow_designer as designer_routes

    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = {}
    session_id = body.get("session_id") if isinstance(body, dict) else None
    if not isinstance(session_id, str) or not session_id:
        raise HTTPException(status_code=422, detail="session_id is required")
    if get_definition(name) is None:
        raise HTTPException(status_code=404, detail=f"Custom workflow {name!r} not found")
    # Saving a designer edit changes the workflow: its creator's or the
    # principal's, as PUT is (``_delete_rule``).
    _refuse_unless_may_change(name, request)
    session = designer_routes._get_session(session_id, request)
    with designer_routes._one_turn(session):
        original = session.original
        if session.editing != name or original is None:
            raise HTTPException(
                status_code=409, detail="That conversation is about a different workflow."
            )
        if session.phase != "draft" or session.draft is None:
            raise HTTPException(status_code=409, detail="There are no changes to save yet.")
        if not _reviewed_matches(session.draft.definition, body.get("definition")):
            raise HTTPException(
                status_code=409,
                detail="The draft changed since you reviewed it — check the latest version.",
            )
        defn = session.draft.definition.model_copy(
            update={"name": name, "is_active": original.is_active}
        )
        errors = await validate_definition_and_tools(defn)
        if errors:
            raise HTTPException(status_code=422, detail=errors)
        owner = get_owner(name)
        _refuse_unless_creator(defn, request, owner)
        _refuse_unless_creator(original, request, owner, stored=True)
        stored = save_if_unchanged(defn, original)
        if stored is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "This workflow changed since you started editing it — open it "
                    "again to see the current version."
                ),
            )
        # Later saves in the same conversation compare with what is stored now.
        session.original = stored
    _sync_cadence(stored)
    return _with_owner(stored)


def _tapper_person_id(who: Any) -> int | None:
    """The People entry of a card's tapper: a request's caller, or a chat
    app's proven tap (``ChatTap``)."""
    if isinstance(who, api_caller.Caller):
        return api_caller.person_id_for(who)
    from openexecutive.people.store import find_person_by_email

    email = str(getattr(who, "email", "") or "")
    person = find_person_by_email(email) if email else None
    return person.id if person is not None else None


async def apply_chat_change(
    name: str, definition: dict[str, Any], base: Any, who: Any
) -> DynamicWorkflowDef:
    """Save a change chat staged on a card (``orchestrator.workflow_change``),
    on its person's tap. ``base`` is the version the card was made from: a
    workflow changed since is a 409, so the tap saves only what the card
    showed. ``who`` is the tapper (a request's caller, or a chat app's proven
    tap), checked as a save from the Workflows page is. The on/off state is
    kept."""
    from openexecutive.delegation.workflow_email import save_refusal
    from openexecutive.people.store import is_principal_or_self

    current = get_definition(name)
    if current is None:
        raise HTTPException(status_code=404, detail="That workflow isn't there any more.")
    if not _reviewed_matches(current, base):
        raise HTTPException(
            status_code=409,
            detail="This workflow changed since the card was made, so nothing was changed. Ask again in chat.",
        )
    try:
        defn = DynamicWorkflowDef.model_validate(definition)
    except ValidationError:
        raise HTTPException(status_code=422, detail="This change can't be read any more. Ask again in chat.") from None
    if defn.name != name:
        raise HTTPException(status_code=422, detail="This change is for a different workflow.")
    defn = defn.model_copy(update={"is_active": current.is_active})
    errors = await validate_definition_and_tools(defn)
    if errors:
        raise HTTPException(status_code=422, detail="; ".join(errors)[:300])
    owner = get_owner(name)
    # The card may be a day old: whoever taps must still be the account owner
    # or the workflow's creator, as when it was staged.
    if not is_principal_or_self(_tapper_person_id(who), owner):
        raise HTTPException(
            status_code=403,
            detail="Only the account owner or the person who created this workflow can change it.",
        )
    for checked, stored in ((defn, False), (current, True)):
        refused = save_refusal(checked, who, owner, check_tools=not stored)
        if refused is not None:
            raise HTTPException(status_code=403, detail=refused)
    saved = save_if_unchanged(defn, current)
    if saved is None:
        raise HTTPException(
            status_code=409,
            detail="This workflow changed while saving, so nothing was changed. Ask again in chat.",
        )
    _sync_cadence(saved)
    return saved


@router.post("/workflows/custom/{name}/activate")
async def activate_custom_workflow(name: str, request: Request) -> dict[str, Any]:
    """Turn a custom workflow on or off.

    Turning one on is the approval for a tool workflow chat saved switched off,
    so the body must carry the ``definition`` the user reviewed when the stored
    one has action steps: a mismatch (e.g. chat overwrote it while the card was
    open) is a 409, so the click can only switch on what was shown.
    """
    try:
        body = await request.json()
    except json.JSONDecodeError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    is_active = bool(body.get("is_active", True))
    current = get_definition(name)
    if current is None:
        raise HTTPException(status_code=404, detail=f"Custom workflow {name!r} not found")
    _refuse_unless_may_change(name, request)
    if is_active:
        reviewed = body.get("definition")
        needs_review = any(isinstance(s, ActionStepSpec) for s in current.steps)
        changed = "This workflow changed since you opened it — reload to review the current version."
        if (needs_review or reviewed is not None) and not _reviewed_matches(current, reviewed):
            raise HTTPException(status_code=409, detail=changed)
        # Its tools must still resolve — same check as create/update.
        errors = await validate_definition_and_tools(current)
        if errors:
            raise HTTPException(status_code=422, detail=errors)
        _refuse_unless_creator(current, request, get_owner(name))
        # The check above may await the gateway, and chat may run in another
        # process: switch on only if the row is still the revision validated.
        switched = activate_if_unchanged(current)
        if switched is None:
            raise HTTPException(status_code=404, detail=f"Custom workflow {name!r} not found")
        if not switched:
            raise HTTPException(status_code=409, detail=changed)
    elif not set_active(name, is_active):
        raise HTTPException(status_code=404, detail=f"Custom workflow {name!r} not found")
    defn = get_definition(name)
    assert defn is not None
    _sync_cadence(defn)
    return defn.model_dump()


@router.get("/workflows/{name}")
async def get_workflow_meta(name: str) -> dict[str, Any]:
    try:
        workflow = get_workflow(name)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return workflow.meta().model_dump()


@router.get("/workflows/{name}/sample")
async def get_workflow_sample(name: str) -> dict[str, Any]:
    """Realistic sample inputs for the 'Load sample run' button.

    Returns 404 if the workflow does not exist or has no sample defined.
    """
    try:
        workflow = get_workflow(name)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    sample = workflow.sample_inputs()
    if sample is None:
        raise HTTPException(
            status_code=404, detail=f"Workflow {name!r} does not expose a sample"
        )
    return {"workflow": name, "inputs": sample}


@router.post("/workflows/{name}/runs")
async def start_workflow_run(name: str, request: Request) -> StreamingResponse:
    """Start a workflow run. Streams progress events as Server-Sent Events.

    Each SSE event is a JSON-encoded `WorkflowEvent`. The final event in
    a successful run is `{"type": "done", "run_id": "..."}`. A workflow that
    is the principal's alone in the workspace's mode is a 403 for anyone
    else (`refuse_principal_only_run`), before any run row is created. One
    that picks for itself what to send or change is a 409 ``paused`` while the
    Executive is paused (`held_by_pause`).
    """
    try:
        workflow = get_workflow(name)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e

    from openexecutive.memory.workspace_settings import read_stored_mode

    refuse_principal_only_run(request, workflow, read_stored_mode(), surface="jobs")

    from openexecutive.workflows.base import held_by_pause

    held = await asyncio.to_thread(held_by_pause, workflow)
    if held is not None:
        raise HTTPException(status_code=409, detail={"code": "paused", "message": held})

    try:
        payload = await request.json()
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {e}") from e

    input_model_cls = workflow.input_model()
    try:
        inputs = input_model_cls.model_validate(payload)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors()) from e

    run_id = uuid.uuid4().hex
    # Started by hand: the run and its output are the caller's alone. Fails
    # closed: a caller who can't be placed on the roster starts nothing that
    # would otherwise land in the team's history.
    try:
        owner_person_id = _caller_person_id(request)
    except Exception as exc:
        logger.exception("workflow run: caller lookup failed — refusing the run")
        raise HTTPException(status_code=503, detail="Couldn't read the People list.") from exc
    if owner_person_id is None and api_caller.caller(request).email:
        raise HTTPException(
            status_code=403, detail="Runs are kept for people on the People list."
        )
    from openexecutive.workflows.paused_owner import start_refusal

    # A suspended or archived creator's workflow doesn't run: its steps act as them.
    if (paused := start_refusal(workflow.name)) is not None:
        raise HTTPException(status_code=409, detail=paused)
    from openexecutive.delegation.workflow_reads import owns_runs, run_refusal

    reader = owns_runs(workflow.name)
    if reader is not None:
        # Its creator, verified as a save of it is: the stream carries what
        # their mail said.
        refused = run_refusal(reader, owner_person_id, api_caller.caller(request))
        if refused is not None:
            raise HTTPException(status_code=403, detail=refused)
    from openexecutive.orchestrator.artifact_records import (
        NOBODY,
        pinned_viewer,
        viewer_for_person,
    )
    from openexecutive.workflows.base import titled_run

    run_viewer = viewer_for_person(owner_person_id) if owner_person_id is not None else NOBODY
    title = titled_run(
        workflow, inputs, _derive_title(workflow.name, payload), owned=owner_person_id is not None
    )
    create_run(
        run_id=run_id,
        workflow_name=workflow.name,
        title=title,
        inputs=payload,
        owner_person_id=owner_person_id,
    )

    store = getattr(request.app.state, "store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Knowledge store not initialized")

    async def event_stream():
        # Spent for whoever started the run (the person cap), as one turn of
        # its own (the turn cap), bound here, in the generator Starlette
        # drives, so every step of the run sees it; a custom workflow's steps
        # then never fall back to its creator's budget (chat_tools.in_workflow).
        from openexecutive.audit import cost_caps

        with cost_caps.bind_spender(owner_person_id), cost_caps.bind_turn(fresh=True):
            async with contextlib.aclosing(_run_events()) as events:
                async for frame in events:
                    yield frame

    async def _run_events():
        t_start = time.monotonic()
        artifact: str = ""
        private_to_principal = False
        paused = False
        try:
            # Tell the client which run_id to track and what the planned steps are.
            yield _sse({
                "type": "run_created",
                "run_id": run_id,
                "title": title,
                "workflow": workflow.name,
                "steps": [s.model_dump() for s in workflow.steps()],
            })

            async for event in run_control.watch(run_id, workflow.run(inputs=inputs, store=store)):
                # An approval-gate step yields a WaitForHumanEvent (not a
                # WorkflowEvent): checkpoint the run, tell the client it is
                # paused, and stop. The resumer applies the timeout policy;
                # the inbound resolver records the human's reply.
                if isinstance(event, WaitForHumanEvent):
                    # Delivery + checkpoint live in `workflows.gate` so this
                    # route, the chat tool and the resumer cannot drift apart.
                    pause = await checkpoint_gate(
                        run_id=run_id,
                        event=event,
                        workflow_title=workflow.title,
                    )
                    paused = True
                    yield _sse({
                        "type": "awaiting_human",
                        "run_id": run_id,
                        "person_id": pause.person_id,
                        "question": pause.question,
                        "awaiting_until": pause.awaiting_until.isoformat(),
                        # "sent" / "self" / "suppressed" / "alerted" / "failed" —
                        # the client must not say "waiting on them" when the
                        # question never reached them.
                        "delivery": pause.delivery,
                        # True when the run will continue by itself once the
                        # answer lands; False for a pause-only gate.
                        "resumable": pause.resumable,
                        # No `done` or `error` follows a pause — this IS the
                        # last frame. Without it a client waiting for a
                        # terminal event just sees the connection close and
                        # spins on the gate step forever.
                        "terminal": True,
                    })
                    break

                event_dict = event.model_dump()
                if event.type == "artifact" and event.content is not None:
                    artifact = event.content
                elif event.type == "result" and event.data and event.data.get("private_to_principal"):
                    private_to_principal = True
                yield _sse(event_dict)

            if paused:
                # Run left in 'awaiting_human'; the awaiting_human frame above
                # was terminal, so nothing more is emitted.
                pass
            elif artifact:
                # A run that drew on what is private to the principal keeps
                # its text only when it is the principal's own, which nobody
                # else can open: the Jobs page sends them to the run's page
                # to read it. Any other keeps a stand-in.
                complete_run(
                    run_id=run_id,
                    artifact=stored_artifact(
                        artifact,
                        private_to_principal=private_to_principal,
                        principals_own_run=run_viewer.is_principal,
                    ),
                )
                yield _sse({"type": "done", "run_id": run_id})
            else:
                fail_run(run_id=run_id, error="Workflow finished without producing an artifact")
                yield _sse({
                    "type": "error",
                    "run_id": run_id,
                    "message": "Workflow finished without producing an artifact",
                })
        except run_control.RunStopped:
            # Marked stopped by the Stop route; nothing to write.
            yield _sse({"type": "stopped", "run_id": run_id, "terminal": True})
        except Exception as exc:  # noqa: BLE001 — must report any failure to the client
            logger.exception("workflow.run_failed run_id=%s workflow=%s", run_id, workflow.name)
            # NOT after a successful checkpoint. `fail_run` has no status
            # guard, so failing here would overwrite 'awaiting_human' with
            # 'error' and destroy the resume payload — for something as
            # ordinary as the client disconnecting while we yield the frame.
            # The run is safely parked; only the stream broke.
            # Never the exception's own text, on the record or the stream: a
            # cap's sentence, else a fixed one (the detail is logged above).
            from openexecutive.workflows.persistence import run_failure_text

            message = run_failure_text(exc)
            if not paused:
                fail_run(run_id=run_id, error=message)
            yield _sse({"type": "error", "run_id": run_id, "message": message})
        finally:
            logger.info(
                "workflow.run_complete run_id=%s workflow=%s duration_s=%.2f",
                run_id,
                workflow.name,
                time.monotonic() - t_start,
            )

    async def owned_stream():
        # The run's steps read and draft as its owner (nobody for a team
        # run), so no one else's documents reach its output.
        from openexecutive.delegation.workflow_reads import private_run

        with pinned_viewer(run_viewer), private_run(workflow.name):
            async for chunk in event_stream():
                yield chunk

    return StreamingResponse(
        owned_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # disable nginx buffering for SSE
        },
    )


# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------


PRINCIPAL_ONLY_DETAIL = f"Only {ACCOUNT_OWNER} can run this workflow."


def refuse_principal_only_run(
    request: Request,
    workflow: Any,
    mode: str | None,
    *,
    surface: str,
    detail: str = PRINCIPAL_ONLY_DETAIL,
    extra: dict[str, Any] | None = None,
) -> None:
    """Raise 403 unless this web caller may start ``workflow`` in ``mode``.

    This decides who may start (or, from an eval, trigger) a run, not who
    may read one: a stored run and its artifact are read under the
    ``/workflows/runs`` rules like any other run. A workflow whose
    ``principal_only_modes`` holds the mode it would run in (the weekly
    review in both modes, the morning brief in solo) may be started over
    HTTP only by the principal (``_caller_is_the_principal``), as
    ``run_workflow`` allows in chat. ``mode`` None (unreadable) counts as
    principal-only. The refusal is audited like the chat tool's, and
    ``detail`` does not spell out the rule.
    """
    from openexecutive.workflows.base import principal_only_in

    if not principal_only_in(workflow, mode):
        return
    if _caller_is_the_principal(request):
        return
    from openexecutive.api.routes.chat import _resolve_caller_person_id
    from openexecutive.audit import log_event as audit_log

    name = str(getattr(workflow, "name", "") or "")
    try:
        # For the audit row only; the refusal stands whatever this reads.
        caller_person_id = _resolve_caller_person_id(request)
    except Exception:
        caller_person_id = None
    audit_log(
        "tool_invocation",
        f"run_workflow {name} refused over HTTP ({surface}): not the principal",
        actor=api_caller.actor(request),
        details={
            "tool": "run_workflow",
            "kind": "write",
            "ok": False,
            "workflow": name,
            "refused": True,
            "workspace_mode": mode or "unknown",
            "caller_person_id": caller_person_id,
            "surface": surface,
            **(extra or {}),
        },
    )
    raise HTTPException(status_code=403, detail=detail)


def _caller_is_the_principal(request: Request) -> bool:
    """Whether this web caller is the principal, for starting a principal-only
    run.

    Stricter than ``chat._caller_is_principal_or_unclaimed`` (the
    ``PUT /workspace`` rule, which is unchanged): nobody gets in because no
    principal is on the roster. That happens after the old principal is
    archived to re-run onboarding, or when the roster was filled in before
    anyone was flagged, and teammates can be signed in then. A request with
    no ``x-caller-email`` is the principal (the CLI, local login, a direct
    call behind the shared secret; the UI proxy stamps every other session's
    email), so it passes without a roster read. Otherwise the email must be
    the principal's own, on an entry that is not archived. Fails closed: a
    roster that cannot be read answers no.
    """
    who = api_caller.caller(request)
    if who.defaults_to_principal:
        return True
    if not who.email:  # a verified service call is never the principal
        return False
    from openexecutive.api.routes.chat import _resolve_caller_person_id
    from openexecutive.people.store import is_principal_or_self

    try:
        return is_principal_or_self(_resolve_caller_person_id(request), None)
    except Exception:
        logger.exception("principal check failed — refusing the principal-only run")
        return False


def _resume_progress(resume_state_json: str | None) -> dict[str, Any] | None:
    """The client-safe digest of a paused run's resume payload.

    Enough for the UI to mark which steps are already done and which one is
    waiting; none of the step text itself.
    """
    if not resume_state_json:
        return None
    try:
        state = json.loads(resume_state_json)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(state, dict):
        return None
    outputs = state.get("outputs")
    return {
        "gate_step_id": str(state.get("gate_step_id") or ""),
        "completed_step_ids": list(outputs) if isinstance(outputs, dict) else [],
    }


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload)}\n\n"


async def _parse_definition(request: Request) -> DynamicWorkflowDef:
    """Parse + shape-validate a DynamicWorkflowDef from a request body."""
    try:
        payload = await request.json()
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {e}") from e
    try:
        return DynamicWorkflowDef.model_validate(payload)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors()) from e


def _sync_cadence(defn: DynamicWorkflowDef) -> None:
    """Reconcile the scheduler rows for a definition's cadence.

    Cancels any existing pending dynamic_workflow rows for this workflow, then
    enqueues the next occurrence if the (active) definition has a cadence. Used
    on create/update/activate so the schedule always matches the stored def.
    """
    from openexecutive.workflows.dynamic_cadence import (
        cancel_cadence_rows,
        schedule_dynamic_workflow_cadence,
    )

    cancel_cadence_rows(defn.name)
    if defn.is_active and defn.cadence:
        schedule_dynamic_workflow_cadence(defn)


_TITLE_MAX = 80


def _derive_title(workflow_name: str, payload: dict[str, Any]) -> str:
    """Best-effort short title for a run, surfaced in lists."""
    # Resolve via get_workflow (not WORKFLOW_REGISTRY) so dynamic, user-created
    # workflows get a real title instead of a KeyError.
    try:
        workflow = get_workflow(workflow_name)
    except KeyError:
        return workflow_name
    # Prefer a payload field that looks like a period/quarter label.
    for field in ("quarter_label", "period", "title", "topic"):
        if field in payload and payload[field]:
            base = f"{workflow.title} — {payload[field]}"
            return base[:_TITLE_MAX]
    return workflow.title
