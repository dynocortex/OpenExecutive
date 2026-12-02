"""A reader group's own copies of ERPNext alerts (L6).

oe_connector's alert-readers plan: for a kind both apps list, oe_connector
checks, as each of the alert's readers, which of its rows they may read, and
sends each group of readers with the same rows an event of its own
(``readers_only``). The pipeline stores it as one private alert per group
(``models.READERS_ONLY_TAG``, the group's ``named:`` tags, a key ending
``:readers:<ids>``), routed to its first reader and never to the principal,
whose own event carries everything and is their one card for the situation.

Shared reads never include such a copy (``lifecycle.list_live_alerts``), so
it reaches no Home, brief, review or digest of anyone's. Each of its readers
reads it here, as their own copy: unread unless they dismissed it, with
their own snooze (``store.reader_states``) and routed to them, so it sits in
their "Needs you" (they are the owner of the work it is about). Their
dismiss, snooze and reopen change only their own copy, never the row the
rest of their group reads (the owner's L6 Q5 a).

A reader is someone it names who is still an active team member, never a
demo person or the principal. Fails closed.

A watch job with readers (``WatchJob.readers``) leaves each of its readers a
notice of their own the same way (``watch.runner``): private, tagged
``READERS_ONLY_TAG`` and naming its one reader, routed to them. It is read
here beside the ERPNext copies, and reaches them only while the job is still
listed for readers (``watch.cards.reader_notice_on``).
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from openexecutive.alerts.models import NAMED_TAG_PREFIX, Alert, reader_copy_for

logger = logging.getLogger(__name__)

# The most reader copies read for one Home at once.
READER_COPIES_LIMIT = 200
# A group's copy as the pipeline keys it, and a watch job's notice as its
# runner does (``watch.runner.dedup_key``).
_KEY_LIKE = "private:erpnext:%:readers:%"
_WATCH_KEY_LIKE = "private:watch:%"


def is_reader(alert: Any, person_id: int | None) -> bool:
    """Whether ``person_id`` reads ``alert`` as one of its group: a reader
    group's copy that names them, and they an active team member who isn't a
    demo person or the principal. A roster read that fails names no one."""
    if not isinstance(person_id, int) or isinstance(person_id, bool) or not reader_copy_for(alert, person_id):
        return False
    if getattr(alert, "source", None) == "watch" and not _watch_notice_for(alert, person_id):
        return False
    return _may_read(person_id)


def _watch_notice_for(alert: Any, person_id: int) -> bool:
    """Whether a watch job's reader notice is still ``person_id``'s: routed
    to them, by a job still listed for readers and on, with signed callers
    on, as a watch job's reviewer's notices need (``watch.cards.route``),
    so whoever reads it as them is them. Fails closed."""
    from openexecutive.api.caller import signing_on
    from openexecutive.watch.cards import reader_notice_on

    if getattr(alert, "routed_to_person_id", None) != person_id:
        return False
    try:
        return signing_on() and reader_notice_on(alert)
    except Exception:
        logger.warning("alerts.readers: couldn't tell whether a watch job's readers are on; its notice stays hidden")
        return False


def _may_read(person_id: int) -> bool:
    from openexecutive.people.store import get_person

    try:
        person = get_person(person_id)
    except Exception:
        logger.warning("alerts.readers: couldn't read person %s; their copies stay hidden", person_id)
        return False
    return (
        person is not None and person.active and person.kind == "team"
        and not person.demo and not person.is_principal
    )


def own_copy(alert: Alert, person_id: int, state: Mapping[str, Any]) -> Alert:
    """``alert`` as ``person_id``'s own copy: routed to them, unread unless
    they dismissed it, with their own snooze."""
    return alert.model_copy(update={
        "status": "dismissed" if state.get("dismissed_at") else "unread",
        "snoozed_until": state.get("snoozed_until"),
        "routed_to_person_id": person_id,
    })


def reader_copies(person_id: int | None, now: datetime | None = None) -> list[Alert]:
    """``person_id``'s own copies of the reader groups' alerts that name
    them, for their Home: the newest per group and situation, still open
    (never one expired or resolved), less the ones they dismissed or have
    snoozed. Never raises; fails closed."""
    from openexecutive.alerts import store
    from openexecutive.alerts.lifecycle import _is_snoozed, is_expired

    if not isinstance(person_id, int) or isinstance(person_id, bool):
        return []
    when = now or datetime.now(UTC)
    try:
        if not store._resolve_db_path(None).exists():
            return []
        # Theirs only, in SQL, so other readers' copies never use up the page.
        named = f'%"{store._like_escape(f"{NAMED_TAG_PREFIX}{person_id}")}"%'
        with store._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM alerts WHERE id IN (SELECT MAX(id) FROM alerts WHERE (source = 'erpnext' "
                "AND dedup_key LIKE ?) OR (source = 'watch' AND dedup_key LIKE ?) GROUP BY source, dedup_key) "
                "AND topic_tags LIKE ? ESCAPE '\\' "
                "AND status IN ('unread', 'read', 'ack', 'dismissed') ORDER BY id DESC LIMIT ?",
                (_KEY_LIKE, _WATCH_KEY_LIKE, named, READER_COPIES_LIMIT),
            ).fetchall()
        alerts = [
            a for a in (store._row_to_alert(r) for r in rows)
            if reader_copy_for(a, person_id) and (a.source != "watch" or _watch_notice_for(a, person_id))
        ]
        if not alerts or not _may_read(person_id):
            return []
        states = store.reader_states(person_id, [int(a.id) for a in alerts if a.id is not None])
    except Exception:
        logger.warning("alerts.readers: couldn't read person %s's copies; none shown", person_id)
        return []
    out: list[Alert] = []
    for alert in alerts:
        own = own_copy(alert, person_id, states.get(int(alert.id or 0), {}))
        if own.status == "dismissed" or is_expired(own, when) or _is_snoozed(own, when):
            continue
        out.append(own)
    return out
