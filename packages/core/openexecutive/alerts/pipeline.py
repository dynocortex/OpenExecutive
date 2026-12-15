from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openexecutive.alerts import dispatcher, preferences, store
from openexecutive.alerts.lifecycle import TTL_EXEMPT_SOURCES
from openexecutive.alerts.models import (
    CODE_CARD_TAGS,
    NAMED_SOURCES,
    NAMED_TAG_PREFIX,
    READERS_ONLY_TAG,
    Alert,
    AlertChannel,
    AlertEvent,
    CodeCard,
    TriageDecision,
    is_private_alert,
    is_run_tag,
    run_tag,
)
from openexecutive.audit.usage import get_research_run_id

if TYPE_CHECKING:
    from openexecutive.people.models import Person

logger = logging.getLogger(__name__)

# Hold strong references to in-flight background tasks so GC cannot cancel them
# mid-flight (mirrors memory.episodic._background_tasks).
_background_tasks: set[asyncio.Task[Any]] = set()

# Simple rolling-window rate limiter on event evaluations. Cost guard against
# runaway cost from a misbehaving integration. Single-process only.
_RATE_LIMIT_PER_MIN = 60
_recent_event_ts: deque[float] = deque(maxlen=_RATE_LIMIT_PER_MIN)
_rate_lock = threading.Lock()


# Severities that justify re-dispatching a coalesced alert (a repeat that
# escalated the open situation into "look now" territory).
_REDISPATCH_SEVERITIES = frozenset({"high", "urgent"})


def _person_id_from_event(event: AlertEvent) -> int | None:
    """Routing target: ONLY the explicit ``routed_to_person_id`` field.

    ``event.user`` is deliberately not parsed: integrations fill it with a
    sender's self-chosen display name (Telegram, Google Chat), so a
    ``person:<id>`` there would let an outsider pick the routing target.
    The create_alert tool sets the explicit field itself.
    """
    return event.routed_to_person_id


def _named_ids(ids: list[int]) -> list[int]:
    """The People ids an event names, once each, in its order; anything
    that isn't an int is dropped."""
    return [i for i in dict.fromkeys(ids) if isinstance(i, int) and not isinstance(i, bool)]


def _with_department_tag(tags: list[str], channel: str | None) -> list[str]:
    """Carry a ``department:<slug>`` routing hint into the row's tags.

    Accepts the bare slug (``AlertEvent.department``) or the legacy
    ``department:<slug>`` channel form."""
    chan = (channel or "").strip()
    if chan.startswith("department:"):
        chan = chan.split(":", 1)[1]
    slug = chan.strip().lower()
    if not slug:
        return list(tags)
    tag = f"department:{slug}"
    return list(tags) if tag in tags else [*tags, tag]


def _rate_limited() -> bool:
    """Returns True when the per-minute cap has been hit."""
    now = time.monotonic()
    with _rate_lock:
        cutoff = now - 60.0
        while _recent_event_ts and _recent_event_ts[0] < cutoff:
            _recent_event_ts.popleft()
        if len(_recent_event_ts) >= _RATE_LIMIT_PER_MIN:
            return True
        _recent_event_ts.append(now)
        return False


def _make_private(
    topic_tags: list[str], dedup_key: str
) -> tuple[list[str], int | None, str, list[AlertChannel]]:
    """An alert only the principal may see: tagged, routed to the principal,
    stored but never pushed live or broadcast, and deduplicated only against
    other private alerts (coalescing into a shared card would copy its body
    there)."""
    from openexecutive.alerts.models import PRIVATE_ALERT_TAG

    principal_id: int | None = None
    try:
        from openexecutive.people.store import find_principal_person

        principal = find_principal_person()
        principal_id = principal.id if principal is not None else None
    except Exception:
        logger.exception("alerts.pipeline: principal lookup failed for a private alert")
    tags = [t for t in topic_tags if t != PRIVATE_ALERT_TAG] + [PRIVATE_ALERT_TAG]
    # Stored for the principal's /today only: no live push to every open
    # browser (dispatch_web), no email, no team-room broadcast.
    persisted_only: list[AlertChannel] = [AlertChannel.PERSISTED]
    return tags, principal_id, f"private:{dedup_key}", persisted_only


