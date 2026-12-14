"""The Home card for a sign-off question that reached no chat app.

A workflow gate asks its approver in a DM (workflows.gate_delivery). When no
chat channel delivers it, message_person falls back to a briefing alert. A
plain alert offers Approve, which runs a new chat turn "doing" its suggestion,
and doesn't touch the gate: the person thinks they signed off while the run
still waits. So inside :func:`signoff_for` the fallback files this card
instead. It carries the run (``signoff_run:<id>`` in its topic tags), offers
"Open the sign-off" in place of Approve (briefing.home_rules), refuses
Approve on the server (POST /alerts/{id}/approve), and is resolved when the
run is answered, however it was answered (workflows.resumer).
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
from collections.abc import Iterator

logger = logging.getLogger(__name__)

SOURCE = "workflow_signoff"
RUN_TAG_PREFIX = "signoff_run:"

_run: contextvars.ContextVar[str | None] = contextvars.ContextVar("signoff_run", default=None)


@contextlib.contextmanager
def signoff_for(run_id: str) -> Iterator[None]:
    """Mark a fallback alert raised inside the block as ``run_id``'s sign-off."""
    token = _run.set(run_id)
    try:
        yield
    finally:
        _run.reset(token)


def current_signoff_run() -> str | None:
    """The run whose sign-off is being sent, inside :func:`signoff_for`."""
    return _run.get()


def signoff_run_id(topic_tags: list[str] | None) -> str | None:
    """The run a sign-off card opens, from its topic tags; None for any other card."""
    for tag in topic_tags or []:
        if tag.startswith(RUN_TAG_PREFIX) and len(tag) > len(RUN_TAG_PREFIX):
            return tag[len(RUN_TAG_PREFIX):]
    return None


def file_signoff_card(*, run_id: str, person_id: int, headline: str, body: str) -> int | None:
    """File the card for ``run_id``'s sign-off, routed to ``person_id``. It
    proposes nothing to approve: the run page is where it's answered. Returns
    its id, or None when it couldn't be filed."""
    import uuid

    from openexecutive.alerts import store

    # One card per question, never per run: a run may have several gates, and
    # (source, external_id) is unique, so a run-keyed card would drop every
    # later gate's. A question asked again replaces its run's open card.
    close_signoff_cards(run_id)
    try:
        return store.insert_alert(
            source=SOURCE,
            external_id=f"signoff:{run_id}:{uuid.uuid4().hex[:12]}",
            severity="high",
            headline=headline,
            body=body,
            topic_tags=["workflow", f"{RUN_TAG_PREFIX}{run_id}"],
            dedup_key=f"{SOURCE}:{run_id}",
            routed_to_person_id=person_id,
        )
    except Exception:
        logger.exception("signoff_alerts: could not file the card for run %s", run_id)
        return None


def close_signoff_cards(run_id: str) -> None:
    """Resolve ``run_id``'s open sign-off cards (all share its dedup key), once
    the run was answered or its question is asked again.
    Never raises: the answer counts whether or not the card closes."""
    from openexecutive.alerts import store

    try:
        with store._get_conn() as conn:
            conn.execute(
                "UPDATE alerts SET status = 'resolved' WHERE source = ? AND dedup_key = ?"
                " AND status NOT IN ('resolved', 'dismissed', 'expired')",
                (SOURCE, f"{SOURCE}:{run_id}"),
            )
    except Exception:
        logger.exception("signoff_alerts: could not close the card for run %s", run_id)
