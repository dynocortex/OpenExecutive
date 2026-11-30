"""A watch job's reviewer hears, in their chat app, that a notice waits.

When the runner leaves a notice routed to the job's reviewer, or rewrites
one because the finding changed, the reviewer gets one chat-app message:
the job's title and that a notice waits on their Home (the owner's L6 Q6 a).
Never the notice's body, its subject or any ERPNext figure: those stay on
Home, behind sign-in.

It goes through ``schedule_tools.message_person`` with no alert fallback (a
reviewer with no chat app gets nothing more; the notice is already on their
Home), tagged as proactive outreach (``attunement.outcomes``), so their own
quiet hours and digest apply (``people.notifications``). Fails closed: a
notice that isn't routed to someone ``watch.cards.reviewer_notice_ids``
admits now (an active teammate who reviews the job, not a demo person, not
the principal, with teammates' drafts and signed callers on), or any read
that fails, sends nothing, never to anyone else.
"""
from __future__ import annotations

import json
import logging

from openexecutive.watch import registry

logger = logging.getLogger(__name__)

MESSAGE = "{title}: a notice waits on your Home."


def message_for(job: registry.WatchJob) -> str:
    """The whole message: code's words and the job's own title only."""
    return MESSAGE.format(title=job.title)


async def ping_reviewer(job: registry.WatchJob, alert_id: int | None) -> bool:
    """Tell the reviewer the notice ``alert_id`` waits; True when it was sent
    (or held for their quiet hours or digest). Never raises."""
    if not isinstance(alert_id, int) or isinstance(alert_id, bool):
        return False
    try:
        from openexecutive.alerts import store
        from openexecutive.attunement.outcomes import SOURCE_WATCH_NOTICE, tag_proactive
        from openexecutive.orchestrator.schedule_tools import message_person
        from openexecutive.people.store import get_person
        from openexecutive.watch.cards import notice_job, reviewer_notice_ids

        alert = store.get_alert(alert_id)
        if alert is None or notice_job(alert) != job.id:
            return False
        to = alert.routed_to_person_id
        if not isinstance(to, int) or isinstance(to, bool) or alert.id not in reviewer_notice_ids([alert], to):
            return False
        person = get_person(to)
        if person is None or person.demo:
            return False
        with tag_proactive(SOURCE_WATCH_NOTICE, f"alert:{alert_id}"):
            raw = await message_person({"person_id": to, "text": message_for(job)}, alert_fallback=False)
        parsed = json.loads(raw)
    except Exception:
        logger.warning("watch: job %s couldn't tell its reviewer about notice %s", job.id, alert_id, exc_info=True)
        return False
    return isinstance(parsed, dict) and parsed.get("status") in ("sent", "held")