def _ground_decision(
    decision: TriageDecision, event: AlertEvent, initiatives: list[Any],
) -> TriageDecision:
    """``decision`` with any headline / body sentence / suggested action that
    names a person or figure absent from the event dropped (see
    ``briefing.grounding``). Unchanged when grounded, and on any error."""
    from openexecutive.briefing.grounding import (
        ground_alert_text,
        profile_sources,
        sources_from_text,
    )

    event_text = "\n".join(
        part for part in (
            event.subject, event.from_ or "", event.title or "", event.body,
        ) if part
    )
    sources = (
        sources_from_text(event_text, "Event", "event")
        + sources_from_text("\n".join(str(i) for i in initiatives), "Initiatives", "init")
        + profile_sources()
    )
    headline, body, action, changed = ground_alert_text(
        decision.headline, decision.body, decision.suggested_action,
        sources=sources,
        fallback_headline=event.subject or event.title or "",
        fallback_body=event.body,
        surface="alert triage",
        private=event.private,
    )
    if not changed:
        return decision
    return decision.model_copy(
        update={"headline": headline, "body": body, "suggested_action": action}
    )


def _label_team_raised(decision: TriageDecision, name: str) -> TriageDecision:
    """``decision`` with its body led by who raised it, so a card a team
    member raised from chat never reads as news from anywhere else."""
    label = f"Raised by {name}."
    body = decision.body.strip()
    if body.startswith(label):
        return decision
    return decision.model_copy(update={"body": f"{label} {body}".strip()})


def _code_card_decision(event: AlertEvent, card: CodeCard, mutes: list[str]) -> TriageDecision:
    """The decision for a card code wrote (``AlertEvent.card``): its own
    words, severity and tags, stored only (a private card's channels are
    set by ``_make_private`` anyway); dropped only by a mute of its kind's
    own tag (``preferences.matches_kind_mute``), never a generic one."""
    muted = preferences.matches_kind_mute(card.topic_tags, mutes)
    if muted:
        logger.info("alerts.pipeline mute suppressing a code card source=%s ext_id=%s", event.source, event.external_id)
    return TriageDecision(
        alert=not muted,
        severity=card.severity,
        channels=[AlertChannel.PERSISTED],
        headline=card.headline,
        body=card.body,
        suggested_action=card.action,
        topic_tags=list(card.topic_tags),
        dedup_key=event.dedup_hint or event.external_id,
        reason_if_suppressed="muted" if muted else "",
    )


