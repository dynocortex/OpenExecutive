"""A watch job's reviewer hears, in their chat app, that notices wait.

After a run has stored and marked its notices, each reviewer it left a
notice for (or rewrote one for because the finding changed) gets one
chat-app message: the job's title, the day, and how many notices wait on
their Home (the owner's L6 Q6 a). Never a notice's subject, body or any
ERPNext figure: those stay on Home, behind sign-in.

It goes through ``schedule_tools.message_person`` with no alert fallback
(the notices are already on their Home) and to their own chats only, never
a Telegram group, tagged as proactive outreach (``attunement.outcomes``),
so their own quiet hours and digest apply (``people.notifications``); one
already waiting for them for the same job and day isn't added again. Each
send has its own short timeout, after the run's own work is done, so a slow
chat app never holds the run. Fails closed: a notice that isn't routed to
someone ``watch.cards.reviewer_notice_ids`` admits now (an active teammate
who reviews the job, not a demo person, not the principal, with teammates'
drafts and signed callers on), or any read that fails, sends nothing, never
to anyone else.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable

from openexecutive.watch import registry

logger = logging.getLogger(__name__)

# A chat app that hasn't answered by then is given up on for this run.
PING_TIMEOUT_S = 20.0


def message_for(job: registry.WatchJob, day: str, count: int) -> str:
    """The whole message: code's words, the job's own title, the day and a count."""
    waits = "a notice waits" if count == 1 else f"{count} notices wait"
    return f"{job.title}, {day}: {waits} on your Home."


def ref_for(job: registry.WatchJob, day: str) -> str:
    return f"watch_notice:{job.id}:{day}"


def _admitted(job: registry.WatchJob, alert_id: int) -> int | None:
    """The reviewer ``alert_id`` (a notice of ``job``'s) may be told about,
    or None. Raises on a failed read; the caller treats that as None."""
    from openexecutive.alerts import store
    from openexecutive.people.store import get_person
    from openexecutive.watch.cards import notice_job, reviewer_notice_ids

    alert = store.get_alert(alert_id)
    if alert is None or notice_job(alert) != job.id:
        return None
    to = alert.routed_to_person_id
    if not isinstance(to, int) or isinstance(to, bool) or alert.id not in reviewer_notice_ids([alert], to):
        return None
    person = get_person(to)
    return None if person is None or person.demo else to


async def ping_reviewers(job: registry.WatchJob, day: str, alert_ids: Iterable[int]) -> int:
    """Tell each admitted reviewer once that the notices this run left for
    them wait; how many were told (sent or held). Never raises."""
    by_person: dict[int, int] = {}
    for alert_id in alert_ids:
        if not isinstance(alert_id, int) or isinstance(alert_id, bool):
            continue
        try:
            to = _admitted(job, alert_id)
        except Exception as exc:
            logger.warning("watch: job %s couldn't check notice %s's reviewer (%s)", job.id, alert_id, type(exc).__name__)
            continue
        if to is not None:
            by_person[to] = by_person.get(to, 0) + 1
    told = 0
    for to, count in by_person.items():
        if await _tell(job, day, to, count):
            told += 1
    return told


async def _tell(job: registry.WatchJob, day: str, to: int, count: int) -> bool:
    try:
        from openexecutive.attunement.outcomes import SOURCE_WATCH_NOTICE, tag_proactive
        from openexecutive.orchestrator.schedule_tools import message_person
        from openexecutive.people.held_messages import waiting_for

        ref = ref_for(job, day)
        if waiting_for(to, ref):
            # Held for their quiet hours or digest already: one is enough.
            return False
        with tag_proactive(SOURCE_WATCH_NOTICE, ref):
            raw = await asyncio.wait_for(
                message_person(
                    {"person_id": to, "text": message_for(job, day, count)},
                    alert_fallback=False, telegram_groups=False,
                ),
                PING_TIMEOUT_S,
            )
        parsed = json.loads(raw)
    except Exception as exc:
        logger.warning("watch: job %s couldn't tell person %s its notices wait (%s)", job.id, to, type(exc).__name__)
        return False
    return isinstance(parsed, dict) and parsed.get("status") in ("sent", "held")
