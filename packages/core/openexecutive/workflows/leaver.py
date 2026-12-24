"""A leaver's saved workflows move to the account owner.

When someone is archived (``people.store._after_archive``), every saved
("dynamic") workflow they created becomes the principal's: its scheduled
runs, costs and approvals are the principal's from then on, a schedule whose
results went to the leaver now sends them to the principal, and an approval
step that asked the leaver now asks the principal.

A workflow with tool steps moves switched off. Its steps ran as the leaver,
under the leaver's department approval level and Act as me mailbox; as the
principal's they would run with the principal's own scope, mailbox and
approvals (a broadcast held for the leaver's department goes straight out;
a mail step reads the principal's mailbox) with nobody having looked at it.
Switching it back on is the principal's review, with the same checks as any
workflow that works as its creator (``api/routes/workflows.py``,
``activate``). A workflow of only specialist and synthesis steps stays as it
was, on or off.

A workflow someone else created that only sends its results to the leaver
keeps its owner, and its results go to that owner (or the principal when it
has none). The leaver's earlier runs stay theirs and private: only the
definition moves.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class Moved:
    """What moved for one leaver: the workflows now the principal's (by
    name); of those, the ones this move switched off and the ones that were
    already off; and the ones that only changed who receives their
    results."""

    owned: list[str] = field(default_factory=list)
    switched_off: list[str] = field(default_factory=list)
    already_off: list[str] = field(default_factory=list)
    recipient_only: list[str] = field(default_factory=list)


def acts_with_tools(defn: Any) -> bool:
    """Whether a workflow has a step that calls tools (an action step):
    the steps that ran with its creator's scope, mailbox and approvals."""
    from openexecutive.workflows.dynamic_models import ActionStepSpec

    return any(isinstance(step, ActionStepSpec) for step in getattr(defn, "steps", []))


def _moved_copy(defn: Any, person_id: int, principal_id: int) -> tuple[Any, bool]:
    """``defn`` as the principal's, and whether this switched it off."""
    from openexecutive.workflows.dynamic_models import ApprovalGateStepSpec

    update: dict[str, Any] = {}
    if defn.cadence_person_id == person_id:
        update["cadence_person_id"] = principal_id
    steps = [
        step.model_copy(update={"person_id": principal_id})
        if isinstance(step, ApprovalGateStepSpec) and step.person_id == person_id else step
        for step in defn.steps
    ]
    if steps != list(defn.steps):
        update["steps"] = steps
    off = defn.is_active and acts_with_tools(defn)
    if off:
        update["is_active"] = False
    return (defn.model_copy(update=update) if update else defn), off


def pass_to_principal(person_id: int, db_path: Path | None = None) -> Moved:
    """Move archived ``person_id``'s saved workflows to the principal
    (module docstring). Nothing moves when there is no principal, or when
    the leaver is the principal. Each workflow is moved on its own, so one
    failure leaves the rest moved and is logged. For each, the leaver's
    approved targets go first, then the owner and the new body are written
    in one statement: a failure part-way leaves the workflow the leaver's,
    as it was, less those targets."""
    from openexecutive.people.store import find_principal_person
    from openexecutive.workflows.approved_targets import forget_all
    from openexecutive.workflows.dynamic_store import (
        get_owner,
        list_definitions,
        set_owner,
        upsert_definition,
    )

    moved = Moved()
    principal = find_principal_person(db_path)
    if principal is None or principal.id is None or principal.id == person_id:
        return moved
    for defn in list_definitions(active_only=False, db_path=db_path):
        try:
            owner = get_owner(defn.name, db_path=db_path)
            if owner == person_id:
                copy, off = _moved_copy(defn, person_id, principal.id)
                # The targets the leaver approved were approved for their own
                # runs: the principal approves each first write again.
                forget_all(defn.name, db_path=db_path)
                if not set_owner(defn.name, principal.id, db_path=db_path, definition=copy):
                    continue
                moved.owned.append(defn.name)
                if off:
                    moved.switched_off.append(defn.name)
                elif not copy.is_active:
                    moved.already_off.append(defn.name)
            elif defn.cadence_person_id == person_id:
                upsert_definition(
                    defn.model_copy(update={"cadence_person_id": owner if owner is not None else principal.id}),
                    db_path=db_path,
                )
                moved.recipient_only.append(defn.name)
            else:
                continue
            _resync_schedule(defn.name, db_path)
        except Exception:
            logger.warning("archive_person: moving workflow %r to the principal failed", defn.name, exc_info=True)
    if moved.owned or moved.recipient_only:
        _audit(person_id, principal.id, moved)
    if moved.owned:
        _notice(person_id, principal.id, moved, db_path)
    return moved