async def evaluate_and_dispatch(
    event: AlertEvent,
    db_path: Path | None = None,
) -> tuple[TriageDecision, int | None]:
    """Run triage on a single event and dispatch the alert.

    Returns (decision, alert_id). alert_id is None when the alert is
    suppressed or a duplicate.
    """
    from openexecutive.agents.triage import TriageAgent
    from openexecutive.memory.episodic import get_active_initiatives

    path = db_path or store.DB_PATH

    if _rate_limited():
        logger.warning(
            "alerts.pipeline rate-limited: dropping event source=%s ext_id=%s",
            event.source,
            event.external_id,
        )
        return (
            TriageDecision(
                alert=False,
                dedup_key=f"rate-limited-{event.source}-{event.external_id}",
                reason_if_suppressed="rate_limited",
            ),
            None,
        )

    if event.readers_only and not (
        event.private and event.source in NAMED_SOURCES and _named_ids(event.named_person_ids)
    ):
        # A reader group's own copy with no reader is nobody's: it never
        # falls back to the principal, whose own event carries it all.
        logger.warning(
            "alerts.pipeline dropped a readers_only event with no readers source=%s", event.source,
        )
        return (
            TriageDecision(
                alert=False,
                dedup_key=f"no-readers-{event.source}-{event.external_id}",
                reason_if_suppressed="no_readers",
            ),
            None,
        )

    # Cheap pre-checks: load context for the triage prompt + post-decision mute.
    prefs = preferences.get_preferences(db_path=path)
    mutes = [m.pattern for m in store.list_mutes(db_path=path)]
    recent = [
        {
            "headline": a.headline,
            "severity": a.severity,
            "dedup_key": a.dedup_key,
            # A research run's id is bookkeeping, not a topic.
            "topic_tags": [t for t in a.topic_tags if not is_run_tag(t)],
        }
        # Never anyone's drafted documents: they are their owners' alone.
        for a in store.recent_alerts(limit=20, db_path=path, exclude_source="artifact")
        # Nor, for an event others may see, the principal's private alerts:
        # triage could echo their headlines into a broadcast. An event that
        # names readers (a reader group's copy, or a named alert) is others'
        # to see too.
        if (event.private and not event.readers_only and not event.named_person_ids)
        or not is_private_alert(a)
    ]
    try:
        initiatives = get_active_initiatives()
    except Exception:
        initiatives = []

    from openexecutive.audit import cost_caps

    if event.card is not None:
        decision = _code_card_decision(event, event.card, mutes)
        if not decision.alert:
            return decision, None
    else:
        agent = TriageAgent()
        # One event's triage is one turn for the turn cap.
        with cost_caps.bind_job("alert-triage"), cost_caps.bind_turn(fresh=True):
            decision = await agent.triage(
                event,
                recent_alerts=recent,
                mute_patterns=mutes,
                active_initiatives=initiatives,
            )

    # Post-decision mute check: triage may have produced a tag we mute. A
    # code card was checked above, on its kind's tag alone.
    if event.card is None and decision.alert and preferences.matches_mute(decision.topic_tags, mutes):
        logger.info(
            "alerts.pipeline post-mute suppressing event source=%s ext_id=%s tags=%s",
            event.source,
            event.external_id,
            decision.topic_tags,
        )
        decision = decision.model_copy(
            update={"alert": False, "reason_if_suppressed": "muted_post_triage"}
        )

    if not decision.alert:
        # We still persist a low-severity record so the UI can show "23 events
        # triaged, 1 surfaced" if we ever want it. For now keep it simple:
        # only persist when the decision says alert=true.
        return decision, None

    # Triage rewrote the event into a headline and body nobody reads before
    # dispatch: keep only what the event itself (or the profile, or the
    # initiatives triage was shown) supports.
    if event.card is None:
        decision = _ground_decision(decision, event, initiatives)
    if event.raised_by:
        decision = _label_team_raised(decision, event.raised_by)

    effective_channels = preferences.resolve_channels(
        decision.channels, decision.severity, prefs
    )
    if event.raised_by:
        # People and departments only: a company-wide post stays with the
        # owner, whatever triage made of what the team member wrote.
        effective_channels = [
            c for c in effective_channels if c != AlertChannel.COMPANY_BROADCAST
        ]

    # A producer that knows the stable identity of the situation (a watch
    # slug) wins over the model's free-text key.
    dedup_key = event.dedup_hint or decision.dedup_key
    if event.raised_by:
        # One team member's alert never folds into another's card.
        dedup_key = f"raised_by:{(event.from_ or event.raised_by).lower()}:{dedup_key}"
    from openexecutive.memory.decision_ledger import DECISION_INSTANCE_TAG_PREFIX

    # Tags only code writes, never the triage model:
    # - Only the event's own list names people (models.named_people).
    # - A card's decision_instance tag links it to its ledger row; only the
    #   code that writes that row adds it, with store.insert_alert directly
    #   (calendar_tools, department_gate, take_the_lead), never through here.
    # - A code-written card's own tags (models.CODE_CARD_TAGS) only on one.
    code_only = (NAMED_TAG_PREFIX, DECISION_INSTANCE_TAG_PREFIX, READERS_ONLY_TAG)
    topic_tags = [
        t for t in _with_department_tag(decision.topic_tags, event.department or event.channel)
        if not str(t).strip().lower().startswith(code_only)
        and (event.card is not None or str(t).strip().lower() not in CODE_CARD_TAGS)
    ]
    routed_to = _person_id_from_event(event)
    named = _named_ids(event.named_person_ids)
    if event.private:
        topic_tags, routed_to, dedup_key, effective_channels = _make_private(
            topic_tags, dedup_key
        )
        if named:
            topic_tags = [*topic_tags, *(f"{NAMED_TAG_PREFIX}{i}" for i in named)]
            ids = ",".join(str(i) for i in sorted(named))
            if event.readers_only:
                # A reader group's own copy (models.READERS_ONLY_TAG): never
                # the principal's, so routed to its first reader, and a card
                # of its own per group, apart from the principal's card and
                # from a named one (which is the principal's).
                topic_tags = [*topic_tags, READERS_ONLY_TAG]
                routed_to = named[0]
                dedup_key = f"{dedup_key}:readers:{ids}"
            else:
                # Still the principal's card (routed to them, theirs to act
                # on); the named people only see it. A different set of
                # readers is a card of its own: folding it into the open one
                # would keep the old readers on the new figures.
                dedup_key = f"{dedup_key}:named:{ids}"
    # Raised inside a research run: stamped with its id, so a demo reset can
    # keep this run's alerts (``monitoring/research/carry.py``).
    research_run = get_research_run_id()
    run_tags = (
        [run_tag(research_run)]
        if research_run and event.source not in TTL_EXEMPT_SOURCES
        else []
    )
    topic_tags = [t for t in topic_tags if not is_run_tag(t)] + run_tags

    # A replay of the SAME upstream event (webhook retry, re-poll) is a
    # no-op, exactly as before: the (source, external_id) row already exists.
    if event.external_id and store.get_alert_by_external(
        event.source, event.external_id, db_path=path
    ) is not None:
        logger.info(
            "alerts.pipeline duplicate suppressed source=%s ext_id=%s",
            event.source, event.external_id,
        )
        return decision, None

    # Coalesce a repeat of an open alert into the existing row instead of
    # stacking another card — and stay quiet unless the repeat is graver
    # (a 2% move followed by a 10% crash must still ping).
    coalesced = store.coalesce_alert(
        source=event.source,
        dedup_key=dedup_key,
        severity=decision.severity.value,
        body=decision.body,
        append=event.follow_up,
        needs=event.needs,
        question=event.question,
        choices=event.choices,
        add_tags=run_tags,
        db_path=path,
    )
    if coalesced is not None:
        existing_id, raised = coalesced
        if event.readers_only:
            # A reader group's copy folded a repeat: news again for a reader
            # who dismissed their own copy, as a new card is for the principal.
            try:
                store.clear_reader_dismissals(existing_id, db_path=path)
            except Exception:
                logger.warning("alerts.pipeline couldn't clear readers' dismissals of alert=%s", existing_id)
        logger.info(
            "alerts.pipeline coalesced source=%s ext_id=%s into alert=%d raised=%s",
            event.source, event.external_id, existing_id, raised,
        )
        if not (raised and decision.severity.value in _REDISPATCH_SEVERITIES):
            return decision, None
        alert = store.get_alert(existing_id, db_path=path)
        if alert is None:
            return decision, None
        await dispatcher.dispatch_all(
            alert,
            effective_channels,
            db_path=path,
            department_slug=decision.department_slug,
            broadcast_integration=decision.broadcast_integration,
        )
        return decision, existing_id

    alert_id = store.insert_alert(
        source=event.source,
        external_id=event.external_id,
        severity=decision.severity.value,
        headline=decision.headline or (event.subject or event.title or event.source),
        body=decision.body,
        suggested_action=decision.suggested_action,
        # Only an extension's own code files a document in its collection
        # (orchestrator/extensions.py): a triaged alert never claims one.
        topic_tags=[t for t in topic_tags if not t.startswith("collection:")],
        dedup_key=dedup_key,
        routed_to_person_id=routed_to,
        needs=event.needs,
        question=event.question,
        choices=event.choices,
        db_path=path,
    )
    if alert_id is None:
        logger.info(
            "alerts.pipeline duplicate suppressed source=%s ext_id=%s",
            event.source,
            event.external_id,
        )
        return decision, None

    alert = store.get_alert(alert_id, db_path=path)
    if alert is None:
        logger.error("alerts.pipeline could not re-read alert id=%s", alert_id)
        return decision, alert_id

    await dispatcher.dispatch_all(
        alert,
        effective_channels,
        db_path=path,
        # Shift 3: thread the broadcast-routing context through so the
        # DEPARTMENT_CHANNEL / COMPANY_BROADCAST dispatchers can resolve
        # the right room. Empty strings when triage picked per-person
        # channels only — those dispatchers ignore the kwargs.
        department_slug=decision.department_slug,
        broadcast_integration=decision.broadcast_integration,
    )
    if event.private and named and event.push_once_a_day:
        await _push_once_a_day(alert, named, event.push_once_a_day, path)
    elif event.private and named:
        await dispatcher.push_to_named(alert, named, db_path=path)
    return decision, alert_id


