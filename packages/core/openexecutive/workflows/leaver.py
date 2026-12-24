"""A leaver's saved workflows move to the account owner.

When someone is archived (``people.store._after_archive``), every saved
("dynamic") workflow they created becomes the principal's: its runs, costs
and approvals are the principal's from then on, and a schedule whose results
went to the leaver now sends them to the principal.

One kind moves switched off: a workflow that reads its creator's mail or
writes email as them (``delegation.workflow_reads``,
``delegation.workflow_email``). Moved live, its next run would read the
principal's own mailbox, or send as the principal, with nobody having looked
at it. Switching it back on is the principal's review, the same check as for
any workflow that works as its creator (``api/routes/workflows.py``,
``activate``).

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
    name), the ones of those switched off because they used the leaver's
    mail, and the ones that only changed who receives their results."""

    owned: list[str] = field(default_factory=list)
    switched_off: list[str] = field(default_factory=list)
    recipient_only: list[str] = field(default_factory=list)


def uses_creators_mail(defn: Any) -> bool:
    """Whether a workflow reads its creator's mail or drafts, sends or
    answers email as them."""
    from openexecutive.delegation import workflow_email, workflow_reads

    return workflow_reads.reads(defn) or any(
        workflow_email.TOOLS & set(getattr(step, "tools", None) or []) for step in getattr(defn, "steps", [])
    )


def pass_to_principal(person_id: int, db_path: Path | None = None) -> Moved:
    """Move archived ``person_id``'s saved workflows to the principal
    (module docstring). Nothing moves when there is no principal, or when
    the leaver is the principal. Each workflow is moved on its own, so one
    failure leaves the rest moved; it is logged, and that workflow stays
    as it was before archiving moved anything (its email-as-them steps
    refuse for an archived creator, ``delegation.workflow_email``)."""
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
                update: dict[str, Any] = {}
                if defn.cadence_person_id == person_id:
                    update["cadence_person_id"] = principal.id
                off = defn.is_active and uses_creators_mail(defn)
                if off:
                    update["is_active"] = False
                if update:
                    upsert_definition(defn.model_copy(update=update), db_path=db_path)
                set_owner(defn.name, principal.id, db_path=db_path)
                # The targets the leaver approved were approved for their own
                # runs: the principal approves each first write again.
                forget_all(defn.name, db_path=db_path)
                moved.owned.append(defn.name)
                if off:
                    moved.switched_off.append(defn.name)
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
    lines = [f"{name} has left, so the workflows they set up now run as you, and their results come to you."]
    if moved.switched_off:
        off = ", ".join(titles.get(n, n) for n in moved.switched_off)
        lines.append(
            f"Switched off until you look at them, because they used {name}'s email: {off}. "
            "Switched on, they read your mail or send as you."
        )
    live = [titles.get(n, n) for n in moved.owned if n not in moved.switched_off]
    if live:
        lines.append(f"Still running: {', '.join(live)}.")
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
                "recipient_only": moved.recipient_only,
            },
            principal_only=True,
        )
    except Exception:
        logger.warning("archive_person: auditing the moved workflows failed", exc_info=True)
