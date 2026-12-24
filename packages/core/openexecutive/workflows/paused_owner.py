"""Whether a workflow's run must not go ahead because the person it runs as
is suspended or archived: the scheduler checks it as
each scheduled run fires (``scheduler.runner``), and the resumer as a paused
run would pick up again (``workflows.resumer``), so a run that paused before
the suspension never finishes as them, with nobody deciding.

Archived is checked too, behind archiving's own move of a leaver's workflows
to the principal (``workflows.leaver``): a run started by hand stays its
starter's, and a move can be partial.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def paused_for(workflow_name: str, run_owner: int | None = None) -> tuple[int | None, str] | None:
    """``(person id, reason)`` when the run must not go ahead, else None.

    Both people it may act as are checked: the run's owner when it has one
    (started by hand, or a workflow that reads its creator's mail), and the
    workflow's creator, whose tools its steps use. A run with neither goes
    ahead as before. A roster that can't be read answers
    ``(None, "unreadable")``: fail closed."""
    from openexecutive.people.store import get_person
    from openexecutive.workflows.dynamic_store import get_owner

    try:
        people = [p for p in dict.fromkeys((run_owner, get_owner(workflow_name))) if p is not None]
        found = [(p, get_person(p)) for p in people]
    except Exception:
        logger.warning("workflows: who %r runs as couldn't be read", workflow_name, exc_info=True)
        return None, "unreadable"
    for person_id, person in found:
        if person is None:
            continue
        if person.suspended:
            return person_id, "owner_suspended"
        if person.archived:
            return person_id, "owner_archived"
    return None


STARTS_PAUSED = (
    "This workflow's creator is suspended or no longer on the team, so it doesn't run now. "
    "It runs again once they're restored."
)


def start_refusal(workflow_name: str) -> str | None:
    """Why a run of ``workflow_name`` can't be started (by hand, from chat
    or with Run again), or None: its creator is suspended or archived, so its
    steps would act as them. Fails closed. A built-in workflow (no creator)
    starts as before."""
    return STARTS_PAUSED if paused_for(workflow_name) is not None else None


def audit_skip(event: str, summary: str, workflow_name: str, paused: tuple[int | None, str], **ids: object) -> None:
    """One principal-only row for a run that didn't go ahead."""
    from openexecutive.audit import log_event

    person_id, reason = paused
    log_event(
        event,
        summary,
        actor="scheduler",
        details={"workflow": workflow_name[:200], "owner_person_id": person_id, "reason": reason, **ids},
        principal_only=True,
    )