async def _push_once_a_day(alert: Alert, named: list[int], key: str, path: Path | None) -> None:
    """Each named person is messaged about ``key`` at most once a day: the
    day's slot is claimed before the message (so of cards raised at once
    only one tells) and given back when nothing was sent (quiet hours, a
    failed delivery), so a later card that day can still tell them."""
    if alert.id is None:
        return
    for person_id in named:
        try:
            day = store.claim_named_message(key, person_id, alert.id, db_path=path)
        except Exception:
            # The day can't be checked: tell them (more than once beats never).
            logger.exception("alerts.pipeline once-a-day claim failed alert=%s person=%s", alert.id, person_id)
            await dispatcher.push_to_named(alert, [person_id], db_path=path or store.DB_PATH)
            continue
        if day is None:
            continue
        sent = await dispatcher.push_to_named(alert, [person_id], db_path=path or store.DB_PATH)
        if not sent:
            try:
                store.release_named_message(key, person_id, day, db_path=path)
            except Exception:
                logger.exception("alerts.pipeline once-a-day release failed alert=%s person=%s", alert.id, person_id)


def schedule_chat_message_evaluation(
    *,
    source: str,
    external_id: str,
    body: str,
    sender: Person | None,
    fallback_name: str,
    channel: str | None = None,
) -> None:
    """Triage one inbound chat-app message, naming the sender as the roster does.

    A chat app's own name for the sender is whatever they typed into it, so
    a linked person is named by their People record instead: otherwise the
    principal writing from an account called something else reads to triage
    (and then to their own brief) as a stranger. ``fallback_name`` is used
    only when nobody on the roster matched.

    The principal's own messages to their Executive are a conversation with
    it, not news for their brief, so they are not triaged at all.
    """
    if sender is not None and sender.is_principal:
        return
    name = sender.full_name if sender is not None else fallback_name
    schedule_evaluation(
        AlertEvent(
            source=source,
            external_id=external_id,
            body=body,
            channel=channel,
            user=name or None,
        )
    )