def _resync_schedule(name: str, db_path: Path | None) -> None:
    """Point the workflow's queued run at its new recipient, or drop it when
    the workflow is now switched off (``api/routes/workflows._sync_cadence``)."""
    from openexecutive.workflows.dynamic_cadence import (
        cancel_cadence_rows,
        schedule_dynamic_workflow_cadence,
    )
    from openexecutive.workflows.dynamic_store import get_definition

    current = get_definition(name, db_path=db_path)
    if current is None:
        return
    cancel_cadence_rows(name, db_path=db_path)
    if current.is_active and current.cadence:
        schedule_dynamic_workflow_cadence(current, db_path=db_path)


SOURCE = "workflows_passed"


def notice_text(name: str, moved: Moved, titles: dict[str, str]) -> tuple[str, str]:
    """The Home notice's headline and body for ``moved`` from ``name``."""
    count = len(moved.owned)
    headline = f"{name}'s {count} workflow{'s' if count != 1 else ''} {'are' if count != 1 else 'is'} now yours"
    lines = [f"{name} has left, so the workflows they set up are now yours. Scheduled results that went to them come to you."]

    def named(names: list[str]) -> str:
        return ", ".join(titles.get(n, n) for n in names)

    if moved.switched_off:
        lines.append(
            f"Switched off until you look at them, because their steps used {name}'s tools and approvals: "
            f"{named(moved.switched_off)}. Switched on, they work as you."
        )
    if moved.already_off:
        lines.append(f"Already switched off: {named(moved.already_off)}.")
    off = set(moved.switched_off) | set(moved.already_off)
    live = [n for n in moved.owned if n not in off]
    if live:
        lines.append(f"Still running: {named(live)}.")
    return headline, "\n\n".join(lines)


def _notice(person_id: int, principal_id: int, moved: Moved, db_path: Path | None) -> None:
    """A card on the principal's Home, private to them. Never raises."""
    try:
        from openexecutive.alerts import store
        from openexecutive.alerts.models import PRIVATE_ALERT_TAG
        from openexecutive.people.store import get_person
        from openexecutive.workflows.dynamic_store import get_definition

        leaver = get_person(person_id, db_path=db_path)
        name = (getattr(leaver, "full_name", "") or "").strip() or "Someone who left"
        titles = {}
        for workflow in moved.owned:
            defn = get_definition(workflow, db_path=db_path)
            titles[workflow] = defn.title if defn is not None and defn.title else workflow
        headline, body = notice_text(name, moved, titles)
        store.insert_alert(
            source=SOURCE,
            external_id=f"person:{person_id}",
            severity="medium",
            headline=headline,
            body=body,
            suggested_action="Open Workflows to look at them." if moved.switched_off else "",
            topic_tags=["operations", PRIVATE_ALERT_TAG],
            dedup_key=f"private:{SOURCE}:{person_id}",
            routed_to_person_id=principal_id,
            db_path=db_path,
        )
    except Exception:
        logger.warning("archive_person: the Home notice for moved workflows failed", exc_info=True)


def _audit(person_id: int, principal_id: int, moved: Moved) -> None:
    """One audit row for the principal: names, never a definition's steps."""
    try:
        from openexecutive.audit.logger import log_event

        log_event(
            "workflows_passed_to_principal",
            f"{len(moved.owned)} workflow(s) of an archived person moved to the account owner",
            actor="system",
            details={
                "person_id": person_id,
                "to_person_id": principal_id,
                "owned": moved.owned,
                "switched_off": moved.switched_off,
                "already_off": moved.already_off,
                "recipient_only": moved.recipient_only,
            },
            principal_only=True,
        )
    except Exception:
        logger.warning("archive_person: auditing the moved workflows failed", exc_info=True)