def schedule_evaluation(event: AlertEvent) -> None:
    """Fire-and-forget evaluation. Safe to call from sync or async context.

    Mirrors memory.episodic.schedule_extraction's GC-safe pattern, including
    its audit-context snapshot: the triage model call happens in a task that
    starts after the caller's ``with set_turn(...)`` has exited, so without
    carrying the ids explicitly every triage row records with
    ``session_id=NULL``. The thread branch needs it even more — a new thread
    starts from an empty context and inherits nothing.

    A caller with no turn bound (the scheduler, an external-monitor sweep)
    snapshots ``(None, None)`` and is unchanged: those really are
    out-of-turn calls.
    """
    from openexecutive.audit.context import get_active_ids

    audit_sid, audit_tid = get_active_ids()
    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(_evaluate_in_turn(event, audit_sid, audit_tid))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
    except RuntimeError:
        threading.Thread(
            target=lambda: asyncio.run(
                _evaluate_in_turn(event, audit_sid, audit_tid)
            ),
            daemon=True,
        ).start()


async def _evaluate_in_turn(
    event: AlertEvent,
    audit_session_id: str | None,
    audit_turn_id: str | None,
) -> None:
    """Re-bind the scheduling caller's audit ids, then evaluate."""
    from openexecutive.audit.context import get_active_ids, set_turn

    # Per-field fallback — see memory.episodic.extract_and_store for why a
    # half-empty snapshot must not erase the ambient counterpart.
    ambient_session, ambient_turn = get_active_ids()
    effective_session = audit_session_id if audit_session_id is not None else ambient_session
    effective_turn = audit_turn_id if audit_turn_id is not None else ambient_turn

    if (effective_session, effective_turn) == (ambient_session, ambient_turn):
        await evaluate_and_dispatch(event)
        return

    with set_turn(session_id=effective_session, turn_id=effective_turn):
        await evaluate_and_dispatch(event)
