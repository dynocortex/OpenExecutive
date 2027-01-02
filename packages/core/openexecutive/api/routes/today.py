"""GET /today — live dashboard summary for the UI.

Returns a JSON snapshot of:
  • departments — one entry per department with Goal health summary and
    awaiting workflow count
  • people — compact roster with awaiting-action counts and next-SLA time
  • proposals — every unread alert (workflow approvals, triage-classified
    inbound, Executive create_alert calls). The UI splits this into
    "Needs you" vs "Across the team" using caller_person_id plus a
    "principal owns unrouted" rule for alerts with no routed_to_person_id.

The legacy path `/morning-brief` is kept as a deprecated alias for one release
so older UI builds and bookmarked URLs keep working.

GET /today/activity returns the Executive's recent self-initiated activity —
fired scheduled_actions (DMs sent, follow-ups dispatched, cadences run),
plus decisions and advice the system has logged. Powers the "Recent
activity" rail on the briefing-first landing.

GET /today also works out Home's rules for the caller
(``briefing.home_rules``): each proposal's lane, kind and actions, the
snooze times in their zone, the older-than offer, the summary line, the
tiles, the quiet day and the handled rows grouped, so no client holds a copy.
GET /alerts/{id}/card is one of those proposal cards on its own, for its own
person (the principal, or whoever it is routed to).

GET /today also lists the caller's own meetings to prepare
(``meetings_to_prepare``, ``briefing.meeting_brief``): their meetings with
someone outside the company, today's and tomorrow's, served from what a
background read after an earlier load found, and never built in
``_build_today``. GET /today/meetings/{ref} is one of them for its own page,
read again from their calendar, with who is outside. On that page,
POST /today/meetings/parties searches the ERP's customers and suppliers as
the person, and POST /today/meetings/{ref}/prepare makes the meeting's brief
from the ERP, as the person, into a new conversation of theirs
(``briefing.meeting_press``). A row they prepared says so (``prepared``)
and links to that conversation (``brief_href``).

GET /today/top-three and GET /today/weekly-review feed two solo-only
Briefing cards — today's top three (as the morning brief picks them) and the
latest completed weekly review — for the principal alone; null in team mode
and for anyone else.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from openexecutive.alerts.dispatcher import came_in_while_paused, held_note
from openexecutive.api.zones import TzQuery, caller_zone
from openexecutive.briefing.home_rules import (
    CardAction,
    CardKind,
    DismissOffer,
    Lane,
    SnoozeChoice,
    SummaryPart,
    Tile,
)
from openexecutive.briefing.value_summary import ValueSummary
from openexecutive.clients.cockpit import ClientCockpitCard, format_practice_for_today
from openexecutive.departments import authority as dept_authority

if TYPE_CHECKING:
    from openexecutive.alerts.models import Alert
    from openexecutive.briefing.reader import Reader
    from openexecutive.departments.models import Goal
    from openexecutive.people.models import Person

logger = logging.getLogger(__name__)

# A person whose cached insight note is stale and needs background regen:
# (person, signals-dict, input-hash). Built in `_build_today`, consumed by
# `_regen_stale_insights` after the response is sent.
StaleInsight = tuple["Person", dict[str, Any], str]

# Most attention-worthy (off-track/at-risk) goals shown inline on a Department
# card before the card defers the rest to the department page.
_DEPT_ATTENTION_GOAL_CAP = 3
# The briefing row that holds the goals with no department (slug ""). It is
# shaped like a department so every reader of `departments` (the narrative,
# the header, the digest, the fingerprint) counts its at-risk goals too.
UNASSIGNED_GOALS_TITLE = "Other goals"

router = APIRouter()


# --------------------------------------------------------------------------- #
# Response models
# --------------------------------------------------------------------------- #

class GoalBrief(BaseModel):
    """A single attention-worthy goal, surfaced inline on the briefing's
    Department card so the principal sees *which* goal is off and how far —
    `current` vs `target` — without opening the department."""

    key_result: str
    current: str
    target: str
    status: str  # "at_risk" | "off_track" (the only statuses surfaced here)
    # Who the goal is on: its own owner, else the department's lead, else the
    # principal (``departments.goals.effective_owner_id``). Additive.
    owner_id: int | None = None
    owner_name: str = ""


class DepartmentBriefItem(BaseModel):
    # "" for the row of goals with no department (UNASSIGNED_GOALS_TITLE).
    slug: str
    title: str
    authority_level: str
    goal_count: int
    at_risk_count: int
    off_track_count: int
    awaiting_count: int
    # Goals still on their "on track" default that no review has looked at:
    # the UI says "not checked yet" for them instead of "on track". Additive.
    unchecked_count: int = 0
    # The off-track/at-risk goals themselves (worst first), capped, so the card
    # is insightful at rest. Empty for healthy/inactive departments. Additive —
    # defaults to empty so older clients and test mocks keep working.
    attention_goals: list[GoalBrief] = Field(default_factory=list)


class PersonBriefItem(BaseModel):
    id: int
    full_name: str
    role: str
    is_principal: bool
    preferred_channel: str
    awaiting_count: int
    soonest_sla_at: str | None
    # Enrichment — attention, recency, and routing signals the brief surfaces
    # so the roster is more than a name list. All additive; consumers that
    # only read the original fields (e.g. workflows/morning_brief.py) are
    # unaffected.
    status: str  # on_leave | needs_reply | awaiting | clear
    awaiting_reply_count: int  # open commitments we're waiting on THEM to answer
    oldest_awaiting_reply_at: str | None
    on_leave_until: str | None
    reachable_now: bool
    next_window_at: str | None
    authority_scope: list[str]
    department_slugs: list[str]
    last_contact_at: str | None
    overdue: bool  # any SLA / awaited-reply past its deadline → UI red emphasis
    priority: int  # server-computed sort key; higher = needs attention sooner
    insight: str | None  # utility-fast note, served from cache (None until warm)


class RosterRequestCard(BaseModel):
    """What a roster-request card shows (all server-derived; ``display_name``
    is what the sender called themselves, sanitised and unverified)."""

    id: int
    channel: str
    channel_ref: str
    display_name: str
    profile_email: str | None
    on_company_domain: bool
    suggested_kind: str | None
    suggested_person_id: int | None
    suggested_person_name: str | None
    message_count: int
    ack_sent: bool
    first_seen_at: str
    previews: list[str]


def _roster_request_card(topic_tags: list[str]) -> RosterRequestCard | None:
    """The card for a ``roster_request:{id}`` alert whose request is still
    pending, else None. Never raises."""
    from openexecutive.people import roster_requests as rr

    request_id = rr.parse_alert_tag(topic_tags)
    if request_id is None:
        return None
    try:
        req = rr.get_request(request_id)
        if req is None or req.status != "pending":
            return None
        from openexecutive.people.store import get_person

        suggested = (
            get_person(req.suggested_person_id) if req.suggested_person_id is not None else None
        )
        return RosterRequestCard(
            id=req.id,
            channel=req.channel,
            channel_ref=req.channel_ref,
            display_name=req.display_name,
            profile_email=req.profile_email,
            on_company_domain=req.on_company_domain,
            suggested_kind=req.suggested_kind,
            suggested_person_id=suggested.id if suggested is not None else None,
            suggested_person_name=suggested.full_name if suggested is not None else None,
            message_count=req.message_count,
            ack_sent=req.ack_sent_at is not None,
            first_seen_at=req.first_seen_at,
            previews=rr.previews(req.id),
        )
    except Exception:
        logger.warning("today: roster request card failed", exc_info=True)
        return None


class ErpRecord(BaseModel):
    """The ERPNext document an ERP alert's card is about
    (``erpnext_events.record_for``), which the host opens for Open."""

    doctype: str
    name: str


class EvidenceColumn(BaseModel):
    key: str
    label: str
    type: Literal["text", "money", "number", "percent", "date", "doc"]


class EvidenceTable(BaseModel):
    """One "What moved" table on an ERP alert's card
    (``erpnext_evidence.evidence_for``): ERPNext's records behind the alert,
    shown as text, never read by a model. A ``doc`` cell is
    ``{"doctype", "name"}``; a ``percent`` cell is already in points."""

    heading: str
    currency: str | None = None
    columns: list[EvidenceColumn]
    rows: list[dict[str, Any]]


class ProposalItem(BaseModel):
    alert_id: int
    headline: str
    # Full intent text behind the proposal. `headline` is a 160-char
    # excerpt used as the card title; `body` is the untruncated text as a
    # person reads it (Markdown; a record's text inside an untrusted block
    # shown as written, without the block's tag or notice:
    # content_trust.for_people). `model_body` is the stored text, block
    # and all, which a chat hand-off seeds so the model still reads the
    # record as untrusted; `body_plain` the text to edit before approving,
    # unwrapped and unescaped.
    body: str
    model_body: str = ""
    body_plain: str = ""
    routed_to_person_id: int | None
    suggested_action: str
    created_at: str
    topic_tags: list[str]
    # Presentation signals (see openexecutive.briefing.ranking). `score` is
    # an attention sort key (higher leads); `category` is "action" (a human
    # should look) or "monitoring" (passive watchlist/external noise the UI
    # can collapse so it stops crowding the "Needs you" queue).
    score: int = 0
    category: str = "action"
    # Why this item is in "Needs you" rather than Monitoring — set only when
    # an external/watchlist signal was pulled into the action lane by its
    # severity (large stock move, etc.). Null for everything else; the UI
    # renders it as a small note so the promotion reads as deliberate.
    surfaced_reason: str | None = None
    # Set on a card that came in while everything was paused and would have
    # been messaged to someone (alerts.dispatcher.held_note): '' otherwise.
    held_note: str = ""
    # Set when this proposal is backed by a decision_instance (a gated
    # calendar booking awaiting approval). The UI routes Approve/Reject to
    # the /decisions endpoints (which book/cancel server-side) instead of the
    # ack-and-handoff-to-chat flow. Null for ordinary alert-backed proposals.
    decision_instance_id: int | None = None
    # A scheduled run that failed (workflows/failure_alerts.py): the run the
    # card's Run again queues once more. None on every other card.
    failed_run_id: str | None = None
    # A workflow's sign-off that reached no chat app (workflows/signoff_alerts.py):
    # the run the card opens to answer it. None on every other card.
    signoff_run_id: str | None = None
    # Set when this card is a roster request ("who is this new sender?",
    # people.roster_requests): the UI answers it at /people/requests/{id}
    # (add / same person as / ignore) instead of ack-and-chat. Private to the
    # principal, like the request.
    roster_request: RosterRequestCard | None = None
    # Lifecycle signals (alerts/lifecycle.py, alerts/review.py). Coalescing:
    # how many times this situation re-fired and when it was last seen.
    occurrence_count: int = 1
    last_seen_at: str | None = None
    # The Executive's latest review of this item: verdict ('' | relevant |
    # changed | likely_stale | drafted | routed | merged; closed rows carry
    # resolved | stale but never reach this list), a one-line "what changed
    # since you last looked", the next move the card should lead with, a
    # short "why now", and a deadline when one exists.
    last_reviewed_at: str | None = None
    review_verdict: str = ""
    review_note: str = ""
    recommended_move: str = ""
    why_now: str = ""
    due_at: str | None = None
    # Rows the review folded into this one (merge).
    superseded_count: int = 0
    # Registry workflow the review suggested as the next step ('' = none).
    suggested_workflow: str = ""
    # What the card needs from its reader (Alert.needs): an answer or a pick
    # (answered at POST /alerts/{id}/answer), an OK, or nothing. '' keeps the
    # card's own buttons.
    needs: str = ""
    question: str = ""
    choices: list[str] = Field(default_factory=list)
    # Drafted artifacts only (source='artifact'): the format, so the card can
    # badge it and link to /artifacts, and the link target for 'link' ones.
    # `body` already carries a Markdown rendering for every format.
    artifact_format: str | None = None
    artifact_url: str | None = None
    # Home's rules for this card, worked out for the caller of GET /today
    # (briefing.home_rules): whose queue it sits in, which card shows it,
    # and what it offers (primary first, then Discuss, then the menu).
    lane: Lane = "needs_you"
    card_kind: CardKind = "proposal"
    actions: list[CardAction] = Field(default_factory=list)
    # An ERP alert's document, for Open (action ``open_record``); None on
    # every other card, and on a rule that names a report, not a document.
    record: ErpRecord | None = None
    # What moved: the records behind an ERP alert, as ERPNext sent them; None
    # on every other card and on an alert that came without any.
    evidence: list[EvidenceTable] | None = None

    # Approvals one request held together (the same chat turn asking for the
    # same kind of step, e.g. saving four files): every card of the request
    # carries the same opaque key, so Needs you shows them as one card with a
    # box per item. None on a card that stands alone.
    group_key: str | None = None
    # Why an Approve card waited for the reader, in their words, when the
    # card's own text doesn't say it (a gated booking, as recorded when it
    # was held): '' otherwise.
    waiting_because: str = ""
    # Who else is waiting on this card: the teammate whose ask was held for
    # the reader's OK. Home puts these first. '' when nobody else waits.
    waiting_on: str = ""


def _erp_record(alert: Alert) -> ErpRecord | None:
    from openexecutive.integrations.erpnext_events import record_for

    found = record_for(alert)
    return ErpRecord(**found) if found else None


def _erp_evidence(alert: Alert) -> list[EvidenceTable] | None:
    if alert.source != "erpnext":
        return None
    from openexecutive.integrations.erpnext_evidence import evidence_for

    found = evidence_for(alert)
    return [EvidenceTable(**table) for table in found] if found else None


def _model_body(alert: Alert) -> str:
    """The card's stored text, untrusted blocks and all: what a chat
    hand-off quotes to the model."""
    if alert.source == "artifact":
        return _proposal_body(alert)
    return alert.body or alert.headline


def _plain_body(alert: Alert) -> str:
    """The card's text to edit before approving: unwrapped, plain."""
    if alert.source == "artifact":
        return _proposal_body(alert)
    from openexecutive.alerts.models import body_for_people

    return body_for_people(alert, markdown=False) or alert.headline


def _proposal_body(alert: Alert) -> str:
    """Markdown the card and the chat handoff can show, for any alert.

    Artifact bodies are stored per format (HTML, sheet JSON…); everything
    else is already the text to show.
    """
    if alert.source != "artifact":
        # A record's text the model reads inside an untrusted block shows as
        # written, without the block's tag or notice (watch notices).
        from openexecutive.alerts.models import body_for_people

        return body_for_people(alert) or alert.headline
    from openexecutive.orchestrator.artifact_formats import get_format

    return get_format(alert.artifact_format).display(alert.body or "") or alert.headline


def _as_int(raw: Any) -> int | None:
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _alert_status_now(alert_id: int | None, now: datetime) -> str:
    """Current lifecycle state of the alert a handled row touched.

    ``open`` means exactly "in the /today queue right now" (`lifecycle.is_live`:
    unread, inside its TTL, not snoozed) — the only state where a "still open"
    jump link has a card to land on and where a close row can be read as
    undone. ``acked`` is the principal's own approval (not an Undo target),
    ``inactive`` a snoozed / TTL-expired row the sweep has not closed yet.
    """
    if alert_id is None:
        return ""
    try:
        from openexecutive.alerts import lifecycle
        from openexecutive.alerts.store import get_alert

        alert = get_alert(alert_id)
    except Exception:
        logger.debug("today: alert status lookup failed for %s", alert_id, exc_info=True)
        return ""
    if alert is None:
        return ""
    if alert.superseded_by_alert_id is not None:
        return "merged"
    if alert.status in {"resolved", "dismissed", "expired"}:
        return alert.status
    if alert.status == "ack":
        return "acked"
    return "open" if lifecycle.is_live(alert, now) else "inactive"


# Which audit-details keys fill a handled row's `target` and `detail`, per
# kind. `headline` defaults to the alert headline; watch rows use the slug.
_HANDLED_TARGET_KEY: dict[str, str] = {
    "routed": "target_person_name",
    "nudged": "target_person_name",
    "escalated": "new_severity",
    "drafted": "draft_title",
    "merged": "superseded_by_headline",
    "suggested_workflow": "workflow_name",
}
_HANDLED_DETAIL_KEYS: dict[str, tuple[str, ...]] = {
    "closed": ("evidence",),
    "escalated": ("evidence",),
    "watching": ("rationale", "reason"),
    "stopped_watching": ("rationale", "reason"),
}
_WATCH_KINDS = frozenset({"watching", "stopped_watching"})


def _handled_outcome(kind: str, details: dict[str, Any]) -> str:
    """resolved | dismissed for a close, proposed for a gated route, else ''."""
    if kind == "closed":
        return str(details.get("new_status") or "")
    if kind == "routed" and details.get("proposed"):
        return "proposed"
    return ""


def _handled_item(h: dict[str, Any], now: datetime) -> HandledItem:
    """One structured rail row from a `brief_state.handled_since` entry."""
    kind = str(h["kind"])
    raw_details = h.get("details")
    details: dict[str, Any] = raw_details if isinstance(raw_details, dict) else {}
    alert_id = _as_int(h.get("alert_id"))
    headline = details.get("slug") if kind in _WATCH_KINDS else details.get("headline")
    target_key = _HANDLED_TARGET_KEY.get(kind)
    target = details.get(target_key) if target_key else None
    detail = next(
        (str(details[k]) for k in _HANDLED_DETAIL_KEYS.get(kind, ()) if details.get(k)), ""
    )
    return HandledItem(
        kind=kind,
        summary=str(h["summary"]),
        at=str(h["at"]),
        alert_id=alert_id,
        event_type=str(h.get("event_type") or ""),
        headline=str(headline) if headline else None,
        target=str(target) if target else None,
        detail=detail,
        outcome=_handled_outcome(kind, details),
        evidence_ref=str(details.get("evidence_ref") or ""),
        superseded_by_alert_id=_as_int(details.get("superseded_by_alert_id")),
        status=_alert_status_now(alert_id, now),
    )


def _handled_overnight(now: datetime, *, include_private: bool = False) -> list[HandledItem]:
    """What the alert review completed since the last delivered morning brief.
    Rows private to the principal only for the principal's own view."""
    try:
        from openexecutive.briefing import brief_state

        since = brief_state.since_for("principal_brief_morning", now=now)
        handled = brief_state.handled_since(since, limit=20, include_private=include_private)
        return [_handled_item(h, now) for h in handled]
    except Exception:
        logger.debug("today: handled_overnight unavailable", exc_info=True)
        return []


def _board_alerts(now: datetime, *, include_private: bool, viewer: Any, fold_twins: bool = True) -> list[Any]:
    """The alerts Home's cards are made from.

    Live = unread AND inside its TTL AND not snoozed — the read-side twin of
    the scheduler's expiry sweep, so the page is right before the sweep runs.
    A drafted artifact's card only for its owner (`viewer`, the caller of
    GET /today); every other build (the brief, the digest, the reflection,
    a cached narrative) leaves them all out.
    """
    from openexecutive.alerts import lifecycle as lifecycle_module
    from openexecutive.alerts.lifecycle import list_live_alerts

    raw_alerts = list_live_alerts(
        limit=lifecycle_module.BOARD_LIMIT, now=now, viewer=viewer
    )
    if not include_private:
        # Alerts private to the principal (mail from one of their contacts,
        # a meeting with one) appear only on the principal's own /today —
        # never for a teammate, and never in the morning brief, the
        # end-of-day digest or the reflection, which all read this default.
        from openexecutive.alerts.models import is_private_alert, named_for
        from openexecutive.alerts.readers import reader_copies
        from openexecutive.watch.cards import reviewer_notices

        # A private alert that names the viewer (models.named_people, an
        # ERPNext credit hold) is on their own Home too, never anyone else's.
        person_id = getattr(viewer, "person_id", None)
        raw_alerts = [a for a in raw_alerts if not is_private_alert(a) or named_for(a, person_id)]
        # And a watch job's notices left for them as its reviewer, as their
        # own copies: their dismiss and snooze, not the principal's
        # (watch.cards.reviewer_notices). And the reader groups' copies of
        # ERPNext alerts that name them, as their own copies too
        # (alerts.readers.reader_copies).
        own = [*reviewer_notices(person_id, now), *reader_copies(person_id, now)]
        if own:
            seen = {getattr(a, "id", None) for a in raw_alerts}
            raw_alerts = sorted(
                [*raw_alerts, *(a for a in own if a.id not in seen)],
                key=lambda a: getattr(a, "id", 0) or 0, reverse=True,
            )
        raw_alerts = _less_own_snoozes(raw_alerts, person_id, now)
    elif fold_twins:
        raw_alerts = _fold_private_twins(raw_alerts)
    return raw_alerts


def _less_own_snoozes(alerts: list[Any], person_id: Any, now: datetime) -> list[Any]:
    """``alerts`` less the cards not routed to ``person_id`` that they hid on
    their own copy (their snooze, ``alerts.store.reader_states``): a
    teammate's snooze of a card that isn't theirs to clear changes their
    Home only, never the principal's or the card's own person's. Fails open to the shared row's state: a read that fails shows
    the cards as everyone sees them."""
    if not isinstance(person_id, int) or isinstance(person_id, bool):
        return alerts
    from openexecutive.alerts.lifecycle import parse_aware
    from openexecutive.alerts.models import is_private_alert
    from openexecutive.alerts.store import reader_states

    shared = [
        a.id for a in alerts
        if getattr(a, "routed_to_person_id", None) != person_id and not is_private_alert(a)
        and isinstance(getattr(a, "id", None), int)
    ]
    if not shared:
        return alerts
    try:
        states = reader_states(person_id, shared)
    except Exception:
        logger.warning(
            "today: couldn't read person %s's own snoozes; shown as everyone sees them", person_id, exc_info=True,
        )
        return alerts

    def hidden(alert: Any) -> bool:
        alert_id = getattr(alert, "id", None)
        state = states.get(alert_id) if isinstance(alert_id, int) else None
        if not state:
            return False
        until = parse_aware(state.get("snoozed_until"))
        return bool(state.get("dismissed_at")) or (until is not None and until > now)

    return [a for a in alerts if not hidden(a)]


# An ERPNext event's key names its rule and document ("erpnext:<kind>:<key>",
# integrations.erpnext_events). A live event's alert is the principal's
# alone, so the pipeline stores it under "private:" + that key and never
# coalesces it into a shared card (that would copy its body there); a demo
# bundle's card for everyone carries the bare key.
_PRIVATE_KEY_PREFIX = "private:"
_ERPNEXT_SOURCE = "erpnext"


def _fold_private_twins(alerts: list[Any]) -> list[Any]:
    """One card per situation on the principal's own board: a shared ERPNext
    card is left out while an open private alert names the same rule and
    document, which carries the live figures and its own actions (Prepare
    restock, ``erpnext_alert_drafts``). Read-side only: nothing is written,
    no private text reaches the shared card, and everyone else still sees
    the shared one."""
    from openexecutive.alerts.models import is_private_alert

    def key(alert: Any) -> str:
        return str(getattr(alert, "dedup_key", "") or "")

    twins = {
        key(a)[len(_PRIVATE_KEY_PREFIX):]
        for a in alerts
        if getattr(a, "source", None) == _ERPNEXT_SOURCE
        and is_private_alert(a)
        and key(a).startswith(_PRIVATE_KEY_PREFIX + "erpnext:")
    }
    if not twins:
        return alerts
    return [
        a for a in alerts
        if is_private_alert(a) or getattr(a, "source", None) != _ERPNEXT_SOURCE or key(a) not in twins
    ]


def _watch_trust_by_slug(alerts: list[Any]) -> dict[str, float]:
    """``{watch slug: trust_score}`` for every watch referenced by ``alerts``.

    One lookup per distinct slug so ranking can discount watches the
    principal keeps dismissing. Never raises — a missing monitoring store
    just yields an empty map (no discount).
    """
    from openexecutive.briefing.ranking import watch_slug_from_tags

    slugs = {
        slug for a in alerts
        if (slug := watch_slug_from_tags(list(getattr(a, "topic_tags", []) or []))) is not None
    }
    if not slugs:
        return {}
    try:
        from openexecutive.monitoring import store as monitoring_store

        out: dict[str, float] = {}
        for slug in slugs:
            item = monitoring_store.get_watchlist_item_by_slug(slug)
            if item is not None:
                out[slug] = float(getattr(item, "trust_score", 1.0))
        return out
    except Exception:
        logger.debug("today: watch trust lookup failed", exc_info=True)
        return {}


def _group_requests(items: list[ProposalItem]) -> None:
    """Give the approvals one request held together the same ``group_key``:
    open decision-backed cards from the same conversation for the same kind
    of step (the tool, or the decision class), waiting on the same person. A key only two or more cards
    share is set; the rest stay None. Never raises."""
    import hashlib

    from openexecutive.memory.decision_ledger import STATUS_PROPOSED, get_decision_instances
    from openexecutive.orchestrator.take_the_lead import TRAINING_TAG

    # A Take the lead training card is answered on its own (it asks whether
    # to do it alone next time), so it never joins a group.
    ids = [
        p.decision_instance_id for p in items
        if p.decision_instance_id is not None and TRAINING_TAG not in p.topic_tags
    ]
    if len(ids) < 2:
        return
    try:
        instances = get_decision_instances(ids)
    except Exception:
        logger.debug("today: grouping approvals failed", exc_info=True)
        return
    keys: dict[int, str] = {}
    for p in items:
        inst = instances.get(p.decision_instance_id or 0)
        if inst is None or TRAINING_TAG in p.topic_tags or inst.status != STATUS_PROPOSED or not inst.originating_session_id:
            continue
        try:
            payload = json.loads(inst.proposed_payload_json or "{}")
        except ValueError:
            payload = {}
        step = str(payload.get("tool") or "") if isinstance(payload, dict) else ""
        raw = "|".join((
            inst.originating_session_id, inst.decision_class, step, str(p.routed_to_person_id),
        ))
        keys[p.alert_id] = hashlib.sha256(raw.encode()).hexdigest()[:16]
    counts: dict[str, int] = {}
    for key in keys.values():
        counts[key] = counts.get(key, 0) + 1
    for p in items:
        shared = keys.get(p.alert_id)
        if shared is not None and counts[shared] > 1:
            p.group_key = shared


def _mark_waiting(items: list[ProposalItem]) -> None:
    """Fill ``waiting_because`` on a gated booking's card (the reason
    calendar_tools recorded when it held it; its text doesn't say why) and
    ``waiting_on`` on a teammate's held ask. Reads a decision only from its
    own card: its class and approver match. Never raises: a card without
    them still shows."""
    from openexecutive.memory.decision_ledger import get_decision_instances
    from openexecutive.orchestrator import department_gate

    booking_tag = "decision_class:meeting_scheduling"
    held_tag = f"decision_class:{department_gate.DECISION_CLASS}"
    cards = [
        p for p in items
        if p.decision_instance_id is not None and (booking_tag in p.topic_tags or held_tag in p.topic_tags)
    ]
    if not cards:
        return
    try:
        instances = get_decision_instances([i for p in cards if (i := p.decision_instance_id) is not None])
    except Exception:
        logger.debug("today: reading held cards failed", exc_info=True)
        return
    for p in cards:
        inst = instances.get(p.decision_instance_id or 0)
        if inst is None or inst.approver_person_id != p.routed_to_person_id:
            continue
        try:
            payload = json.loads(inst.proposed_payload_json or "{}")
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        if inst.decision_class == "meeting_scheduling" and booking_tag in p.topic_tags:
            p.waiting_because = str(payload.get("waiting_because") or "").strip()
        elif inst.decision_class == department_gate.DECISION_CLASS and held_tag in p.topic_tags:
            asker = payload.get("requested_by_person_id")
            name = str(payload.get("requested_by") or "").strip()
            # The reader's own ask held for their own OK: nobody else waits.
            if isinstance(asker, int) and asker != p.routed_to_person_id and name:
                p.waiting_on = name


def _parse_decision_instance_id(topic_tags: list[str]) -> int | None:
    """Extract the decision_instance id from a ``decision_instance:{id}`` tag.

    Returns None when the tag is absent or its suffix isn't an integer.
    """
    from openexecutive.memory.decision_ledger import DECISION_INSTANCE_TAG_PREFIX

    for tag in topic_tags:
        if tag.startswith(DECISION_INSTANCE_TAG_PREFIX):
            suffix = tag[len(DECISION_INSTANCE_TAG_PREFIX):]
            try:
                return int(suffix)
            except ValueError:
                # Malformed suffix — keep scanning in case a later tag is valid.
                continue
    return None


class InFlightItem(BaseModel):
    """An Executive commitment the briefing surfaces as 'about to happen'.

    A user-facing pending scheduled_action — a follow-up it will run or a
    nudge it will send. `target` is the resolved recipient name (or
    department / raw channel ref); `overdue` is True when run_at has already
    passed (the scheduler hasn't fired it yet).
    """

    action_id: int
    intent: str
    run_at: str
    kind: str
    channel: str
    target: str | None
    department: str | None
    overdue: bool


class AwaitingItem(BaseModel):
    """A person we're waiting on — the 'awaiting others' half of in-flight.

    Derived from the same open-commitment set that powers each person's
    `awaiting_reply_count`/`overdue` enrichment, surfaced as its own list so
    the briefing can show "we're chasing X" without scanning the roster.
    """

    person_id: int
    full_name: str
    role: str
    awaiting_count: int
    oldest_at: str | None
    overdue: bool


class HandledItem(BaseModel):
    kind: str
    summary: str
    at: str
    # The alert the move touched, when known — lets the UI offer Undo
    # (POST /alerts/{id}/reopen) right next to the "handled" row.
    alert_id: int | None = None
    # Structured view of the same audit row so the rail can render "who /
    # what / why" instead of one truncated sentence. All additive; `summary`
    # stays the fallback line.
    # Raw audit event type, for a pre-filtered /audit deep link.
    event_type: str = ""
    # The alert's headline when the move was made (a watch's slug for the
    # watching / stopped_watching kinds).
    headline: str | None = None
    # Who or what the move went to: a person's name (routed / nudged), the
    # survivor headline (merged), the new severity (escalated), the draft
    # title (drafted) or the workflow name (suggested_workflow).
    target: str | None = None
    # The "why": the cited evidence (closed / escalated) or the watch
    # policy's reason (watching / stopped_watching).
    detail: str = ""
    # Finer than `kind`: "resolved" | "dismissed" for a close (a dismissal is
    # a judgment call and must read differently), "proposed" for a route
    # that went through the authority gate instead of a DM, else "".
    outcome: str = ""
    # Server-minted evidence ref a close cited (S1 / R2 / A3), else "".
    evidence_ref: str = ""
    # The survivor a merge folded this alert into, for collapsing the pair.
    superseded_by_alert_id: int | None = None
    # The alert's status NOW: "open" (live in the /today queue) | "resolved" |
    # "dismissed" | "expired" | "merged" | "acked" (principal approved it) |
    # "inactive" (snoozed / past TTL, unswept); "" when there is no alert. The
    # rail is rebuilt from the audit log on every fetch, so this is what tells
    # the UI a close was already undone (offer "Reopened", not another Undo)
    # and whether a "still open" link has a card to land on.
    status: str = ""


class HandledRow(BaseModel):
    """One handled row per alert: the move that shows, the other moves on
    that alert under it, and how many duplicates were folded into it."""

    item: HandledItem
    also: list[HandledItem] = Field(default_factory=list)
    folded_in: int = 0


class FirstWeekFinding(BaseModel):
    title: str
    summary: str


class FirstWeekCardModel(BaseModel):
    """Home's first-week card (``briefing.first_week.first_week_card``)."""

    needs_goal: bool = False
    findings: list[FirstWeekFinding] = Field(default_factory=list)
    brief_tomorrow: bool = False


class HeldBackItem(BaseModel):
    """Lines grounding left out of one of the principal's briefs (the
    "Left out of your brief" block on Home, which the brief's note names)."""

    event_id: int
    # "morning brief" / "end-of-day digest"
    surface: str
    at: str
    lines: list[str]


class PointSource(BaseModel):
    """What a Right now point is about, when Home can open it: an email in
    the reader's own inbox (``kind`` "mail": its ids, and its reply card
    when one is open), a card in Needs you (``kind`` "alert"), or a team
    chat message (``kind`` "link": its link in that app, and the app's
    name)."""

    kind: Literal["mail", "alert", "link"]
    message_id: str | None = None
    thread_id: str | None = None
    decision_id: int | None = None
    alert_id: int | None = None
    url: str | None = None
    app: str | None = None


class NarrativePoint(BaseModel):
    """One point of Right now (the /today header): its Markdown, when it
    first appeared today (ISO-8601 UTC), and what it is about."""

    text: str
    since: str | None = None
    source: PointSource | None = None


def _point_source(raw: dict[str, Any] | None) -> PointSource | None:
    """A stored point source as the API shows it; None when unreadable."""
    if not raw:
        return None
    try:
        return PointSource.model_validate(raw)
    except ValueError:
        return None


class RightNowRow(BaseModel):
    """One row of Home's Right now list (``briefing.right_now_list``): what
    it is (``mail``, ``draft``, ``chat``), who it is from or to, its
    subject, the newest activity on it (ISO-8601 UTC), a short note on why
    it is listed, and what Home can open from it. ``key`` is what
    ``POST /today/right-now/dismiss`` takes."""

    key: str
    kind: Literal["mail", "draft", "chat"]
    who: str
    subject: str
    at: str
    note: str = ""
    source: PointSource | None = None


class NarrativeProgress(BaseModel):
    """What a Right now being written is doing, for the page to show in its
    place: ``reading`` what moved (mail, calendar, Needs you), ``writing``
    the header, ``checking`` each point cites something that moved. Plus how
    many emails from people they deal with came to the principal's own inbox
    since the served header was written (``since``), when there is one."""

    step: Literal["reading", "writing", "checking"]
    new_mail: int = 0
    since: str | None = None


class MorningBriefItem(BaseModel):
    """Today's delivered morning brief, for Right now's "Earlier today" link."""

    at: str
    text: str


class CalendarNextItem(BaseModel):
    """A meeting still ahead today, for Right now's calendar list. ``start``
    is ISO-8601 UTC; None with ``all_day``."""

    title: str
    start: str | None = None
    all_day: bool = False


class MeetingItem(BaseModel):
    """One of the caller's meetings to prepare (``briefing.meeting_brief``):
    a meeting today (still ahead) or tomorrow with someone outside the
    company. ``ref`` is opaque (``[A-Za-z0-9_-]``, 8 to 32 characters), never
    the calendar's own id; ``day`` is the company's local date; ``start`` and
    ``end`` are ISO 8601 with the company's offset; ``title`` is one line of
    at most 80 characters; ``outside`` is how many people outside the
    company; ``href`` is the meeting's own page. ``prepared`` is whether the
    person made its brief in the last two days, still in their
    Conversations; ``brief_href`` is that conversation, else null."""

    ref: str
    day: str
    start: str
    end: str
    title: str
    outside: int
    prepared: bool
    href: str
    brief_href: str | None = None


class MeetingAttendee(BaseModel):
    """Someone outside the company at a meeting, as the person's own
    calendar names them. ``name`` is "" when it gives none."""

    name: str
    email: str


class MeetingParty(BaseModel):
    """An ERPNext party a meeting's attendee is linked to."""

    party_type: str
    party: str
    title: str


class MeetingDetail(BaseModel):
    """GET /today/meetings/{ref}: the meeting, and who is outside."""

    meeting: MeetingItem
    attendees: list[MeetingAttendee]
    parties: list[MeetingParty]


class PartySearchIn(BaseModel):
    """POST /today/meetings/parties: the meeting's page, the letters the
    person typed, and optionally a party type."""

    model_config = ConfigDict(extra="forbid")

    ref: str = Field(min_length=8, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")
    text: str = Field(min_length=3, max_length=60)
    party_type: Literal["Customer", "Supplier"] | None = None

    @field_validator("text")
    @classmethod
    def _one_line(cls, value: str) -> str:
        text = " ".join(value.split())
        if not 3 <= len(text) <= 60 or not text.isprintable():
            raise ValueError("3 to 60 characters")
        return text


class PartyFound(BaseModel):
    """A party the search found: ``party`` is the ERP's own name for it (what
    the press takes), ``title`` and ``type`` are for showing, as text."""

    party_type: str
    party: str
    title: str
    type: str


class PartySearchOut(BaseModel):
    parties: list[PartyFound]
    truncated: bool


class PrepareIn(BaseModel):
    """POST /today/meetings/{ref}/prepare: the party the person chose, and
    optionally the company."""

    model_config = ConfigDict(extra="forbid")

    party_type: Literal["Customer", "Supplier"]
    party: str = Field(min_length=1, max_length=140)
    company: str | None = Field(default=None, min_length=1, max_length=140)

    @field_validator("party", "company")
    @classmethod
    def _as_named(cls, value: str | None) -> str | None:
        if value is not None and (value != value.strip() or not value.isprintable()):
            raise ValueError("the ERP's own name, as given")
        return value


class PreparedBriefOut(BaseModel):
    """A brief made: its conversation (``href``), the company it is for, and
    the others with this party's documents, each of which the page can
    prepare for."""

    conversation_id: str
    href: str
    title: str
    company: str
    other_companies: list[str]


class DoneRow(BaseModel):
    """One thing in Home's Done for you. ``key`` names it (``approval:<card
    id>`` for a card the viewer approved, else the activity row), and its
    ``status`` changes in place: ``working`` while it runs, then ``done`` or
    ``failed``. ``session_id`` is the chat that shows the work, when it ran
    as one; ``alert_id`` lets a failed approval be tried again."""

    key: str
    kind: str
    title: str
    detail: str = ""
    status: Literal["working", "done", "failed"] = "done"
    at: str
    session_id: str | None = None
    alert_id: int | None = None
    approval_id: int | None = None
    artifact_id: str | None = None


class PromiseItem(BaseModel):
    """One of the viewer's own promises from a customer or supplier
    (``integrations.erpnext_promises``), as Home shows it. Its shape is
    agreed with the ERP's own Home, which shows the same rows: change it
    only in step with that side. ``state``: ``missed`` (a check found it
    unkept past its grace), ``due`` (past its date and not checked since),
    else ``open``. ``note`` is this code's own words, never a model's."""

    id: int
    state: Literal["open", "due", "missed"]
    kind: Literal["pay", "deliver"]
    party: str
    doctype: Literal["Sales Invoice", "Purchase Order"]
    name: str
    # To pay: the amount promised and its currency; None to deliver.
    amount: float | None
    currency: str | None
    # To deliver: how many of the order's lines it covers; None to pay.
    lines: int | None
    # The day promised, YYYY-MM-DD.
    by: str
    # To pay: the invoice's outstanding at the last check; None until one.
    outstanding: float | None
    # When it was last checked (ISO 8601, UTC); None until it was.
    checked_at: str | None
    note: str | None
    # Its own place on the Promises page: "/promises?id=<id>".
    href: str


class WatchingItem(BaseModel):
    """One line of Home's Watching next: something the Executive is keeping
    an eye on and when it acts on it next. ``key`` is ``action:<id>`` (a
    follow-up or nudge it will send) or ``job:<id>`` (a standing job);
    ``POST /today/watching/stop`` ends that one thing. ``detail`` says what
    it does next ("I follow up with Priya Nair"), ``at`` when (ISO), which
    the page writes as "tomorrow at 9:00 AM"."""

    key: str
    kind: Literal["follow_up", "standing_job"]
    title: str
    detail: str = ""
    at: str | None = None


class WaitingElsewhereItem(BaseModel):
    """Something waiting on the reader that lives on another page (watch
    suggestions on the Watch list, say): one row in Home's Needs you that
    opens that page, so Home never calls the day quiet while it waits."""

    key: str
    title: str
    detail: str = ""
    count: int
    href: str
    # The row's button: "Review", "Look".
    action: str
    # The newest thing in it (ISO), for the row's age.
    at: str = ""


class TodayResponse(BaseModel):
    departments: list[DepartmentBriefItem]
    people: list[PersonBriefItem]
    proposals: list[ProposalItem]
    # Executive-voice narrative header — "here's what's going on" — served
    # from `briefing.narrative_cache` and regenerated off the hot path. None
    # until the first background generation has run (or on a cold cache).
    narrative: str | None = None
    # When the served narrative was written (ISO-8601 UTC), and whether a
    # fresher one is being written right now. The UI shows "Updated …" from
    # the first and re-polls /today while the second is true, so a new
    # narrative lands without a reload. Additive; None / False on a cold cache.
    narrative_generated_at: str | None = None
    narrative_stale: bool = False
    # While ``narrative_stale``: what the rewrite is doing, so the page shows
    # that instead of the header it replaces. Additive; None otherwise.
    narrative_progress: NarrativeProgress | None = None
    # The same narrative split for Home's Right now card
    # (``briefing.right_now``): the bold opener, the points with when each
    # first appeared today, and the Move today line. Plus when this reader
    # last looked, so the page can say what is new since. Additive.
    narrative_lead: str | None = None
    narrative_points: list[NarrativePoint] = Field(default_factory=list)
    narrative_move: str | None = None
    narrative_seen_at: str | None = None
    # When the served header was last found current (ISO-8601 UTC): now,
    # when nothing it reads has moved since it was written, so a quiet
    # header says "Checked 2:20 PM" rather than the hour it was written.
    # None while a fresher one is being written. Additive.
    narrative_checked_at: str | None = None
    # The principal's own: mail to their own inbox today from people they
    # don't deal with (strangers, bulk mail), as short "Name: subject"
    # labels (a few) and how many there were. Right now's "Also in" line,
    # never a point. Additive; empty / 0 for anyone else.
    inbox_also: list[str] = Field(default_factory=list)
    inbox_also_total: int = 0
    # The principal's own: Home's Right now list, one row per thing waiting
    # on them that Needs you doesn't show (``briefing.right_now_list``).
    # Built from the records on every load, never written by a model.
    # Additive; empty for anyone else.
    right_now: list[RightNowRow] = Field(default_factory=list)
    # Done for you: what the Executive did, or is doing, for the viewer in
    # the last day, one row per thing (``_done_for_you``). Home's only place
    # for it, so nothing in Needs you repeats it.
    done_for_you: list[DoneRow] = Field(default_factory=list)
    # The viewer's own promises from customers and suppliers, never anyone
    # else's (the principal's included): missed first, then due, then open
    # by date, at most ten. ``promises_total`` counts every open, due and
    # missed one, those beyond the ten included. [] / 0 when the switch
    # (``ERPNEXT_PROMISES``) doesn't cover the viewer. The missed and due
    # ones count in ``needs_you_count``. Read from this app's own rows only.
    promises: list[PromiseItem] = Field(default_factory=list)
    promises_total: int = 0
    # The principal's own: today's delivered morning brief and the meetings
    # still ahead today. Additive; None / empty for anyone else.
    morning_brief: MorningBriefItem | None = None
    calendar_next: list[CalendarNextItem] = Field(default_factory=list)
    # The caller's own meetings to prepare (``briefing.meeting_brief``):
    # always present, empty unless MEETING_BRIEF covers them and they have
    # Act as me and Read my calendar on, verified as themselves. Set last in
    # ``_today_for``, never in ``_build_today``.
    meetings_to_prepare: list[MeetingItem] = Field(default_factory=list)
    # In-flight work the Executive will do soon (pending follow-ups / nudges)
    # and people we're awaiting a reply from. Both additive, default empty.
    in_flight: list[InFlightItem] = []
    awaiting: list[AwaitingItem] = []
    # Multi-client practice mode only (2+ client slots): rollup cards for the
    # PARKED clients — overdue follow-ups, awaiting replies, renewals — so the
    # operator sees the whole practice from the active client's brief.
    # Additive, default empty (single-company installs ⇒ no section).
    practice_clients: list[ClientCockpitCard] = []
    # The signed-in caller resolved to a Person id via x-caller-email,
    # so the UI can split `proposals` into "routed to me" vs "across the
    # team" without leaking identity to the client. Null when no caller
    # could be resolved (unrostered signed-in user, or a CLI hit with
    # no header). See chat._resolve_caller_person_id.
    caller_person_id: int | None = None
    # Autonomous alert-review moves since the last delivered morning brief
    # (routed / nudged / escalated / drafted / merged / closed), newest first
    # — the "Executive handled N overnight" pill. Additive, default empty.
    handled_overnight: list[HandledItem] = Field(default_factory=list)
    # What grounding held back from the principal's briefs in the last day.
    # Set by GET /today for the principal alone, after the narrative inputs
    # are taken, so the held lines never reach a prompt.
    held_back: list[HeldBackItem] = Field(default_factory=list)
    # The install's first week (``briefing.first_week``), for the principal:
    # Home shows the first-week card instead of calling the day quiet.
    first_week: bool = False
    first_week_card: FirstWeekCardModel | None = None
    # Home's rules, for the caller (briefing.home_rules). Needs you: its
    # count (the caller's own proposals plus the cards other endpoints list
    # for them, such as Act as me's replies) and the older-than offer. The
    # summary line's phrases, the count tiles (solo's own tiles lead them in
    # the UI), the quiet day (nothing waiting anywhere: Home says nothing under
    # an empty Needs you) and its banner, the handled rows grouped one per alert
    # (the summary and the Handled tile count these), and the snooze times
    # every card's snooze actions use, in the caller's own time zone.
    needs_you_count: int = 0
    dismiss_older: DismissOffer | None = None
    summary: list[SummaryPart] = Field(default_factory=list)
    tiles: list[Tile] = Field(default_factory=list)
    quiet: bool = False
    quiet_banner: bool = False
    handled_rows: list[HandledRow] = Field(default_factory=list)
    snooze_choices: list[SnoozeChoice] = Field(default_factory=list)
    # Watching next (``_watching``): what it is keeping an eye on for the
    # reader, with when it acts next. The owner sees the company's; anyone
    # else only what they asked it to do.
    watching: list[WatchingItem] = Field(default_factory=list)
    # What waits on the reader on other pages (``_waiting_elsewhere``):
    # Needs you shows one row each and the day isn't quiet while any wait.
    waiting_elsewhere: list[WaitingElsewhereItem] = Field(default_factory=list)


class ActivityItem(BaseModel):
    """One row in the Executive's recent self-initiated activity feed.

    `kind` is a coarse classification — UI uses it to pick an icon / verb.
    `summary` is the human-readable one-liner. `target` names who or what
    the action was directed at (a Person, a channel, a department), or
    None when not applicable. `at` is an ISO timestamp.
    """

    kind: str
    summary: str
    actor: str
    target: str | None
    department: str | None
    at: str
    # A finished run's line on what came of it (`workflows.run_outcome`),
    # and the artifact id of its write-up when it kept one (`run:<id>`).
    detail: str | None = None
    artifact_id: str | None = None
    # An email it sent on its own, for Home's Done for you only
    # (owner-only there): its subject and the addresses it went to. Never
    # served, since this feed is the whole team's ("named, never quoted").
    mail_subject: str = Field(default="", exclude=True)
    mail_to: str = Field(default="", exclude=True)
    # What Take the lead did, for Done for you only: how, what made it look, and
    # what came of it (``_lead_line``). Never served, like the mail fields.
    lead_line: str = Field(default="", exclude=True)


class ActivityResponse(BaseModel):
    items: list[ActivityItem]


class DailyActivityCount(BaseModel):
    """One day in the Pulse heartbeat heatmap. `date` is YYYY-MM-DD (UTC)."""

    date: str
    count: int


class DailyActivityResponse(BaseModel):
    """Dense per-day activity counts for the last N days, oldest → newest.

    Every calendar day in the window is present (count 0 when nothing fired),
    so the UI can render a gap-free contribution grid without client-side fill.
    """

    days: list[DailyActivityCount]


# --------------------------------------------------------------------------- #
# Builder
# --------------------------------------------------------------------------- #

def _person_status(*, on_leave: bool, awaiting_reply: int, awaiting: int) -> str:
    """Single headline status for a person, highest-attention first."""
    if on_leave:
        return "on_leave"
    if awaiting_reply > 0:
        return "needs_reply"
    if awaiting > 0:
        return "awaiting"
    return "clear"


def _parse_aware(iso: str | None) -> datetime | None:
    """Parse an ISO timestamp to an aware UTC datetime, or None.

    Some on-disk timestamps (workflow `awaiting_until`, scheduled_action
    `awaiting_response_since`) are stored as a bare `.isoformat()` and can be
    timezone-naive. Assume UTC for those — mirroring nudge_engine._coerce_aware
    — so comparisons against `datetime.now(UTC)` neither raise TypeError (which
    would 500 the whole /today request) nor silently drop the signal.
    """
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _is_past(iso: str | None, now: datetime) -> bool:
    """True if an ISO timestamp is in the past. Malformed/empty → False."""
    dt = _parse_aware(iso)
    return dt is not None and dt < now


def _reply_overdue(oldest_iso: str | None, sla_hours: int, now: datetime) -> bool:
    """True if an awaited reply has gone unanswered past the person's SLA."""
    dt = _parse_aware(oldest_iso)
    return dt is not None and (now - dt) > timedelta(hours=sla_hours)


def _person_priority(
    *,
    on_leave: bool,
    awaiting: int,
    awaiting_overdue: bool,
    awaiting_reply: int,
    reply_overdue: bool,
    is_principal: bool,
) -> int:
    """Sort key — higher floats to the top of the roster. Overdue work and
    awaited replies dominate; on-leave sinks; principal breaks ties."""
    score = 0
    if reply_overdue:
        score += 60
    elif awaiting_reply > 0:
        score += 40
    if awaiting_overdue:
        score += 30
    elif awaiting > 0:
        score += 20
    if on_leave:
        score -= 40
    if is_principal:
        score += 1
    return score


def _shares_work_style_now(person: Any) -> bool:
    """Whether ``person`` has "Share my work style with the team" on right
    now, as a signal in their brief note's cache hash. Off when it can't be
    read (fails closed)."""
    try:
        from openexecutive.memory import history

        return history.can_share_work_style(person) and history.shares_work_style(person.id)
    except Exception:
        logger.warning("today: couldn't read work style sharing — treated as off", exc_info=True)
        return False


def _build_today(
    stale_out: list[StaleInsight] | None = None,
    *,
    include_private: bool = False,
    viewer: Any = None,
    fold_twins: bool = True,
    in_flight_for: ActivityAudience | None = None,
) -> TodayResponse:
    """Assemble the live dashboard snapshot.

    ``in_flight_for`` None lists every pending action in ``in_flight`` (the
    principal's Home and the server's own briefs); for anyone else
    (``_audience_for``) only the ones their own turns queued.

    Stays synchronous so the deprecated /morning-brief alias and the
    morning_brief workflow (which call this directly) need no changes; the LLM
    insight notes are served from cache here and regenerated off the hot path.
    When `stale_out` is provided, people whose cached note is missing/stale are
    appended for the caller to regenerate in the background — only when the
    roster has more than one person (the UI shows no People sidebar for one).

    The briefing narrative is NOT attached here — it is per-viewer (see
    `_attach_narrative`), so the caller-aware endpoints attach it after
    resolving the viewer from `x-caller-email`.
    """
    from openexecutive.departments.store import list_departments
    from openexecutive.memory.episodic import (
        last_contact_at_by_person,
        list_awaiting_replies_by_person,
    )
    from openexecutive.people import insights, insights_cache
    from openexecutive.people.channel import is_reachable_now, next_window_for
    from openexecutive.people.store import list_people
    from openexecutive.workflows.persistence import list_awaiting_runs

    now = datetime.now(UTC)
    depts = list_departments()
    people = list_people()
    awaiting_runs = list_awaiting_runs()
    awaiting_replies = list_awaiting_replies_by_person()
    last_contact = last_contact_at_by_person()

    pid_to_awaiting: dict[int, int] = {}
    pid_to_soonest: dict[int, str] = {}
    for run in awaiting_runs:
        pid = run.get("awaiting_person_id")
        if pid is not None:
            pid_to_awaiting[pid] = pid_to_awaiting.get(pid, 0) + 1
            until = run.get("awaiting_until") or ""
            if until and (pid not in pid_to_soonest or until < pid_to_soonest[pid]):
                pid_to_soonest[pid] = until

    dept_awaiting: dict[str, int] = {}
    for run in awaiting_runs:
        raw_state = run.get("state_json") or "{}"
        try:
            state = json.loads(raw_state)
        except (json.JSONDecodeError, TypeError):
            state = {}
        slug = state.get("department", "")
        if slug:
            dept_awaiting[slug] = dept_awaiting.get(slug, 0) + 1

    from openexecutive.departments.goals import list_goal_views

    try:
        views = list_goal_views()
    except Exception:
        logger.warning("today: goal owners unreadable", exc_info=True)
        views = []
    owner_by_goal = {v.goal.id: (v.owner_id, v.owner_name) for v in views}

    def _brief_row(
        slug: str, title: str, authority_level: str, goals: list[Goal]
    ) -> DepartmentBriefItem:
        # Surface the actual problem goals inline on the card — off_track
        # (worse) before at_risk, capped so a department with many goals can't
        # blow out the card. Goals already loaded, so no extra query. The id
        # tiebreaker makes intra-tier order deterministic regardless of how
        # the goals were loaded (today it's ORDER BY id; this pins it).
        attention = sorted(
            (g for g in goals if g.status in ("off_track", "at_risk")),
            key=lambda g: (0 if g.status == "off_track" else 1, g.id or 0),
        )[:_DEPT_ATTENTION_GOAL_CAP]
        return DepartmentBriefItem(
            slug=slug,
            title=title,
            authority_level=authority_level,
            goal_count=sum(1 for g in goals if g.status != "done"),
            at_risk_count=sum(1 for g in goals if g.status == "at_risk"),
            off_track_count=sum(1 for g in goals if g.status == "off_track"),
            awaiting_count=dept_awaiting.get(slug, 0) if slug else 0,
            unchecked_count=sum(
                1 for g in goals if g.status == "on_track" and not g.last_reviewed_at
            ),
            attention_goals=[
                GoalBrief(
                    key_result=g.key_result,
                    current=g.current,
                    target=g.target,
                    status=g.status,
                    owner_id=owner_by_goal.get(g.id, (None, ""))[0],
                    owner_name=owner_by_goal.get(g.id, (None, ""))[1],
                )
                for g in attention
            ],
        )

    dept_items = [
        _brief_row(ds.config.slug, ds.config.title, dept_authority.department_level(ds.config.slug).value, ds.goals)
        for ds in depts
    ]
    unassigned = [v.goal for v in views if not v.goal.department_slug]
    if unassigned:
        dept_items.append(_brief_row("", UNASSIGNED_GOALS_TITLE, "", unassigned))

    # Per-person insight notes only earn their model call when the brief has a
    # roster to show: the UI renders the People sidebar only for more than one
    # person, so a one-person install (solo, or a team before anyone is added)
    # would pay a daily LLM + peer-memory call for a note nobody sees. Decided
    # before the loop; cached notes are still served either way.
    collect_stale = stale_out is not None and len(people) > 1

    person_items = []
    # Per-person reply-overdue, kept separately from PersonBriefItem.overdue
    # (which also folds in workflow-SLA overdue) so the `awaiting` list — which
    # is specifically "we're waiting on their REPLY" — flags only late replies.
    reply_overdue_by_pid: dict[int, bool] = {}
    for person in people:
        pid = person.id or 0
        awaiting = pid_to_awaiting.get(pid, 0)
        soonest_sla_at = pid_to_soonest.get(pid)
        reply_count, oldest_reply = awaiting_replies.get(pid, (0, None))

        on_leave = person.on_leave_until is not None and now.date() <= person.on_leave_until
        reachable = is_reachable_now(person, now=now)
        next_window = None if reachable else next_window_for(person, after=now)
        awaiting_overdue = _is_past(soonest_sla_at, now)
        reply_overdue = _reply_overdue(oldest_reply, person.response_sla_hours, now)
        reply_overdue_by_pid[pid] = reply_overdue
        authority = [s.value for s in person.authority_scope]

        status = _person_status(on_leave=on_leave, awaiting_reply=reply_count, awaiting=awaiting)
        priority = _person_priority(
            on_leave=on_leave,
            awaiting=awaiting,
            awaiting_overdue=awaiting_overdue,
            awaiting_reply=reply_count,
            reply_overdue=reply_overdue,
            is_principal=person.is_principal,
        )

        signals: dict[str, Any] = {
            "role": person.role,
            "is_principal": person.is_principal,
            "status": status,
            "awaiting_count": awaiting,
            "soonest_sla_at": soonest_sla_at,
            "awaiting_reply_count": reply_count,
            "oldest_awaiting_reply_at": oldest_reply,
            "overdue": awaiting_overdue or reply_overdue,
            "on_leave_until": person.on_leave_until.isoformat() if person.on_leave_until else None,
            "reachable_now": reachable,
            "next_window_at": next_window.isoformat() if next_window else None,
            "authority_scope": authority,
            "department_slugs": person.department_slugs,
            "last_contact_at": last_contact.get(pid),
        }

        # Insight: serve from cache; collect stale entries for background regen.
        # Skip unsaved people (no stable id to key the cache on).
        insight: str | None = None
        if pid:
            signals["shares_work_style"] = _shares_work_style_now(person)
            input_hash = insights.build_insight_input_hash(signals)
            cached = insights_cache.get(pid)
            if cached is not None and cached.input_hash == input_hash:
                insight = cached.insight_text
            elif collect_stale and stale_out is not None:
                stale_out.append((person, signals, input_hash))

        person_items.append(PersonBriefItem(
            id=pid,
            full_name=person.full_name,
            role=person.role,
            is_principal=person.is_principal,
            preferred_channel=person.preferred_channel,
            awaiting_count=awaiting,
            soonest_sla_at=soonest_sla_at,
            status=status,
            awaiting_reply_count=reply_count,
            oldest_awaiting_reply_at=oldest_reply,
            on_leave_until=signals["on_leave_until"],
            reachable_now=reachable,
            next_window_at=signals["next_window_at"],
            authority_scope=authority,
            department_slugs=person.department_slugs,
            last_contact_at=last_contact.get(pid),
            overdue=awaiting_overdue or reply_overdue,
            priority=priority,
            insight=insight,
        ))

    # Attention-worthy people first; stable name order within a priority band.
    person_items.sort(key=lambda p: (-p.priority, p.full_name))

    from openexecutive.alerts.store import count_superseded_by
    from openexecutive.briefing.ranking import score_and_categorize
    from openexecutive.workflows.failure_alerts import SOURCE as FAILED_RUN_SOURCE
    from openexecutive.workflows.failure_alerts import failed_run_id
    from openexecutive.workflows.signoff_alerts import SOURCE as SIGNOFF_SOURCE
    from openexecutive.workflows.signoff_alerts import signoff_run_id

    raw_alerts = _board_alerts(now, include_private=include_private, viewer=viewer, fold_twins=fold_twins)
    superseded_counts = count_superseded_by()
    trust_by_slug = _watch_trust_by_slug(raw_alerts)
    proposal_items = []
    for alert in raw_alerts:
        # Surface every unread alert as a briefing action item, including
        # alerts with no routed_to_person_id. Previously these were
        # invisible — the Executive's create_alert tool calls (from
        # inbound triage, operational signals, etc.) produced rows that
        # landed in the table but never showed up in the briefing. The
        # UI splits "Needs you" vs "Across the team" using caller +
        # principal-owns-unrouted; everything stays one queue.
        #
        # Score + categorize so the UI can lead with genuinely-actionable
        # items and collapse low-signal monitoring noise.
        item_score, item_category, item_reason = score_and_categorize(
            alert, trust_by_slug=trust_by_slug, now=now
        )
        proposal_items.append(ProposalItem(
            alert_id=alert.id or 0,
            headline=alert.headline,
            body=_proposal_body(alert),
            model_body=_model_body(alert),
            body_plain=_plain_body(alert),
            routed_to_person_id=alert.routed_to_person_id,
            suggested_action=alert.suggested_action,
            created_at=alert.created_at,
            topic_tags=alert.topic_tags or [],
            score=item_score,
            category=item_category,
            surfaced_reason=item_reason,
            held_note=held_note(alert),
            decision_instance_id=_parse_decision_instance_id(alert.topic_tags or []),
            failed_run_id=(
                failed_run_id(alert.topic_tags or [])
                if alert.source == FAILED_RUN_SOURCE
                else None
            ),
            signoff_run_id=(
                signoff_run_id(alert.topic_tags or [])
                if alert.source == SIGNOFF_SOURCE
                else None
            ),
            roster_request=(
                _roster_request_card(alert.topic_tags or [])
                if alert.source == "roster_request" else None
            ),
            occurrence_count=alert.occurrence_count,
            last_seen_at=alert.last_seen_at,
            last_reviewed_at=alert.last_reviewed_at,
            review_verdict=alert.review_verdict,
            review_note=alert.review_note,
            recommended_move=alert.recommended_move,
            why_now=alert.why_now,
            due_at=alert.due_at,
            superseded_count=superseded_counts.get(alert.id or -1, 0),
            suggested_workflow=alert.suggested_workflow,
            needs=alert.needs,
            question=alert.question,
            choices=alert.choices,
            artifact_format=alert.artifact_format if alert.source == "artifact" else None,
            artifact_url=alert.artifact_url if alert.source == "artifact" else None,
            record=_erp_record(alert),
            evidence=_erp_evidence(alert),
        ))

    # Action items first (sharpest by score), monitoring noise after; ties
    # broken by recency (most recent first). Two-pass stable sort: order by
    # created_at DESC first, then by (category, -score) — Python's stable
    # sort preserves the recency order within equal category/score bands.
    # The UI further splits action items into "Needs you" / "Across the
    # team" and collapses the monitoring tail.
    proposal_items.sort(key=lambda p: p.created_at, reverse=True)
    proposal_items.sort(key=lambda p: (0 if p.category == "action" else 1, -p.score))
    _group_requests(proposal_items)
    _mark_waiting(proposal_items)

    response = TodayResponse(
        departments=dept_items,
        people=person_items,
        proposals=proposal_items,
        handled_overnight=_handled_overnight(now, include_private=include_private),
    )

    # In-flight commitments (pending follow-ups / nudges) + people we're
    # awaiting a reply from. Both reuse data already loaded above, so this
    # adds one cheap query (pending actions) and no extra LLM work. The
    # narrative hash above ignores these keys, so populating them here does
    # not affect narrative freshness.
    from openexecutive.memory.episodic import list_pending_scheduled_actions

    pid_to_name = {p.id: p.full_name for p in people if p.id}
    channel_lookup = _build_channel_lookup()
    in_flight_items: list[InFlightItem] = []
    # In flight for anyone but the principal: only what their own turns
    # queued, never a nudge or a cadence; nothing for a caller who resolved
    # to no one.
    try:
        if in_flight_for is None:
            pending = list_pending_scheduled_actions()
        elif in_flight_for.person_id is None:
            pending = []
        else:
            pending = list_pending_scheduled_actions(created_by_person_id=in_flight_for.person_id)
        for action in pending:
            target: str | None = None
            if action.assigned_to_person_id is not None:
                target = pid_to_name.get(action.assigned_to_person_id)
            if target is None:
                target = _resolve_channel_target(
                    channel_lookup, action.channel, action.channel_ref or ""
                )
            in_flight_items.append(InFlightItem(
                action_id=action.id or 0,
                intent=action.intent_text,
                run_at=action.run_at,
                kind=action.kind,
                channel=action.channel,
                target=target,
                department=action.department or None,
                overdue=_is_past(action.run_at, now),
            ))
    except Exception:
        logger.exception("today: in-flight scheduled actions read failed")

    awaiting_items = [
        AwaitingItem(
            person_id=p.id,
            full_name=p.full_name,
            role=p.role,
            awaiting_count=p.awaiting_reply_count,
            oldest_at=p.oldest_awaiting_reply_at,
            # Reply-specific overdue (not the person's combined SLA overdue),
            # since this list is about late *replies*.
            overdue=reply_overdue_by_pid.get(p.id, p.overdue),
        )
        for p in person_items
        if p.awaiting_reply_count > 0
    ]
    # Most-overdue first; within a group, those with a known oldest-awaited
    # timestamp (oldest first) ahead of any with none.
    awaiting_items.sort(
        key=lambda a: (not a.overdue, a.oldest_at is None, a.oldest_at or "")
    )

    response.in_flight = in_flight_items
    response.awaiting = awaiting_items

    # Parked clients in multi-client practice mode. The helper returns [] for
    # single-company installs (0–1 slots) and swallows its own errors.
    from openexecutive.config import get_settings as _get_settings

    response.practice_clients = format_practice_for_today(_get_settings())

    return response


def _classify_scheduled_action(kind: str, channel: str) -> str:
    """Map a fired scheduled_action to a UI-friendly activity kind.

    Mirrors the kind/channel taxonomy declared in
    openexecutive.memory.episodic.ScheduledAction. Unknown combinations
    fall back to "action" rather than raising — the activity feed is
    best-effort and should keep rendering even if a new kind is added
    that this code hasn't been taught about.
    """
    if kind == "proactive_nudge":
        return "nudge_sent"
    if kind == "dept_cadence":
        return "cadence_sent"
    if kind == "awaiting_human":
        return "workflow_resumed"
    if channel in ("slack_dm", "discord_dm"):
        return "dm_sent"
    if channel == "email":
        return "email_sent"
    if channel == "telegram":
        return "dm_sent"
    return "action"


def _build_channel_lookup() -> dict[tuple[str, str], str]:
    """Map (channel, channel_ref) → person.full_name for the whole roster.

    Lets the activity rail and the in-flight list say "DM Jordan Avery"
    instead of leaking a raw Discord/Slack/Telegram id. Built once per
    request by the caller.
    """
    from openexecutive.people import registry as people_registry

    lookup: dict[tuple[str, str], str] = {}
    for person in people_registry.list_people():
        if person.discord_user_id:
            lookup[("discord_dm", person.discord_user_id)] = person.full_name
        if person.slack_user_id:
            lookup[("slack_dm", person.slack_user_id)] = person.full_name
        if person.telegram_chat_id:
            lookup[("telegram", person.telegram_chat_id)] = person.full_name
        for address in [person.email, *person.email_aliases]:
            if address:
                lookup[("email", address.lower())] = person.full_name
    return lookup


def _resolve_channel_target(
    lookup: dict[tuple[str, str], str], channel: str, channel_ref: str
) -> str | None:
    """Resolve a (channel, channel_ref) to a person name, or the raw ref.

    Email channel_refs sometimes carry a "|thread_id" suffix (written by the
    scheduler runner) — strip it before the email lookup.
    """
    if not channel_ref:
        return None
    key_ref = (
        channel_ref.split("|", 1)[0].strip().lower()
        if channel == "email"
        else channel_ref
    )
    return lookup.get((channel, key_ref), channel_ref)


# Held Take the lead actions (orchestrator.take_the_lead.DECISION_CLASS).
TAKE_THE_LEAD_CLASS = "take_the_lead_action"
DEPARTMENT_ACTION_CLASS = "department_action"

# Terminal decision-instance status → human verb for the activity rail.
_DECISION_STATUS_LABEL = {
    "approved_unchanged": "Approved",
    "approved_with_edit": "Approved (edited)",
    "rejected": "Rejected",
    "auto_no_response": "Expired (no response)",
    "reversed": "Reversed",
    "executed": "Done",
    "failed": "Failed",
    "closed_externally": "Closed",
}


def _payload_is_private(payload_json: str | None) -> bool:
    """Whether a decision payload is private to the principal (a booking with
    one of their contacts — see ``calendar_tools``)."""
    try:
        data = json.loads(payload_json or "")
    except (json.JSONDecodeError, TypeError):
        return False
    return isinstance(data, dict) and data.get("private") is True


def _payload_headline(payload_json: str | None) -> str | None:
    """Best-effort human label from a decision payload JSON blob.

    Decision payloads aren't a fixed shape, so probe the common human-readable
    keys in priority order; return None if none are present or the blob is not
    parseable, so the caller can fall back to the decision_class.
    """
    if not payload_json:
        return None
    try:
        data = json.loads(payload_json)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("summary", "title", "headline", "name"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _app_action_summary(instance: Any) -> str | None:
    """What a card left from chat (``orchestrator.app_control``) did, in its
    own words ("Deleted the department “Finance”"), or what it would have
    done ("Turned down: Delete the department “Finance”"). "" for a card on
    something private to its person (left off the feed); None for any other
    decision class. Its payload's title is only the item's name, so the
    generic "Approved: Finance" read as the Executive approving a decision."""
    from openexecutive.orchestrator.app_control import DECISION_CLASS

    if instance.decision_class != DECISION_CLASS:
        return None
    final = _payload_dict(instance.final_payload_json)
    proposed = _payload_dict(instance.proposed_payload_json)
    if not _team_visible_app_action(str(proposed.get("action") or "")):
        return ""  # names something private (a chat, a file, a memory): left out
    did = final.get("did")
    if isinstance(did, str) and did.strip() and instance.status in _APPROVED_STATUSES:
        return f"{did.strip()} (asked for in chat, approved on its card)"
    card = final.get("card") or proposed.get("card") or proposed.get("title") or "a change from chat"
    if instance.status in _APPROVED_STATUSES:
        verb = "Done"
    else:
        verb = {"rejected": "Turned down", "failed": "Didn't go through"}.get(instance.status, "Not done")
    return f"{verb}: {str(card).strip()}"


_APPROVED_STATUSES = frozenset({"approved_unchanged", "approved_with_edit", "executed"})

# Cards whose item the whole team may see by name (``app_control_catalog``);
# the rest (a chat's title, a file, a memory) stay off this shared feed.
_TEAM_VISIBLE_APP_ACTIONS = frozenset({"add_department", "rename_department", "delete_department"})


def _team_visible_app_action(action_name: str) -> bool:
    return action_name in _TEAM_VISIBLE_APP_ACTIONS


def _payload_dict(payload_json: str | None) -> dict[str, Any]:
    try:
        data = json.loads(payload_json or "")
    except (json.JSONDecodeError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


# The Executive's own daily rhythm runs. Each lands as a dated
# "workflow_done: Executive Reflection 2026-09-28" row every day: fine on the
# rail, but noise to the header and the briefs (and the dated title moved the
# brief's "unchanged" fingerprint every day, so it never suppressed).
RHYTHM_WORKFLOWS: frozenset[str] = frozenset({
    "morning_brief", "end_of_day_digest", "executive_reflection", "weekly_review",
})


class ActivityAudience(BaseModel):
    """Who a feed narrower than the principal's is for (`_activity_audience`).

    ``person_id`` is the caller's People id (None: nobody resolved, so no row
    is theirs). ``demo`` keeps only rows about the caller's own activity; a
    teammate (``demo`` False) also gets what is company-public. What each
    gets, source by source, is in `_build_activity`.
    """

    person_id: int | None
    demo: bool


def _build_activity(
    limit: int,
    since: datetime | None = None,
    *,
    include_alert_raised: bool = True,
    exclude_workflows: frozenset[str] = frozenset(),
    audience: ActivityAudience | None = None,
    without_paused: bool = False,
) -> ActivityResponse:
    """Aggregate recent self-initiated Executive activity across sources.

    ``audience`` None is the whole feed: the principal's, and the server's
    own reads (the briefs, the reflection, the alert review). Anyone else's
    feed (``ActivityAudience``) keeps, per source:

      • scheduled actions — only those the caller's own turns queued
        (``created_by_person_id``), never a nudge;
      • decisions and initiatives — a teammate's yes (active decisions and
        the initiatives render into every person's turns), a demo caller's no;
      • advice — the principal's alone (it comes from their conversations);
      • workflow runs — a teammate the runs they may see (team runs, their
        own, those waiting on them: ``persistence.run_visible_to``); a demo
        caller only the runs they started;
      • resolved cards — only those routed to or resolved by the caller;
      • Take the lead rows — the principal's alone (they name the mail it
        sent);
      • raised alerts — a teammate those routed to no one (the shared board)
        or to them; a demo caller only those routed to them.

    ``since`` bounds the feed to items at/after that instant (the briefs pass
    the previous delivery time so "what changed" is a real delta); the pool
    is widened so a busy history cannot starve the window.

    ``exclude_workflows`` drops completed runs of those workflow names (the
    header and the briefs pass ``RHYTHM_WORKFLOWS``).

    ``include_alert_raised=False`` omits the ``alert_raised`` source entirely.
    The rail wants it — a raise really happened, even if the card is gone — but
    the briefing narrative wants neither half of it. A *closed* alert read as
    live work the principal had already settled. A *live* one is worse than
    redundant: ``lifecycle.is_live`` is the very predicate behind
    ``list_live_alerts``, so every live raise is already a proposal card, and
    the header prompt forbids re-listing the cards. Dropping the source is also
    why this is not a post-pull filter: ``recent_alerts`` would otherwise burn
    the whole pool on closed rows and starve the live ones out of the feed.

    ``without_paused`` leaves out the alerts that came in while paused
    (``alerts.dispatcher.came_in_while_paused``): the briefs, the reflection
    and the alert review message people, and nobody is messaged about those,
    then or later.

    Sources, all pulled from the shared SQLite database:
      • scheduled_actions with status='done' — fired follow-ups, nudges,
        cadences, workflow resumes. Internal channels and the nudge_scan
        heartbeat are filtered out (no user-visible side effect).
      • decisions — items the extractor recorded the user committed to.
      • advice_given — strategic advice the system rendered worth keeping.
      • workflow_runs with status='done' — briefings, department check-ins,
        research runs the Executive completed on its own initiative.
      • initiatives — projects the Executive kicked off / is tracking.
      • decision_instances that reached a terminal state — gated proposals
        approved / rejected / reversed (the autonomy gate outcomes).
      • alerts — operational signals the Executive raised.

    Items are merged, sorted by timestamp DESC, and capped at `limit`.
    The caller is expected to clamp `limit` (the route does this).
    """
    from openexecutive.alerts import store as alerts_store
    from openexecutive.memory import decision_ledger
    from openexecutive.memory.episodic import (
        get_recent_advice,
        get_recent_decisions,
        get_recent_initiatives,
        list_scheduled_actions,
    )
    from openexecutive.workflows import persistence as wf_persistence

    items: list[ActivityItem] = []

    # Pull a generous pool from each source so the post-merge sort
    # produces a representative top-N; the route clamps `limit` itself.
    pool = max(limit * 3, 30) if since is None else max(limit * 5, 50)

    # Resolve channel_ref → person.full_name once per request so the
    # activity rail can say "DM'd Jordan Avery" instead of leaking the
    # raw Discord/Slack/Telegram id.
    channel_lookup = _build_channel_lookup()

    def _resolve_target(channel: str, channel_ref: str) -> str | None:
        return _resolve_channel_target(channel_lookup, channel, channel_ref)

    # Departments in propose_only mode get marked done by the runner
    # WITHOUT dispatching (scheduler/runner.py:135). The action shows up
    # in the activity feed because status=done, but no DM actually went
    # out — labelling those as "DM'd" is misleading. Override the kind
    # so the UI renders them with a different verb ("Proposed to …").
    from openexecutive.departments import store as dept_store
    propose_only_depts = {
        d.config.slug
        for d in dept_store.list_departments()
        if dept_authority.department_level(d.config.slug) == "propose_only"
    }

    from openexecutive.alerts.models import is_private_alert, visible_alert

    everything = audience is None
    teammate = audience is not None and not audience.demo
    viewer_id = audience.person_id if audience is not None else None

    if everything:
        fired = list_scheduled_actions(status="done", limit=pool, exclude_internal=True)
    elif viewer_id is None:
        fired = []
    else:
        fired = list_scheduled_actions(
            status="done", limit=pool, exclude_internal=True, created_by_person_id=viewer_id,
        )
    for action in fired:
        if action.kind == "nudge_scan" or action.channel == "__internal__":
            continue
        if not everything and action.kind == "proactive_nudge":
            continue
        # `created_at` is when the action was queued, not when it fired.
        # For ad-hoc follow-ups these are typically minutes apart, but
        # long-running cadences/nudges can have `run_at` days after
        # `created_at`. There is no `done_at` column today; switching
        # to `run_at` would be more truthful for fired actions but is
        # a wider schema change to defer.
        kind = _classify_scheduled_action(action.kind, action.channel)
        if action.department and action.department in propose_only_depts:
            kind = "proposal_routed"
        items.append(ActivityItem(
            kind=kind,
            summary=action.intent_text,
            actor="Executive",
            target=_resolve_target(action.channel, action.channel_ref or ""),
            department=action.department or None,
            at=action.created_at,
        ))

    for decision in get_recent_decisions(limit=pool) if everything or teammate else []:
        items.append(ActivityItem(
            kind="decision_logged",
            summary=decision.summary,
            actor="Executive",
            target=None,
            department=decision.department or None,
            at=decision.timestamp,
        ))

    for advice in get_recent_advice(limit=pool) if everything else []:
        items.append(ActivityItem(
            kind="advice_given",
            summary=advice.advice_summary,
            actor="Executive",
            target=None,
            department=advice.department or None,
            at=advice.timestamp,
        ))

    # Completed workflow runs — briefings, department check-ins, research runs
    # the Executive finished on its own. The status filter is pushed into SQL
    # (not applied after the pull) so a backlog of running/awaiting runs can't
    # starve the done ones out of the pool. Bucket at `updated_at` (completion).
    # The whole feed lists team runs only: a run someone started by hand is
    # theirs alone (`persistence.run_visible_to`), so it is in their own feed.
    # Rows say what the work was and what came of it (`run_outcome`), never
    # the run's log title ("Executive Research (periodic)").
    from openexecutive.workflows import run_outcome

    if everything:
        runs = wf_persistence.list_runs(status="done", limit=pool, visible_to=None, with_body=True)
    elif teammate:
        runs = wf_persistence.list_runs(status="done", limit=pool, visible_to=viewer_id, with_body=True)
    elif viewer_id is None:
        runs = []
    else:
        runs = wf_persistence.list_runs(status="done", limit=pool, started_by=viewer_id, with_body=True)
    for run in runs:
        if run.get("workflow_name") in exclude_workflows:
            continue
        items.append(ActivityItem(
            kind="workflow_done",
            summary=run_outcome.plain_name(run),
            actor="Executive",
            target=None,
            department=None,
            at=run["updated_at"],
            detail=run_outcome.outcome_line(run),
            artifact_id=run_outcome.write_up_id(run),
        ))

    # Initiatives the Executive kicked off / is tracking. `created_at` marks
    # when it started; a non-active status is appended so the row reads true.
    for initiative in get_recent_initiatives(limit=pool) if everything or teammate else []:
        summary = initiative.title
        if initiative.status and initiative.status != "active":
            summary = f"{summary} ({initiative.status})"
        items.append(ActivityItem(
            kind="initiative_started",
            summary=summary,
            actor="Executive",
            target=None,
            department=initiative.department or None,
            at=initiative.created_at,
        ))

    # Gated decisions that reached a terminal state (approved / rejected /
    # reversed / …). The pending ones are surfaced as proposals, not activity.
    for instance in decision_ledger.list_recent_resolved(limit=pool):
        if not everything and (
            viewer_id is None
            or viewer_id not in (instance.approver_person_id, instance.resolver_person_id)
        ):
            continue  # someone else's card
        if _payload_is_private(instance.proposed_payload_json):
            continue  # a meeting with one of the principal's contacts
        if instance.decision_class == TAKE_THE_LEAD_CLASS:
            continue  # its card quotes the message: the Take the lead rows below say what it did
        if instance.decision_class == DEPARTMENT_ACTION_CLASS:
            continue  # it quotes a teammate's conversation; the audit log keeps who approved it
        label = _DECISION_STATUS_LABEL.get(instance.status, "Resolved")
        app_action = _app_action_summary(instance)
        if app_action == "":
            continue
        if app_action is not None:
            items.append(ActivityItem(
                kind="decision_resolved",
                summary=app_action,
                actor="Executive",
                target=None,
                department=instance.department or None,
                at=instance.resolved_at or instance.created_at,
            ))
            continue
        detail = (
            _payload_headline(instance.final_payload_json)
            or _payload_headline(instance.proposed_payload_json)
            or instance.decision_class.replace("_", " ")
        )
        items.append(ActivityItem(
            kind="decision_resolved",
            summary=f"{label}: {detail}",
            actor="Executive",
            target=None,
            department=instance.department or None,
            at=instance.resolved_at or instance.created_at,
        ))

    # Take the lead as the Executive: what it did on its own, and what it
    # did once someone approved it (orchestrator.take_the_lead). Named, never
    # quoted: this feed is the whole team's.
    from openexecutive.orchestrator import take_the_lead

    try:
        led = take_the_lead.done([take_the_lead.SCOPE_EXECUTIVE], days=30, limit=pool) if everything else []
    except Exception:
        logger.warning("activity: couldn't read Take the lead's rows", exc_info=True)
        led = []
    jobs = take_the_lead.jobs_by_id() if led else {}
    answers = _answers([(r.to_person_id, r.at) for r in led if r.to_person_id is not None])
    for row in led:
        if row.status not in ("done", "approved"):
            continue
        if "__" in row.tool and not take_the_lead.mcp_tool_acts(row.tool):
            # A connected-app read logged before reads stopped being gated
            # ("Get gmail messages content batch") did nothing for anyone.
            continue
        # An email names who it went to ("Emailed Riley Park"),
        # never the raw tool ("Send gmail message").
        # The feed is the whole team's: it names teammates only, and an
        # email to anyone else (a contact, an outside address) is "Sent an
        # email". Done for you, the owner's own, names them all.
        team = _mail_names(row.mail_to, team_only=True)
        mailed = bool(row.mail_to) or take_the_lead.is_mail_send(row.tool)
        summary = f"Emailed {team}" if team else "Sent an email" if mailed else row.summary
        items.append(ActivityItem(
            kind="took_the_lead",
            summary=summary if row.status == "done" else f"{summary} (after a yes)",
            actor="Executive",
            target=team or None,
            department=None,
            at=row.at,
            mail_subject=row.mail_subject,
            mail_to=row.mail_to,
            lead_line=_lead_line(row, jobs, answers),
        ))

    # Operational alerts the Executive raised. For the rail, all statuses are
    # included on purpose: this is a historical "what happened" feed (like
    # decisions / advice, which have no status), so an alert later read or
    # dismissed still represents a real raise event at its `created_at`. The
    # narrative opts the whole source out — see the docstring.
    # Decision-scheduling alerts are excluded in SQL (not after the pull, so
    # they can't starve real alerts out of the pool) — they are the companion
    # alert for a gated booking, already represented by the `decision_resolved`
    # rows above (and as a live proposal while pending), so surfacing them here
    # would double-count.
    for alert in (alerts_store.recent_alerts(
        limit=pool, exclude_source=decision_ledger.DECISION_ALERT_SOURCE,
    ) if include_alert_raised else []):
        if is_private_alert(alert) or not visible_alert(alert, None):
            continue  # the rail is shown to everyone
        if without_paused and came_in_while_paused(alert):
            continue
        routed = alert.routed_to_person_id
        theirs = viewer_id is not None and routed == viewer_id
        if not (everything or theirs or (teammate and routed is None)):
            continue  # someone else's card (a demo caller: their own only)
        items.append(ActivityItem(
            kind="alert_raised",
            summary=alert.headline,
            actor="Executive",
            target=None,
            department=None,
            at=alert.created_at,
        ))

    if since is not None:
        items = [
            i for i in items
            if (at := _parse_aware(i.at)) is not None and at >= since
        ]
    items.sort(key=lambda i: i.at, reverse=True)
    return ActivityResponse(items=items[:limit])


def _build_daily_activity(days: int, counts: dict[str, int] | None = None) -> DailyActivityResponse:
    """Dense per-day activity counts for the Pulse heartbeat heatmap.

    Delegates the bucketing to `episodic.count_activity_by_day` (sparse: only
    days with activity), then fills every calendar day in the window so the
    grid has no holes. Window = the last `days` days inclusive of today (UTC),
    returned oldest → newest. The caller clamps `days`. ``counts`` (date →
    count) replaces the whole-company bucketing: a narrower caller's own.
    """
    from openexecutive.memory.episodic import count_activity_by_day

    if counts is None:
        counts = dict(count_activity_by_day(days))
    start = datetime.now(UTC).date() - timedelta(days=days - 1)
    out: list[DailyActivityCount] = []
    for offset in range(days):
        date = (start + timedelta(days=offset)).isoformat()
        out.append(DailyActivityCount(date=date, count=counts.get(date, 0)))
    return DailyActivityResponse(days=out)


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #

async def _regen_stale_insights(stale: list[StaleInsight]) -> None:
    """Regenerate and cache insight notes off the request hot path.

    Runs as a FastAPI background task after the response is sent. Each person
    is generated concurrently and guarded so one slow/failed model call can
    neither hang the batch nor surface to the user.
    """
    from openexecutive.people import insights, insights_cache

    async def _one(person: Person, signals: dict[str, Any], input_hash: str) -> None:
        try:
            text = await asyncio.wait_for(
                insights.generate_person_insight(person, signals),
                timeout=25.0,
            )
        except Exception:
            logger.exception("today: insight regen failed for person_id=%s", person.id)
            return
        if text and person.id:
            if _shares_work_style_now(person) != bool(signals.get("shares_work_style")):
                # The switch changed while the note was written: it may not
                # match the hash, so leave it for the next load to rebuild.
                return
            insights_cache.put(insights_cache.PersonInsight(
                person_id=person.id,
                input_hash=input_hash,
                insight_text=text,
                generated_at=insights_cache.utc_now_iso(),
            ))

    await asyncio.gather(*(_one(p, s, h) for p, s, h in stale))


# --------------------------------------------------------------------------- #
# Per-viewer briefing narrative
# --------------------------------------------------------------------------- #

def _viewer_for(
    response: TodayResponse, caller_person_id: int | None
) -> PersonBriefItem | None:
    """The PersonBriefItem for the resolved caller, or None."""
    if caller_person_id is None:
        return None
    return next((p for p in response.people if p.id == caller_person_id), None)


def _cites_paused_alert(text: str, alert_of: dict[str, int]) -> set[str]:
    """The ``right_now.point_key`` of each point of ``text`` that cites an
    alert that came in while paused (``alerts.dispatcher.came_in_while_paused``;
    ``alert_of`` is the header's tag → alert id, outside signals included). Nobody is messaged about those,
    then or later, so the "Right now" ping leaves them out; Home still shows
    them. A failed read counts every point that cites an alert."""
    from openexecutive.alerts.store import paused_alert_ids
    from openexecutive.briefing.header_context import point_citations
    from openexecutive.briefing.right_now import point_key

    if not alert_of:
        return set()
    try:
        marked = paused_alert_ids(alert_of.values())
    except Exception:
        logger.exception("today: couldn't read the pause marks")
        marked = set(alert_of.values())
    held_tags = {tag for tag, aid in alert_of.items() if aid in marked}
    return {point_key(point) for point, cited in point_citations(text) if cited & held_tags}


def _action_proposals(
    proposals: list[ProposalItem], *, include_private: bool = False
) -> list[ProposalItem]:
    """Action-category proposals only — drops monitoring/watchlist noise.

    The narrative is a SYNTHESIS (not a re-list of the cards), so it should
    reason over the signal — decisions/approvals — and ignore the passive
    monitoring items the UI collapses into its own section.

    A private alert (``alerts.models.PRIVATE_ALERT_TAG``) is kept only with
    ``include_private``: the principal's own scope, which no one else is
    served. The shared ``company`` scope an unresolved caller reads, and a
    teammate's, are written from what everyone may see.
    """
    from openexecutive.alerts.models import is_private_alert

    # A roster-request card names a stranger by the name they gave: it stays
    # a card and never reaches the narrative model.
    return [
        p for p in proposals
        if p.category == "action" and (include_private or not is_private_alert(p))
        and p.roster_request is None
    ]


# How recent a monitoring signal must be to reach the header's EXTERNAL block.
_EXTERNAL_WINDOW = timedelta(hours=24)
_EXTERNAL_MAX = 5


def _fresh_external(
    proposals: list[ProposalItem], *, include_private: bool, now: datetime
) -> list[ProposalItem]:
    """Monitoring signals raised in the last day, newest first. They never
    count as needing attention on their own; they only give the header the
    outside world when something else is going on."""
    from openexecutive.alerts.models import is_private_alert

    fresh = [
        p for p in proposals
        if p.category == "monitoring"
        and (include_private or not is_private_alert(p))
        and (at := _parse_aware(p.created_at)) is not None
        and now - at <= _EXTERNAL_WINDOW
    ]
    fresh.sort(key=lambda p: p.created_at, reverse=True)
    return fresh[:_EXTERNAL_MAX]


def _viewer_slice(
    response: TodayResponse, viewer: PersonBriefItem, *, demo: bool = False
) -> dict[str, Any]:
    """A `today_data`-shaped dict scoped to one non-principal teammate:
    the action items in their Needs you + their departments' goal health.
    Mirrors Home's lane (``home_rules.lane``): the cards routed to them, and
    for a demo person (``demo``) the cards routed to no one too, which are
    what a demo install shows them; never a private one
    (``_action_proposals``). The principal-only 'people waiting on you'
    section is dropped (empty people list)."""
    depts = set(viewer.department_slugs)
    proposals = [
        p for p in _action_proposals(response.proposals)
        if p.routed_to_person_id == viewer.id or (demo and p.routed_to_person_id is None)
    ]
    departments = [d for d in response.departments if d.slug and d.slug in depts]
    # Of the goals with no department, only the ones on this teammate.
    for d in response.departments:
        if d.slug:
            continue
        mine = [g for g in d.attention_goals if g.owner_id == viewer.id]
        if mine:
            departments.append(d.model_copy(update={
                "goal_count": len(mine),
                "at_risk_count": sum(1 for g in mine if g.status == "at_risk"),
                "off_track_count": sum(1 for g in mine if g.status == "off_track"),
                "attention_goals": mine,
            }))
    return {
        "departments": [d.model_dump() for d in departments],
        "people": [],
        "proposals": [p.model_dump() for p in proposals],
    }


def _narrative_inputs(
    response: TodayResponse, caller_person_id: int | None
) -> tuple[str, dict[str, Any], dict[str, str] | None, PersonBriefItem | None]:
    """Resolve (cache scope, scoped today_data, viewer descriptor, viewer row).

    Three scopes:
      * ``principal`` (DEFAULT_SCOPE) — the resolved principal. Their own, so
        it may carry what is private to them (their contacts' mail and
        alerts); nobody else is ever served it.
      * ``company`` — any caller that resolved to no roster row. The
        whole-company synthesis written from what everyone may see.
      * ``person:<id>`` — a non-principal teammate: a role-scoped slice.
    """
    from openexecutive.briefing import narrative_cache

    viewer = _viewer_for(response, caller_person_id)
    if viewer is None or viewer.is_principal:
        # Whole-company synthesis: feed all ACTION proposals (mine + across the
        # team) so the narrative can connect them, minus monitoring noise.
        # At-risk depts / activity stay company-wide.
        own = viewer is not None
        data = response.model_dump()
        data["proposals"] = [
            p.model_dump()
            for p in _action_proposals(response.proposals, include_private=own)
        ]
        data["external"] = [
            p.model_dump()
            for p in _fresh_external(
                response.proposals, include_private=own, now=datetime.now(UTC)
            )
        ]
        scope = narrative_cache.DEFAULT_SCOPE if own else narrative_cache.COMPANY_SCOPE
        return scope, data, None, viewer
    return (
        f"person:{caller_person_id}",
        # A demo person's header covers the shared cards their Home shows
        # them; the served text names the principal by role
        # (`_hide_other_demo_people`).
        _viewer_slice(response, viewer, demo=_demo_caller(viewer.id, principal=False)),
        {"name": viewer.full_name, "role": viewer.role},
        viewer,
    )


def _narrative_activity(
    viewer: PersonBriefItem | None, viewer_desc: dict[str, str] | None, *, whole: bool = False,
) -> list[dict[str, Any]]:
    """The activity list the narrative reasons over.

    It is rendered into the context, so it is covered by the cache key like
    everything else the model sees (``narrative_cache.build_narrative_input_
    hash`` hashes the rendered context). On a quiet board it is never built:
    `_narrative_context` short-circuits to the fixed quiet line first, so the
    rail's churn cannot trigger model calls on a board with nothing on it.

    ``alert_raised`` is excluded (see `_build_activity`): live raises are the
    proposal cards, which the header must not re-list, and closed ones are
    settled work.

    ``viewer_desc`` is `_narrative_inputs`' third element: non-None only for a
    non-principal teammate, whose feed is narrowed to their own departments.
    Taken as-is rather than as a bool so the call site passes what it already
    holds instead of re-deriving the same condition.
    """
    # Only the principal's own scope (``whole``) reasons over the whole feed.
    # A teammate's or demo person's header reads their own feed, and the
    # shared ``company`` scope (a caller who resolved to no one) the feed of
    # nobody in particular: none of it.
    audience: ActivityAudience | None
    if viewer_desc is not None and viewer is not None:
        audience = _viewer_audience(viewer)
    elif whole:
        audience = None
    else:
        audience = ActivityAudience(person_id=None, demo=True)
    activity = [
        item.model_dump()
        for item in _build_activity(
            20, include_alert_raised=False, exclude_workflows=RHYTHM_WORKFLOWS, audience=audience,
        ).items
    ]
    if viewer_desc is not None and viewer is not None:
        # Teammate view: keep only activity in their departments.
        vdepts = set(viewer.department_slugs)
        activity = [a for a in activity if a.get("department") in vdepts]
    return activity


def _nothing_needs_attention(today_data: dict[str, Any], mode: str = "team") -> bool:
    """True when the viewer's slice holds nothing that wants a decision.

    The header's job is to synthesize what needs attention. With no action
    proposals, no at-risk/off-track department and nobody awaiting, there is
    nothing to synthesize — and handing the model only the history rail makes
    it manufacture urgency out of settled items. Callers emit a fixed quiet
    line instead of spending a model call. Solo never renders who is
    awaiting (the Executive coordinates nobody but the principal there), so
    it does not count here either.
    """
    if today_data.get("proposals"):
        return False
    if any(
        d.get("at_risk_count", 0) or d.get("off_track_count", 0)
        for d in today_data.get("departments", [])
    ):
        return False
    if mode == "solo":
        # Solo's own open items (DUE THIS WEEK) want attention too.
        return not today_data.get("due_soon")
    return not any(p.get("awaiting_count", 0) for p in today_data.get("people", []))


def _with_due_soon(
    today_data: dict[str, Any],
    mode: str,
    viewer_desc: dict[str, str] | None,
    scope: str | None = None,
) -> dict[str, Any]:
    """``today_data`` plus ``due_soon``: the principal's open loops due this
    week or overdue (``open_loops.principal_due_soon``), for their own
    whole-business view only: in solo, and in a team on the principal's own
    scope (Right now names what came due today). Rendered into the context,
    so the cache key moves when one is added, closed or falls due. A copy;
    anything else is returned untouched."""
    from openexecutive.briefing import narrative_cache

    if viewer_desc is not None or (mode != "solo" and scope != narrative_cache.DEFAULT_SCOPE):
        return today_data
    from openexecutive.attunement.open_loops import principal_due_soon

    return {**today_data, "due_soon": principal_due_soon()}


# How far back the header's live blocks reach: the principal's local day, or
# the last 12 hours when that is longer (so at 07:00 last night's mail is
# still "going on").
_LIVE_MIN_LOOKBACK = timedelta(hours=12)


def _live_start(now: datetime, tz: tzinfo) -> datetime:
    """Where Right now's live window starts: local midnight, or
    ``_LIVE_MIN_LOOKBACK`` before the current hour when that is earlier."""
    hour = now.astimezone(tz).replace(minute=0, second=0, microsecond=0)
    return min(hour.replace(hour=0), hour - _LIVE_MIN_LOOKBACK)


def _header_live(include_private: bool, now: datetime | None = None) -> tuple[Any, str, str]:
    """``(signals, window words, NOW label)`` for a whole-company header.

    The window start and the NOW line are keyed to the current local HOUR,
    so the rendered context (and the cache key over it) moves at most once
    an hour on time alone, plus whenever something new lands. The calendar
    is placed at the real time (a meeting that ended at 10:15 is gone at
    10:40), which moves the key only when a meeting starts or ends. The calendar is the cached
    read (``live_signals.refresh_calendar``, refreshed by the scheduler);
    this never calls out.
    """
    from openexecutive.briefing.live_signals import gather_live_signals
    from openexecutive.memory.workspace_settings import get_user_timezone

    now = now or datetime.now(UTC)
    tz = get_user_timezone()
    hour = now.astimezone(tz).replace(minute=0, second=0, microsecond=0)
    start = _live_start(now, tz)
    window = "today so far" if start == hour.replace(hour=0) else f"since {start:%a %H:%M}"
    now_label = f"{hour:%A %d %B}, between {hour:%H}:00 and {(hour + timedelta(hours=1)):%H}:00 local time"
    signals = gather_live_signals(
        start.astimezone(UTC), now=now, include_private=include_private,
    )
    return signals, window, now_label


# `_narrative_context(reader=…)` left out: look the reader up there.
_LOOKUP = object()


def _narrative_context(
    today_data: dict[str, Any],
    viewer: PersonBriefItem | None,
    viewer_desc: dict[str, str] | None,
    mode: str = "team",
    scope: str | None = None,
    reader: Reader | None | object = _LOOKUP,
    sources_out: dict[str, dict[str, Any]] | None = None,
    alerts_out: dict[str, int] | None = None,
) -> tuple[str, list[dict[str, Any]] | None]:
    """``(context, activity)`` — the exact user turn the model would receive.

    ``reader`` is who the header is written for (``_narrative_reader``); the
    regeneration resolves it once and hands the same one to the post-check.
    ``sources_out``, when given, is filled with Right now's tag → item map
    (``HeaderContext.sources``), so a point can be opened from Home.

    The single source both the cache key and the model call come from, so the
    key can never be computed over something the model did not see.

    The whole-company scopes (``principal`` / ``company``) get Right now's
    context (`_header_context`, ``briefing.header_context``): what moved
    today, tagged, with the live blocks (`_header_live`) private only in the
    principal's own scope. A teammate's header keeps the older render.

    On a quiet board it returns a fixed context (`narrative_cache.
    QUIET_CONTEXT`, or `NOTHING_MOVED_CONTEXT` for the header when items are
    open but none moved today) and no activity: the narrative is a fixed
    line there, so the key must not depend on anything volatile.
    """
    from openexecutive.briefing import narrative_cache
    from openexecutive.briefing.narrative import render_briefing_context

    today_data = _with_due_soon(today_data, mode, viewer_desc, scope)
    resolved = _narrative_reader(scope, viewer) if reader is _LOOKUP else reader
    if viewer_desc is None:
        return _header_context(today_data, viewer, mode, scope, resolved, sources_out, alerts_out)  # type: ignore[arg-type]
    if _nothing_needs_attention(today_data, mode):
        return narrative_cache.QUIET_CONTEXT, None
    activity = _narrative_activity(viewer, viewer_desc)
    if viewer is not None and _demo_caller(viewer.id, principal=False):
        # Never a row naming another demo person, as on their activity rail.
        others = _other_demo_names(viewer.id)
        activity = [] if others is None else [a for a in activity if not _names_any(a, others)]
    # A demo person's header is written from what the company knows, not who
    # said it (people.demo; memory.facts attributed=False). Inside the
    # context, so the cache key differs from a teammate's.
    unattributed: str | None = None
    if viewer is not None and _demo_caller(viewer.id, principal=False):
        from openexecutive.memory.facts import render_facts_for_prompt

        unattributed = render_facts_for_prompt(attributed=False)
    context = render_briefing_context(
        period_label=narrative_cache.local_today(),
        today_data=today_data,
        activity=activity,
        mode=mode,
        brief_requests=False,
        reader=resolved,  # type: ignore[arg-type]
        standing_facts=unattributed,
    )
    return context, activity


def _header_context(
    today_data: dict[str, Any],
    viewer: PersonBriefItem | None,
    mode: str,
    scope: str | None,
    reader: Reader | None,
    sources_out: dict[str, dict[str, Any]] | None = None,
    alerts_out: dict[str, int] | None = None,
) -> tuple[str, list[dict[str, Any]] | None]:
    """Right now's context for a whole-company scope
    (``briefing.header_context``). With nothing moved today it is one of the
    two fixed contexts (``QUIET_CONTEXT``: nothing open either;
    ``NOTHING_MOVED_CONTEXT``: open items, none of them new), so the header
    is a fixed line and no model call happens. A calendar alone does not
    count as moved, on purpose: Right now lists the meetings still ahead
    (``calendar_next``) under that line, so a meetings-only day costs no
    model call."""
    from openexecutive.briefing import brief_requests, narrative_cache
    from openexecutive.briefing.header_context import HeaderContext, render_header_context
    from openexecutive.memory.facts import render_facts_for_prompt
    from openexecutive.memory.workspace_settings import get_user_timezone

    own = scope == narrative_cache.DEFAULT_SCOPE
    live, _window, now_label = _header_live(include_private=own)
    tz: tzinfo
    try:
        tz = get_user_timezone()
    except Exception:
        logger.exception("today: reading the user's time zone failed; Right now uses UTC")
        tz = UTC
    # What the Executive said in a chat it would do and couldn't: news on
    # the day it was saved, an open item after that.
    raise_lines: list[str] = []
    raise_older: list[str] = []
    leave_out = ""
    dismissed: list[Any] = []
    if own:
        from openexecutive.briefing import right_now

        raise_lines, raise_older, leave_out = brief_requests.raise_split(tz)
        # What they cleared from Right now today stays out of the next one.
        dismissed = right_now.dismissed(narrative_cache.DEFAULT_SCOPE, narrative_cache.local_today())
    standing_facts = render_facts_for_prompt()

    def render(activity: list[dict[str, Any]]) -> HeaderContext:
        return render_header_context(
            period_label=narrative_cache.local_today(),
            today_data=today_data,
            live=live,
            activity=activity,
            mode=mode,
            now_label=now_label,
            tz=tz,
            standing_facts=standing_facts,
            raise_lines=raise_lines,
            raise_older=raise_older,
            leave_out_block=leave_out,
            reader=reader,
            dismissed=dismissed,
        )

    # Rendered first without the rail: on a board with nothing open and
    # nothing moved, the answer is the fixed quiet line and the rail (a
    # seven-source SQL union) is never built. Work finished today alone does
    # not make a header there.
    ctx = render([])
    open_items = (
        not _nothing_needs_attention(today_data, mode)
        or bool(today_data.get("due_soon"))
        or bool(today_data.get("in_flight"))
    )
    if not ctx.moved and not open_items:
        return narrative_cache.QUIET_CONTEXT, None
    activity = _narrative_activity(viewer, None, whole=own)
    ctx = render(activity)
    if not ctx.moved:
        return narrative_cache.NOTHING_MOVED_CONTEXT, None
    if sources_out is not None:
        sources_out.update(ctx.sources)
    if alerts_out is not None:
        alerts_out.update(ctx.alerts)
    return ctx.text, activity


def _narrative_reader(scope: str | None, viewer: PersonBriefItem | None) -> Reader | None:
    """Who a scope's header is written for: the teammate on their own scope,
    else the principal. The whole-company scope (no signed-in caller) uses
    the same prompt as the principal's, which narrates the principal's day,
    so it is written to them too, from the shared rows only."""
    from openexecutive.briefing.reader import person_reader, principal_reader

    if viewer is not None and scope is not None and scope.startswith("person:"):
        # A demo person reads the principal by role (people.demo), so the
        # model is never handed the name to write.
        return person_reader(viewer.id, demo=_demo_caller(viewer.id, principal=False))
    return principal_reader()


# One regeneration per scope at a time. Every stale view schedules one, and
# the scheduler's tick does too, so without this a busy page stacks model
# calls that all write the same row. A trigger that finds one running is not
# dropped: it marks the scope pending, and the running one goes round once
# more when it ends (it built its context before that trigger's news landed).
_regen_locks: dict[str, asyncio.Lock] = {}
_regen_pending: set[str] = set()

# After a regeneration fails (model error, 25 s timeout, empty text) nothing
# is cached, so every view would report the header stale and spend another
# model call. For this long after a failure no view or tick starts one, and
# the page is told nothing is coming, so it drops its "Catching up…" line.
_REGEN_FAILURE_BACKOFF = timedelta(minutes=5)
_regen_failed_at: dict[str, datetime] = {}
# Scope → the step a running rewrite is on (``NarrativeProgress.step``).
_regen_step: dict[str, str] = {}


def _in_failure_backoff(scope: str, now: datetime | None = None) -> bool:
    failed = _regen_failed_at.get(scope)
    return failed is not None and (now or datetime.now(UTC)) - failed < _REGEN_FAILURE_BACKOFF


def _regen_lock(scope: str) -> asyncio.Lock:
    lock = _regen_locks.get(scope)
    if lock is None:
        lock = _regen_locks[scope] = asyncio.Lock()
    return lock


# A stale header older than this is not served: the rewrite runs at least
# hourly (the NOW line moves the key), so one this old means it has been
# failing, and its "next meeting" or "due in an hour" no longer holds.
_STALE_HEADER_MAX_AGE = timedelta(hours=2)


def _header_outdated(written: datetime, now: datetime, *, quotes_calendar: bool) -> bool:
    """Whether a header written at ``written`` can no longer be shown as now:
    it is over ``_STALE_HEADER_MAX_AGE`` old, or (``quotes_calendar``: the
    principal's own header) a meeting on today's cached calendar started or
    ended since it was written, so it may call that meeting next or say there
    is time to prepare. Only asked of a stale header, whose rewrite is
    already scheduled. Never raises."""
    if now - written > _STALE_HEADER_MAX_AGE:
        return True
    if not quotes_calendar:
        return False
    from openexecutive.briefing.live_signals import cached_calendar
    from openexecutive.memory.workspace_settings import get_user_timezone

    try:
        events = cached_calendar(now, get_user_timezone()) or []
        return any(
            edge is not None and written < edge <= now
            for e in events
            if not e.all_day
            for edge in (e.start, e.end)
        )
    except Exception:
        logger.exception("today: checking the header against the calendar failed")
        return False


def _attach_narrative(
    response: TodayResponse,
    *,
    caller_person_id: int | None,
    background_tasks: BackgroundTasks | None,
) -> None:
    """Serve the viewer's cached narrative onto `response`, scheduling a
    background regeneration when it's missing/stale. `background_tasks=None`
    (the deprecated alias) serves cache-only without scheduling regen.

    Sets ``narrative_generated_at`` and ``narrative_stale`` so the page can
    say how old the text is and re-poll until the regeneration lands. A row
    written on an earlier local day is never served as today's: the page
    shows nothing until today's is written (a few seconds) rather than
    yesterday's read as if it were current, and the same goes for a stale
    one a meeting has started or ended since, or that is hours old
    (``_header_outdated``): it may still call a finished call next."""
    from openexecutive.briefing import narrative_cache
    from openexecutive.memory.workspace_settings import get_workspace

    scope, today_data, desc, viewer = _narrative_inputs(response, caller_person_id)
    if scope == narrative_cache.COMPANY_SCOPE:
        _attach_company_line(response)
        return
    try:
        mode = get_workspace().mode
        context, _activity = _narrative_context(today_data, viewer, desc, mode, scope)
        nhash = narrative_cache.build_narrative_input_hash(context, scope=scope, mode=mode)
        cached = narrative_cache.get(scope)
        is_stale = cached is None or cached.input_hash != nhash
        age_s: int | None = None
        if cached is not None:
            written = _parse_aware(cached.generated_at)
            if (
                written is not None
                and narrative_cache.local_today(written) == narrative_cache.local_today()
                and not (is_stale and _header_outdated(
                    written, datetime.now(UTC),
                    quotes_calendar=scope == narrative_cache.DEFAULT_SCOPE,
                ))
            ):
                response.narrative = cached.narrative_text
                response.narrative_generated_at = cached.generated_at
                if not is_stale:
                    response.narrative_checked_at = narrative_cache.utc_now_iso()
                age_s = int((datetime.now(UTC) - written).total_seconds())
                _attach_right_now(response, scope, cached.narrative_text, cached.generated_at)
        scheduled = is_stale and background_tasks is not None and not _in_failure_backoff(scope)
        if scheduled:
            assert background_tasks is not None
            background_tasks.add_task(_regen_briefing_narrative, caller_person_id, scope)
        response.narrative_stale = scheduled
        if scheduled:
            response.narrative_progress = _narrative_progress(scope, cached)
        logger.info(
            "today: narrative served scope=%s age_s=%s stale=%s regen_scheduled=%s",
            scope, age_s, is_stale, scheduled,
        )
    except Exception:
        logger.exception("today: briefing narrative attach failed (scope=%s)", scope)


def _attach_company_line(response: TodayResponse) -> None:
    """The header for the shared ``company`` scope: a caller who resolves to
    no one on the roster (a signed-in email on no People entry, a service
    call) or to a suspended or archived entry. Always the fixed quiet line:
    no model call, and no ``company`` row is read or written."""
    from openexecutive.briefing import right_now
    from openexecutive.briefing.narrative import QUIET_PRINCIPAL

    parts = right_now.split_narrative(QUIET_PRINCIPAL)
    response.narrative = QUIET_PRINCIPAL
    response.narrative_lead = parts.lead
    response.narrative_points = []
    response.narrative_move = parts.move
    response.narrative_generated_at = None
    response.narrative_stale = False
    response.narrative_progress = None


def _narrative_progress(scope: str, cached: Any, now: datetime | None = None) -> NarrativeProgress:
    """Where the rewrite of ``scope``'s header is (``reading`` until it
    starts), and for the principal how many emails came to their own inbox
    since ``cached`` was written. Never raises."""
    from openexecutive.briefing import narrative_cache

    step = _regen_step.get(scope)
    progress = NarrativeProgress(step="writing" if step == "writing" else "checking" if step == "checking" else "reading")
    written = _parse_aware(cached.generated_at) if cached is not None else None
    if written is None or narrative_cache.local_today(written) != narrative_cache.local_today():
        return progress
    progress.since = cached.generated_at
    if scope != narrative_cache.DEFAULT_SCOPE:
        return progress
    try:
        from openexecutive.briefing.live_signals import own_inbox
        from openexecutive.memory.workspace_settings import get_user_timezone

        mail = own_inbox(written, get_user_timezone(), now or datetime.now(UTC))
        progress.new_mail = mail.total  # from people they deal with, not yet answered
    except Exception:
        logger.exception("today: counting new mail for Right now failed")
    return progress


def _attach_right_now(response: TodayResponse, scope: str, text: str, written_at: str) -> None:
    """Split the served narrative for Home's Right now card. A point with no
    recorded time (a header written before times were kept) takes the
    header's own time."""
    from openexecutive.briefing import narrative_cache, right_now

    parts = right_now.split_narrative(text)
    day = narrative_cache.local_today()
    times = right_now.point_times(scope, day)
    sources = right_now.point_sources(scope, day)
    # Dismissed today: gone until the day ends, however the header words it.
    gone = right_now.dismissed(scope, day)
    response.narrative_lead = parts.lead
    response.narrative_move = parts.move
    response.narrative_points = [
        NarrativePoint(
            text=p,
            since=times.get(right_now.point_key(p), written_at),
            source=_point_source(sources.get(right_now.point_key(p))),
        )
        for p in parts.points
        if not right_now.is_dismissed(p, sources.get(right_now.point_key(p)), gone)
    ]
    # Only a rostered reader's own scope has a last look (see /today/seen).
    if scope != narrative_cache.COMPANY_SCOPE:
        response.narrative_seen_at = right_now.seen_at(scope)
    if scope == narrative_cache.DEFAULT_SCOPE:
        _attach_inbox_also(response)


def _attach_inbox_also(response: TodayResponse, now: datetime | None = None) -> None:
    """The principal's "Also in" line: today's mail to their own inbox from
    people they don't deal with. Never raises."""
    from openexecutive.briefing.live_signals import own_inbox
    from openexecutive.memory.workspace_settings import get_user_timezone

    now = now or datetime.now(UTC)
    try:
        tz = get_user_timezone()
        mail = own_inbox(_live_start(now, tz).astimezone(UTC), tz, now)
    except Exception:
        logger.exception("today: reading the own inbox for Right now failed")
        return
    response.inbox_also = list(mail.others)
    response.inbox_also_total = mail.others_total


async def _regen_briefing_narrative(
    caller_person_id: int | None, expected_scope: str
) -> None:
    """Regenerate and cache the viewer's briefing narrative off the hot path.

    Runs as a FastAPI background task after the response is sent, and from
    the scheduler's tick (`refresh_principal_narrative`). Rebuilds the
    snapshot — with the principal's private rows only for their own scope —
    derives the viewer's scope / scoped slice / perspective, synthesizes via
    the shared synthesizer, and caches under the viewer's scope. Guarded so a
    slow/failed model call can never surface to the user, and serialized per
    scope so concurrent triggers do not stack model calls: a trigger that
    finds one running skips (the running one writes the fresh state).

    `expected_scope` is the scope resolved on the hot path; if the viewer's
    scope changed in between (e.g. the person was deleted, collapsing them to
    the company scope) we skip the write rather than churn / overwrite a
    different scope's cache entry.
    """
    from openexecutive.briefing import narrative_cache

    # The shared company scope is always the fixed quiet line
    # (`_attach_company_line`): never a model call, never a cached row.
    if expected_scope == narrative_cache.COMPANY_SCOPE or _in_failure_backoff(expected_scope):
        return
    lock = _regen_lock(expected_scope)
    if lock.locked():
        _regen_pending.add(expected_scope)
        logger.info(
            "today: narrative regen already running scope=%s — queued one more pass",
            expected_scope,
        )
        return
    async with lock:
        try:
            # At most one extra pass: a trigger that arrived mid-run may carry
            # news the running pass never saw. The pass is cheap when nothing
            # moved (it returns before the model call when the key matches).
            for _ in range(2):
                _regen_pending.discard(expected_scope)
                _regen_step[expected_scope] = "reading"
                ok = await _regen_briefing_narrative_locked(caller_person_id, expected_scope)
                if not ok:
                    _regen_failed_at[expected_scope] = datetime.now(UTC)
                    _regen_pending.discard(expected_scope)
                    return
                _regen_failed_at.pop(expected_scope, None)
                if expected_scope not in _regen_pending:
                    return
        finally:
            _regen_step.pop(expected_scope, None)


async def _regen_briefing_narrative_locked(
    caller_person_id: int | None, expected_scope: str
) -> bool:
    """One pass. False only when the model could not write a header (an
    error, a timeout, empty text) — the caller backs off; a skipped write or
    an unchanged key is not a failure."""
    import time

    from openexecutive.briefing import narrative_cache
    from openexecutive.briefing.header_context import keep_cited_points, tags_in
    from openexecutive.briefing.narrative import (
        NOTHING_NEW,
        QUIET_PRINCIPAL,
        QUIET_VIEWER,
        REWRITE_TIMEOUT_S,
        synthesize_briefing_narrative,
    )
    from openexecutive.memory.workspace_settings import get_workspace

    started = time.monotonic()
    # The new points that need the principal, by key (right_now_ping).
    important: set[str] = set()
    # The points about an alert that came in while paused (never pinged).
    held: set[str] = set()
    # Tag → item for the lines Home can open, and point key → item.
    sources: dict[str, dict[str, Any]] = {}
    pointed: dict[str, dict[str, Any]] = {}
    # Tag → alert id for every line about an alert (the ping's pause check).
    alert_tags: dict[str, int] = {}

    def prepare() -> tuple[Any, ...] | None:
        # The SQLite reads behind the context: seconds on a slow disk, so run
        # in a thread rather than on the event loop (GET /today, above).
        mode = get_workspace().mode
        own = expected_scope == narrative_cache.DEFAULT_SCOPE
        audience = None if own else (
            _audience_for(caller_person_id) or ActivityAudience(person_id=None, demo=True)
        )
        snapshot = _build_today(include_private=own, in_flight_for=audience)
        # Their Home keeps only their cards (`_cards_for_caller`).
        _cards_for_caller(snapshot, caller_person_id, principal=own)
        if audience is not None and audience.demo:
            # Their Home carries no departments (`_departments_for_members`).
            snapshot.departments = []
        scope, today_data, viewer_desc, viewer = _narrative_inputs(
            snapshot, caller_person_id
        )
        if scope != expected_scope or scope == narrative_cache.COMPANY_SCOPE:
            logger.info(
                "today: narrative scope changed (%s → %s) between serve and "
                "regen; skipping write", expected_scope, scope,
            )
            return None
        reader = _narrative_reader(scope, viewer)
        context, activity = _narrative_context(
            today_data, viewer, viewer_desc, mode, scope, reader=reader, sources_out=sources,
            alerts_out=alert_tags,
        )
        input_hash = narrative_cache.build_narrative_input_hash(context, scope=scope, mode=mode)
        cached = narrative_cache.get(scope)
        if cached is not None and cached.input_hash == input_hash:
            return None  # another trigger already wrote this exact state
        return mode, scope, today_data, viewer_desc, reader, context, activity, input_hash, cached

    try:
        prepared = await asyncio.to_thread(prepare)
        if prepared is None:
            return True
        mode, scope, today_data, viewer_desc, reader, context, activity, input_hash, cached = prepared
        if context == narrative_cache.QUIET_CONTEXT:
            # Nothing awaits a decision — skip the model call entirely and
            # write the fixed quiet line. Still cached (below) so the hot path
            # sees a fresh hash instead of re-scheduling this task forever.
            text = QUIET_VIEWER if viewer_desc is not None else QUIET_PRINCIPAL
        elif context == narrative_cache.NOTHING_MOVED_CONTEXT:
            # Open items, none new today: Needs you below is the whole story.
            text = NOTHING_NEW
        else:
            _regen_step[expected_scope] = "writing"
            text = await asyncio.wait_for(
                synthesize_briefing_narrative(
                    today_data=today_data, activity=activity or [],
                    period_label=narrative_cache.local_today(),
                    viewer=viewer_desc,
                    # Hand the model the very string that was hashed.
                    rendered_context=context,
                    mode=mode,
                    reader=reader,
                    # The principal's own header only, never the company one.
                    owner_lessons=expected_scope == narrative_cache.DEFAULT_SCOPE,
                ),
                # 25 s for the draft, plus the rewrite's own budget.
                timeout=25.0 + REWRITE_TIMEOUT_S,
            )
            _regen_step[expected_scope] = "checking"
            if viewer_desc is None and text:
                from openexecutive.briefing.header_context import point_sources
                from openexecutive.briefing.right_now import point_key as key_of

                pointed = {key_of(p): src for p, src in point_sources(text, sources)}
                if scope == narrative_cache.DEFAULT_SCOPE:
                    from openexecutive.briefing.header_context import (
                        needs_you_tags,
                        point_citations,
                    )
                    from openexecutive.briefing.right_now import point_key

                    needs_you = needs_you_tags(context)
                    important = {point_key(p) for p, cited in point_citations(text) if cited & needs_you}
                    held = await asyncio.to_thread(_cites_paused_alert, text, alert_tags)
                # Right now: a point must cite a line of what moved today.
                # A draft with nothing left is still cached (as the fixed
                # line), or every view would pay for the same draft again.
                text = keep_cited_points(text, tags_in(context)) or NOTHING_NEW
    except Exception:
        logger.exception("today: briefing narrative regen failed (scope=%s)", expected_scope)
        return False

    if not text:
        logger.warning("today: narrative regen returned no text (scope=%s) — not cached", scope)
        return False
    written_at = narrative_cache.utc_now_iso()
    await asyncio.to_thread(narrative_cache.put, narrative_cache.BriefingNarrative(
        scope=scope,
        input_hash=input_hash,
        narrative_text=text,
        generated_at=written_at,
    ))
    from openexecutive.briefing import right_now

    recorded = right_now.record_points(scope, text, written_at, pointed)
    right_now.record_sources(scope, written_at, pointed)
    if scope == narrative_cache.DEFAULT_SCOPE and recorded.new:
        from openexecutive.briefing.right_now_ping import maybe_ping

        # Home shows these points; the ping, a message, never names an alert
        # that came in while paused (``_cites_paused_alert``).
        new_points = [p for p in recorded.new if right_now.point_key(p) not in held]
        ping = await maybe_ping(new_points, important, earlier_today=_written_earlier_today(cached))
        logger.info("today: right now ping %s", ping.status)
    logger.info(
        "today: narrative regenerated scope=%s ms=%d quiet=%s context_chars=%d",
        scope, int((time.monotonic() - started) * 1000),
        context in (narrative_cache.QUIET_CONTEXT, narrative_cache.NOTHING_MOVED_CONTEXT), len(context),
    )
    return True


def _written_earlier_today(cached: Any) -> bool:
    """Whether the header being replaced was written today, the quiet line
    included: the first header of the day is the morning's, which the brief
    covers, so it pings nobody."""
    from openexecutive.briefing import narrative_cache

    written = _parse_aware(cached.generated_at) if cached is not None else None
    return written is not None and narrative_cache.local_today(written) == narrative_cache.local_today()


async def refresh_principal_narrative() -> bool:
    """Bring the principal's header up to date without anyone opening the page.

    Called from the scheduler's tick: refreshes the calendar read the header
    quotes and the principal's unanswered sent mail (``briefing.waiting_on``), and settles the chat drafts it counts, then regenerates the principal's narrative only when its key
    moved (new mail, something stuck, a proposal, the hour). True when a
    regeneration ran. Never raises.
    """
    from openexecutive.briefing import narrative_cache, waiting_on
    from openexecutive.briefing.live_signals import refresh_calendar, settle_principal_drafts
    from openexecutive.memory.workspace_settings import get_workspace
    from openexecutive.people.store import find_principal_person

    try:
        principal = find_principal_person()
        if principal is None or principal.id is None:
            return False
        # Independent reads, so a slow mailbox delays none of the others.
        await asyncio.gather(refresh_calendar(), waiting_on.refresh(), settle_principal_drafts())
        mode = get_workspace().mode
        snapshot = _build_today(include_private=True)
        scope, today_data, desc, viewer = _narrative_inputs(snapshot, principal.id)
        if scope != narrative_cache.DEFAULT_SCOPE:
            return False
        context, _activity = _narrative_context(today_data, viewer, desc, mode, scope)
        nhash = narrative_cache.build_narrative_input_hash(context, scope=scope, mode=mode)
        cached = narrative_cache.get(scope)
        if (cached is not None and cached.input_hash == nhash) or _in_failure_backoff(scope):
            return False
        await _regen_briefing_narrative(principal.id, scope)
        return True
    except Exception:
        logger.exception("today: principal narrative refresh failed")
        return False


# How often the principal opening the page settles their chat drafts (and
# rewrites the header when that moved it). The scheduler's own pass runs only
# every BRIEFING_NARRATIVE_REFRESH_MINUTES in daytime, and not at all when
# they turned that background job off; without this a draft they sent from
# their mailbox kept being called unsent on the page in between.
_VIEW_SETTLE_EVERY = timedelta(minutes=2)
_view_settled_at: datetime | None = None


def _maybe_settle_on_view(background_tasks: BackgroundTasks, now: datetime | None = None) -> bool:
    """Queue ``refresh_principal_narrative`` after the response, at most once
    per ``_VIEW_SETTLE_EVERY``. True when queued."""
    global _view_settled_at
    now = now or datetime.now(UTC)
    if _view_settled_at is not None and now - _view_settled_at < _VIEW_SETTLE_EVERY:
        return False
    _view_settled_at = now
    background_tasks.add_task(refresh_principal_narrative)
    return True


def _is_principal(caller_person_id: int | None) -> bool:
    """Whether the resolved caller is the principal. Fails closed."""
    from openexecutive.people.store import is_principal_or_self

    try:
        return is_principal_or_self(caller_person_id, None)
    except Exception:
        logger.exception("today: principal check failed — private alerts stay hidden")
        return False


@router.get("/today", response_model=TodayResponse, tags=["today"])
async def get_today(
    request: Request, background_tasks: BackgroundTasks, tz: TzQuery = None,
) -> TodayResponse:
    from openexecutive.api.routes.chat import _resolve_caller_person_id

    caller = _resolve_caller_person_id(request)
    fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
    if caller is not None and (not fetch_site or fetch_site in _own_page_fetch_sites()):
        # Party links: the person's own list, read as them after Home answers
        # (people.party_links; at most once a day, never waiting). Never for
        # another site's page, whose request would spend their day's read.
        from openexecutive.api import caller as api_caller
        from openexecutive.people import party_links

        background_tasks.add_task(party_links.refresh_after_home, caller, api_caller.caller(request))
    # Every read below is SQLite on the request path, seconds of it on a slow
    # disk (Nov 3, 2026: WSL on /mnt/c). On the event loop that stalled every
    # other request, so an ERPNext panel question signed for 60 s was read
    # after its assertion had expired. A worker thread keeps the loop free.
    return await asyncio.to_thread(_today_for, caller, _queue_for(request, background_tasks), tz, request)


class _NoQueue(BackgroundTasks):
    """Background tasks that are dropped: what a cross-site GET of /today
    gets, so a page elsewhere carrying the person's cookie can't make it
    read their calendar or rewrite a header."""

    def add_task(self, func: Any, *args: Any, **kwargs: Any) -> None:
        return None


def _own_page_fetch_sites() -> frozenset[str]:
    """The ``sec-fetch-site`` values a page of this app sends
    (``api.main._OWN_PAGE_FETCH_SITES``)."""
    from openexecutive.api.main import _OWN_PAGE_FETCH_SITES

    return _OWN_PAGE_FETCH_SITES


def _queue_for(request: Request, background_tasks: BackgroundTasks) -> BackgroundTasks:
    """Where GET /today's work after the response goes: ``background_tasks``
    for this app's own pages (no ``sec-fetch-site``, or one in
    ``_own_page_fetch_sites``) and for the desk's verified host origin,
    whose Home reads /today; anything else (a cross-site no-cors GET with
    the person's cookie) is still answered, but queues nothing: no calendar
    read for the meetings list, no narrative rewrite, no insight notes."""
    from openexecutive.api import caller as api_caller

    site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if not site or site in _own_page_fetch_sites() or api_caller.from_host(request):
        return background_tasks
    return _NoQueue()


def _today_for(
    caller: int | None, background_tasks: BackgroundTasks, tz: TzQuery, request: Request
) -> TodayResponse:
    """GET /today's work for ``caller``, synchronous (run in a thread)."""
    from openexecutive.orchestrator.artifact_records import viewer_for_person

    stale: list[StaleInsight] = []
    principal = _is_principal(caller)
    response = _build_today(
        stale_out=stale,
        include_private=principal,
        viewer=viewer_for_person(caller),
        in_flight_for=_audience_for(caller),
    )
    response.caller_person_id = caller
    _cards_for_caller(response, caller, principal=principal or _runs_as_principal(request))
    _departments_for_members(response, request, principal=principal)
    no_one = _empty_for_no_one(response, request, caller, principal=principal)
    if stale:
        background_tasks.add_task(_regen_stale_insights, stale)
    _attach_narrative(
        response,
        caller_person_id=response.caller_person_id,
        background_tasks=background_tasks,
    )
    if principal:
        _maybe_settle_on_view(background_tasks)
        response.held_back = _held_back(datetime.now(UTC))
        response.first_week_card = _first_week_card()
        response.first_week = response.first_week_card is not None
        response.morning_brief = _morning_brief_today()
        response.calendar_next = _calendar_next(datetime.now(UTC))
        response.right_now = _right_now_rows()
        response.waiting_elsewhere = _waiting_elsewhere()
    response.done_for_you = [] if no_one else _done_for_you(request, caller, datetime.now(UTC))
    response.watching = [] if no_one else _watching(request, caller)
    waiting_promises = 0 if no_one else _attach_promises(response, caller, request)
    _attach_home_rules(
        response, caller=caller, principal=principal, now=datetime.now(UTC), tz=tz, extra_waiting=waiting_promises,
    )
    # Last, after the narrative's inputs are taken, so they never see it.
    response.meetings_to_prepare = _meetings_to_prepare(caller, request, background_tasks)
    return response


def _promise_viewer(caller: int | None, request: Request) -> Any:
    """The caller's People entry when Home shows them their own promises
    (the request verified as them, ``promises.home_viewer``), else None.
    Never raises."""
    from openexecutive.api import caller as api_caller
    from openexecutive.api.routes.promises import home_viewer
    from openexecutive.people.store import get_person

    if caller is None:
        return None
    try:
        person = get_person(caller)
        return person if home_viewer(person, api_caller.caller(request)) else None
    except Exception:
        logger.warning("today: reading the caller for promises failed", exc_info=True)
        return None


def promise_items(view: Any) -> list[PromiseItem]:
    """Home's promise rows from an ``erpnext_promises.HomeView``."""
    items = []
    for promise, state in view.shown:
        pay = promise.doctype == "Sales Invoice"
        items.append(PromiseItem(
            id=promise.id, state=state, kind="pay" if pay else "deliver", party=promise.party,
            doctype=promise.doctype, name=promise.name,
            amount=promise.amount if pay else None,
            currency=(promise.currency or None) if pay else None,
            lines=None if pay else len(promise.lines),
            by=promise.by,
            outstanding=promise.outstanding_checked if pay else None,
            checked_at=promise.checked_at, note=promise.note or None,
            href=f"/promises?id={promise.id}",
        ))
    return items


def _attach_promises(response: TodayResponse, caller: int | None, request: Request) -> int:
    """The caller's own promises on Home: read only, this app's own rows.
    How many wait on them (missed and due), for Needs you."""
    from openexecutive.integrations import erpnext_promises as store

    person = _promise_viewer(caller, request)
    if person is None:
        return 0
    try:
        view = store.home(person.id, store.email_of(person))
        items = promise_items(view)
    except Exception:
        # One row that doesn't fit is an empty block, never a broken Home.
        logger.warning("today: reading the caller's promises failed", exc_info=True)
        return 0
    response.promises = items
    response.promises_total = view.total
    return view.needs_you


def _promise_done_rows(caller: int | None, request: Request, since: datetime) -> list[DoneRow]:
    """The caller's own promises a check or their expiry closed since
    ``since``: what became of each, in this code's words, naming no party."""
    from openexecutive.integrations import erpnext_promises as store

    person = _promise_viewer(caller, request)
    if person is None:
        return []
    try:
        closed = store.closed_since(person.id, store.email_of(person), since)
    except Exception:
        logger.warning("today: reading the caller's closed promises failed", exc_info=True)
        return []
    return [
        DoneRow(
            key=f"promise:{p.id}", kind="promise", title=store.closed_title(p),
            detail=f"Promise on {p.name}", at=p.closed_at or "",
        )
        for p in closed
    ]


def _departments_for_members(response: TodayResponse, request: Request, *, principal: bool) -> None:
    """The departments (titles, goal counts, the off-track and at-risk goals
    with their owners) are read by the principal and the active team, as on
    GET /departments and /goals (api.principal_gate.caller_is_member); anyone
    else's Home carries none, nor does the header written for them."""
    from openexecutive.api.principal_gate import caller_is_member

    if not principal and not caller_is_member(request):
        response.departments = []


def _empty_for_no_one(response: TodayResponse, request: Request, caller: int | None, *, principal: bool) -> bool:
    """A caller who resolves to no one on the roster (a signed-in email on no
    People entry, a service call, a suspended or archived entry, a roster
    that can't be read) gets an empty Home: no cards, no people, no
    departments, nothing in flight or waited on, nothing handled overnight;
    the header is the shared fixed line (`_attach_company_line`). Local login
    and an open-mode call that names no one count as the principal, as
    api.principal_gate.principal_only decides it."""
    from openexecutive.api.principal_gate import caller_is_the_principal

    if caller is not None or principal or caller_is_the_principal(request):
        return False
    response.proposals = []
    response.people = []
    response.departments = []
    response.in_flight = []
    response.awaiting = []
    response.handled_overnight = []
    response.practice_clients = []
    response.done_for_you = []
    return True


def _card_for_caller(
    routed_to: int | None, decision_instance_id: int | None, caller: int | None,
    instances: dict[int, Any], *, named: bool = False,
) -> bool:
    """Whether a card belongs on a non-principal's Home: a card whose private
    alert names them (``named``, `alerts.models.named_for`: an ERPNext credit
    hold for the people oe_connector checked), though it is routed to the
    principal; a card backed by a decision only when it is for them
    (`decisions.card_is_for`: its approver, the person it was routed to, or
    the owner of the conversation it came from), the rule GET /decisions/{id}
    applies; any other card when it is routed to them or to no one (the
    shared board). Fails closed."""
    if named and caller is not None:
        return True
    if decision_instance_id is not None:
        from openexecutive.api.routes.decisions import card_is_for

        instance = instances.get(decision_instance_id)
        return instance is not None and card_is_for(instance, caller)
    return routed_to is None or (caller is not None and routed_to == caller)


def _decision_instances(ids: list[int]) -> dict[int, Any]:
    from openexecutive.memory.decision_ledger import get_decision_instances

    if not ids:
        return {}
    try:
        return dict(get_decision_instances(ids))
    except Exception:
        logger.warning("today: reading the cards' decisions failed — they stay hidden", exc_info=True)
        return {}


def _runs_as_principal(request: Request) -> bool:
    """Whether the request runs as the principal with no roster read (local
    login, an open-mode call that names no one), as principal_only decides."""
    from openexecutive.api.principal_gate import caller_is_the_principal

    return caller_is_the_principal(request)


def _cards_for_caller(response: TodayResponse, caller: int | None, *, principal: bool) -> None:
    """Keep on a non-principal's Home only the cards that are theirs
    (`_card_for_caller`); the principal sees every card."""
    proposals = getattr(response, "proposals", None)
    if principal or proposals is None:
        return
    ids = [p.decision_instance_id for p in proposals if p.decision_instance_id is not None]
    instances = _decision_instances(ids)
    named = _named_for_caller(proposals, caller)
    response.proposals = [
        p for p in proposals
        if _card_for_caller(
            p.routed_to_person_id, p.decision_instance_id, caller, instances, named=p.alert_id in named
        )
    ]
    handled = getattr(response, "handled_overnight", None)
    if handled:
        response.handled_overnight = _handled_for_caller(handled, caller)


def _named_for_caller(proposals: list[Any], caller: int | None) -> set[int]:
    """The ids of the cards whose alert names ``caller`` (`alerts.models.named_for`),
    read back from the store: a card's own tags only pick which to read, and the
    stored alert's source and privacy decide. Fails closed."""
    from openexecutive.alerts.models import NAMED_TAG_PREFIX, named_for
    from openexecutive.alerts.store import get_alert

    if caller is None:
        return set()
    tag = f"{NAMED_TAG_PREFIX}{caller}"
    named: set[int] = set()
    for p in proposals:
        if tag not in (getattr(p, "topic_tags", None) or []):
            continue
        try:
            alert = get_alert(p.alert_id)
        except Exception:
            logger.warning("today: reading a named card failed — it stays hidden", exc_info=True)
            continue
        if alert is not None and named_for(alert, caller):
            named.add(p.alert_id)
    return named


def _handled_for_caller(rows: list[Any], caller: int | None) -> list[Any]:
    """Handled-overnight rows a non-principal may read: only those about a
    card their own Home would keep (`_card_for_caller`). A row about no card
    (a watch the review added or stopped) is the company's monitoring, the
    principal's to read. Fails closed."""
    from openexecutive.alerts.models import named_for
    from openexecutive.alerts.store import get_alert

    if caller is None:
        return []
    kept: list[Any] = []
    for row in rows:
        alert_id = getattr(row, "alert_id", None)
        if alert_id is None:
            continue
        try:
            alert = get_alert(alert_id)
        except Exception:
            logger.warning("today: reading a handled card failed — the row stays hidden", exc_info=True)
            continue
        if alert is None:
            continue
        instance_id = _parse_decision_instance_id(alert.topic_tags or [])
        instances = _decision_instances([instance_id] if instance_id is not None else [])
        if _card_for_caller(
            alert.routed_to_person_id, instance_id, caller, instances, named=named_for(alert, caller)
        ):
            kept.append(row)
    return kept


def home_for_person(caller: int | None, *, principal: bool) -> TodayResponse:
    """GET /today's Home for an already resolved caller, with no request in
    hand (the MCP ``oe://today/briefing`` resource): the same snapshot,
    in-flight scope (`_audience_for`), departments rule
    (`_departments_for_members`), empty Home for no one (`_empty_for_no_one`)
    and home rules (`_attach_home_rules`, which hides other demo people).
    ``principal`` is the caller already decided to be the principal; nobody
    else resolved (``caller`` None) gets the empty Home."""
    from openexecutive.orchestrator.artifact_records import viewer_for_person

    audience = None if principal else _audience_for(caller)
    response = _build_today(
        include_private=principal, viewer=viewer_for_person(caller), in_flight_for=audience,
    )
    response.caller_person_id = caller
    _cards_for_caller(response, caller, principal=principal)
    if not principal and (audience is None or audience.demo):
        response.departments = []
    if caller is None and not principal:
        for field in ("proposals", "people", "departments", "in_flight", "awaiting", "handled_overnight",
                      "practice_clients", "done_for_you"):
            setattr(response, field, [])
        return response
    _attach_home_rules(response, caller=caller, principal=principal, now=datetime.now(UTC))
    return response


def _meeting_item(row: Any, briefs: dict[str, str] | None = None) -> MeetingItem:
    session_id = (briefs or {}).get(row.ref)
    return MeetingItem(
        ref=row.ref, day=row.day, start=row.start, end=row.end, title=row.title,
        outside=row.outside, prepared=session_id is not None, href=f"/briefing/prepare/{row.ref}",
        brief_href=f"/chats/{session_id}" if session_id is not None else None,
    )


def _meetings_to_prepare(
    caller: int | None, request: Request, background_tasks: BackgroundTasks
) -> list[MeetingItem]:
    """The caller's meetings to prepare from what this process holds, and a
    background read queued at most every 15 minutes. Empty, and nothing
    queued, unless every check passes (``meeting_brief.home_person``). Each
    row's ``prepared`` is read from their ``meeting_briefs`` rows, read
    only."""
    from openexecutive.briefing import meeting_brief, meeting_press

    try:
        person = meeting_brief.home_person(caller, request)
        if person is None or person.id is None:
            return []
        if meeting_brief.due(person.id):
            background_tasks.add_task(meeting_brief.refresh, person.id)
        rows = meeting_brief.rows_for(person)
        briefs = meeting_press.prepared_for(person.id) if rows else {}
        return [_meeting_item(row, briefs) for row in rows]
    except Exception as exc:
        logger.warning("today: meetings to prepare failed (%s)", type(exc).__name__)
        return []


_MEETING_GONE = {"code": "gone", "message": "That meeting isn't on your calendar any more."}


@router.get("/today/meetings/{ref}", response_model=MeetingDetail, tags=["today"])
async def get_meeting_to_prepare(ref: str, request: Request) -> MeetingDetail:
    """One of the caller's meetings to prepare, read again from their own
    calendar: its time and title, and who is outside the company. Theirs
    alone: anyone else, or a meeting no longer listed, is a 404. Reads no
    ERPNext and writes nothing, but for the install's ref key: the first ref
    an install makes writes its one ``meeting_brief_key`` row, and if that
    write fails the answer is the same 404. Never from a host's page."""
    from openexecutive.api import caller as api_caller
    from openexecutive.api.routes.chat import _resolve_caller_person_id
    from openexecutive.briefing import meeting_brief

    gone = HTTPException(status_code=404, detail=_MEETING_GONE)
    if api_caller.from_host(request) or not meeting_brief.REF_RE.fullmatch(ref):
        raise gone
    caller = _resolve_caller_person_id(request)
    person = await asyncio.to_thread(meeting_brief.home_person, caller, request)
    if person is None:
        raise gone
    try:
        found = await meeting_brief.meeting(person, ref)
    except meeting_brief.CalendarUnavailable as exc:
        logger.info("today: a meeting's calendar read failed (%s)", exc)
        if str(exc) == meeting_brief.NOT_CONNECTED:
            # Their mailbox doesn't open as theirs: no list for them at all.
            raise gone from None
        raise HTTPException(
            status_code=503,
            detail={"code": "calendar_unavailable", "message": "Your calendar couldn't be read just now."},
        ) from None
    except Exception as exc:
        # The install's ref key couldn't be made or read: the type alone.
        logger.warning("today: a meeting's page failed (%s)", type(exc).__name__)
        raise gone from None
    if found is None:
        raise gone
    from openexecutive.briefing import meeting_press

    briefs: dict[str, str] = {}
    if person.id is not None:
        # The page's party search runs only for a meeting opened here today.
        await asyncio.to_thread(meeting_press.note_opened, person.id, ref)
        briefs = await asyncio.to_thread(meeting_press.prepared_for, person.id)
    return MeetingDetail(
        meeting=_meeting_item(found.meeting, briefs),
        attendees=[MeetingAttendee(name=a.name, email=a.email) for a in found.attendees],
        parties=[],
    )


async def _press_person(request: Request) -> Person:
    """The person whose meeting page this request is from, every check of
    Home's passed again (``meeting_brief.home_person``); a 404 for anyone
    else, and always from a host's page."""
    from openexecutive.api import caller as api_caller
    from openexecutive.api.routes.chat import _resolve_caller_person_id
    from openexecutive.briefing import meeting_brief

    gone = HTTPException(status_code=404, detail=_MEETING_GONE)
    if api_caller.from_host(request):
        raise gone
    person = await asyncio.to_thread(meeting_brief.home_person, _resolve_caller_person_id(request), request)
    if person is None or person.id is None:
        raise gone
    return person


def _refused(exc: Any) -> HTTPException:
    from openexecutive.prompts.connected_systems import in_product_reply

    return HTTPException(status_code=exc.status, detail={"code": exc.code, "message": in_product_reply(exc.message)})


@router.post("/today/meetings/parties", response_model=PartySearchOut, tags=["today"])
async def search_meeting_parties(body: PartySearchIn, request: Request) -> PartySearchOut:
    """The ERP's customers and suppliers whose name holds what the person
    typed, as they may read them (``find_parties``, as their own ERPNext
    user): at most 10. A POST, so the letters stay out of access logs; it
    writes nothing. 30 searches an hour per person. Theirs alone, as the
    meeting's page is: 404 for anyone else, from a host's page, and for a
    ref whose page they haven't opened (GET /today/meetings/{ref}) on the
    company's day."""
    from openexecutive.api import caller as api_caller
    from openexecutive.briefing import meeting_brief, meeting_press, party_brief

    if not meeting_brief.REF_RE.fullmatch(body.ref):
        raise HTTPException(status_code=404, detail=_MEETING_GONE)
    person = await _press_person(request)
    try:
        found, more = await meeting_press.search(
            person, api_caller.caller(request), body.ref, body.text, body.party_type,
        )
    except meeting_press.PressRefused as exc:
        raise _refused(exc) from None
    return PartySearchOut(
        parties=[
            PartyFound(party_type=p.party_type, party=p.name, title=party_brief.plain(p.title), type=party_brief.plain(p.type))
            for p in found
        ],
        truncated=more,
    )


@router.post("/today/meetings/{ref}/prepare", response_model=PreparedBriefOut, tags=["today"])
async def prepare_meeting_brief(ref: str, body: PrepareIn, request: Request) -> PreparedBriefOut:
    """The meeting's brief from the ERP, for the party the person chose (and
    the company, when they chose one), made into a new conversation of
    theirs (``briefing.meeting_press``). The meeting is found again in their
    own calendar, with someone outside, first: 404 when it isn't there or
    isn't theirs, and from a host's page. One press at a time per person,
    and 10 a day. When the ERP refuses, nothing is made and ``detail`` says
    why in plain words."""
    from openexecutive.api import caller as api_caller
    from openexecutive.briefing import meeting_brief, meeting_press

    if api_caller.from_host(request) or not meeting_brief.REF_RE.fullmatch(ref):
        raise HTTPException(status_code=404, detail=_MEETING_GONE)
    person = await _press_person(request)
    person_id = person.id or 0  # never 0: _press_person answers a person with an id
    try:
        with meeting_press.one_at_a_time(person_id):
            await asyncio.to_thread(meeting_press.ready, person_id)
            try:
                found = await meeting_brief.meeting(person, ref)
            except meeting_brief.CalendarUnavailable as exc:
                logger.info("today: a press's calendar read failed (%s)", exc)
                if str(exc) == meeting_brief.NOT_CONNECTED:
                    raise HTTPException(status_code=404, detail=_MEETING_GONE) from None
                raise HTTPException(
                    status_code=503,
                    detail={"code": "calendar_unavailable", "message": "Your calendar couldn't be read just now."},
                ) from None
            except Exception as exc:
                # The install's ref key couldn't be made or read: the type alone.
                logger.warning("today: a press's meeting read failed (%s)", type(exc).__name__)
                raise HTTPException(status_code=404, detail=_MEETING_GONE) from None
            if found is None:
                raise HTTPException(status_code=404, detail=_MEETING_GONE)
            prepared = await meeting_press.prepare(
                person, api_caller.caller(request), found.meeting,
                party_type=body.party_type, party=body.party, company=body.company,
                actor=api_caller.actor(request),
            )
    except meeting_press.PressRefused as exc:
        raise _refused(exc) from None
    return PreparedBriefOut(
        conversation_id=prepared.session_id, href=f"/chats/{prepared.session_id}", title=prepared.title,
        company=prepared.company, other_companies=list(prepared.other_companies),
    )


def _workspace_solo() -> bool:
    from openexecutive.memory.workspace_settings import get_workspace

    try:
        return get_workspace().mode == "solo"
    except Exception:
        logger.warning("today: reading the workspace mode failed", exc_info=True)
        return False


def _waiting_cards(caller: int | None) -> int:
    from openexecutive.briefing.home_rules import waiting_card_count
    from openexecutive.people.store import get_person

    if caller is None:
        return 0
    try:
        person = get_person(caller)
    except Exception:
        logger.warning("today: reading the caller failed", exc_info=True)
        return 0
    if person is None or not person.active:
        return 0
    return waiting_card_count(person)


def needs_you_count(
    caller: int | None, *, principal: bool, now: datetime, all_cards: bool = False, who: Any = None,
) -> int:
    """Home's "Needs you" count for ``caller`` without building the page
    (GET /badges): the same cards, lanes and waiting cards as
    ``_attach_home_rules`` counts, read from the board alone, and, for the
    request's API caller ``who``, their missed and due promises."""
    from types import SimpleNamespace

    from openexecutive.api.routes.promises import needs_you_promises
    from openexecutive.briefing import home_rules
    from openexecutive.briefing.ranking import score_and_categorize
    from openexecutive.orchestrator.artifact_records import viewer_for_person

    solo = _workspace_solo()
    demo = _demo_caller(caller, principal=principal)
    alerts = _board_alerts(now, include_private=principal, viewer=viewer_for_person(caller))
    if not (principal or all_cards):
        # The same cards their Home keeps (`_cards_for_caller`).
        tagged = {a.id: _parse_decision_instance_id(a.topic_tags or []) for a in alerts}
        instances = _decision_instances([i for i in tagged.values() if i is not None])
        from openexecutive.alerts.models import named_for

        alerts = [
            a for a in alerts
            if _card_for_caller(
                a.routed_to_person_id, tagged[a.id], caller, instances, named=named_for(a, caller)
            )
        ]
    trust_by_slug = _watch_trust_by_slug(alerts)
    mine = 0
    for alert in alerts:
        _, category, _ = score_and_categorize(alert, trust_by_slug=trust_by_slug, now=now)
        card = SimpleNamespace(category=category, routed_to_person_id=alert.routed_to_person_id)
        if home_rules.lane(
            card, caller_id=caller, caller_is_principal=principal, solo=solo, caller_is_demo=demo,
        ) == "needs_you":
            mine += 1
    return mine + _waiting_cards(caller) + (needs_you_promises(caller, who) if who is not None else 0)


def _demo_caller(caller: int | None, *, principal: bool) -> bool:
    """Whether Home's caller is a demo person (people.demo; fails closed)."""
    from openexecutive.people.demo import is_demo_person

    return not principal and caller is not None and is_demo_person(caller)


# Right now's split of the header text (`_attach_narrative`): hidden with it.
_NARRATIVE_PARTS: tuple[tuple[str, Any], ...] = (
    ("narrative_lead", None), ("narrative_points", list), ("narrative_move", None),
)


def _hide_other_demo_people(response: TodayResponse, *, caller: int | None, principal: bool) -> None:
    """A demo caller's Home names no other demo person (people.demo): not in
    the team list, the people waited on, what is in flight or was handled
    overnight, nor a card routed to them. One prospect never learns who else
    is trying the product. The principal is named by role only."""
    from openexecutive.people.demo import is_demo_person
    from openexecutive.people.store import list_people

    if principal or caller is None or not is_demo_person(caller):
        return
    try:
        everyone = list_people(include_archived=True, include_suspended=True)
        others = [p for p in everyone if p.demo and p.id != caller]
    except Exception:
        logger.warning("today: reading the demo people failed — showing only the caller", exc_info=True)
        response.people = [p for p in response.people if p.id == caller]
        response.awaiting = [a for a in response.awaiting if a.person_id == caller]
        response.in_flight = []
        response.handled_overnight = []
        # Their texts could name the principal, which can't be checked now.
        response.proposals = []
        for field, empty in (
            ("narrative", None), ("departments", []), ("held_back", []), ("practice_clients", []),
            *_NARRATIVE_PARTS,
        ):
            if hasattr(response, field):
                setattr(response, field, empty() if callable(empty) else empty)
        return
    hidden_ids = {p.id for p in others}
    hidden_names = {p.full_name for p in others if p.full_name}
    # The header is model-written: one that names another demo person isn't
    # shown at all, nor Right now's split of it.
    narrative = getattr(response, "narrative", None)
    if isinstance(narrative, str) and any(name in narrative for name in hidden_names):
        response.narrative = None
        for field, empty in _NARRATIVE_PARTS:
            if hasattr(response, field):
                setattr(response, field, empty() if callable(empty) else empty)
    response.people = [p for p in response.people if p.id not in hidden_ids]
    response.awaiting = [a for a in response.awaiting if a.person_id not in hidden_ids]
    # A goal another demo person owns or heads shows with no owner.
    for dept in getattr(response, "departments", None) or []:
        for goal in getattr(dept, "attention_goals", None) or []:
            if getattr(goal, "owner_id", None) in hidden_ids:
                goal.owner_id, goal.owner_name = None, ""
    response.in_flight = [i for i in response.in_flight if i.target not in hidden_names]
    response.handled_overnight = [h for h in response.handled_overnight if h.target not in hidden_names]
    # A target that isn't a name they may see (a raw address or chat id,
    # someone since renamed) is left out too.
    shown = {p.full_name for p in response.people if getattr(p, "full_name", None)}
    for flight in response.in_flight:
        if flight.target is not None and flight.target not in shown:
            flight.target = None
    for handled in response.handled_overnight:
        if handled.target is not None and handled.target not in shown:
            handled.target = None
    # Another demo person's own card (their ERPNext draft) isn't shown at all:
    # left unrouted it would land in this one's Needs you.
    response.proposals = [c for c in response.proposals if c.routed_to_person_id not in hidden_ids]
    _principal_by_role(response, everyone)


def _principal_by_role(response: Any, everyone: list[Any]) -> None:
    """A demo caller's Home names the principal by role only
    (``people.demo.PRINCIPAL_LABEL``): their own rows, and every text in the
    response that names them (cards, the header, insights, what is in flight
    or was handled), by full name or first name."""
    from openexecutive.people.demo import (
        PRINCIPAL_LABEL,
        principal_name_pattern,
        scrub_principal_name,
    )

    principals = [p for p in everyone if p.is_principal]
    ids = {p.id for p in principals}
    people = getattr(response, "people", None) or []
    awaiting = getattr(response, "awaiting", None) or []
    # Names on the roster are relabelled by id, so a teammate who shares the
    # principal's first name keeps their own; the free text is scrubbed.
    kept = [(row, row.full_name) for row in [*people, *awaiting] if hasattr(row, "full_name")]
    pattern = principal_name_pattern(
        [p.full_name for p in principals if p.full_name],
        [a for p in principals for a in (p.email, *getattr(p, "email_aliases", [])) if a],
    )
    scrub_principal_name(response, pattern)
    for row, name in kept:
        row.full_name = name
    for person in people:
        if person.id in ids or getattr(person, "is_principal", False) is True:
            person.full_name = PRINCIPAL_LABEL
    for waiting in awaiting:
        if waiting.person_id in ids:
            waiting.full_name = PRINCIPAL_LABEL


def principal_by_role_for(caller: int | None, value: Any) -> Any:
    """``value`` (a response, a list or a text) as a demo caller may read it:
    the principal's name replaced by their role. Anyone else gets it as it
    is. Fails closed: a roster that can't be read hides nothing it could
    check, so the value is withheld (None)."""
    from openexecutive.people.demo import (
        is_demo_person,
        principal_name_pattern,
        scrub_principal_name,
    )

    if caller is None or _is_principal(caller) or not is_demo_person(caller):
        return value
    try:
        pattern = principal_name_pattern()
    except Exception:
        logger.warning("today: reading the principal's name failed — withholding it", exc_info=True)
        return None
    return scrub_principal_name(value, pattern)


def _attach_home_rules(
    response: TodayResponse, *, caller: int | None, principal: bool, now: datetime, tz: str | None = None,
    extra_waiting: int = 0,
) -> None:
    """Fill Home's rules for ``caller`` (briefing.home_rules) on ``response``;
    ``tz`` is the zone their client shows times in, when it says.
    ``extra_waiting``: what else waits on them that needs the request to
    count (their missed and due promises)."""
    from openexecutive.alerts.models import is_private_alert
    from openexecutive.briefing import home_rules

    _hide_other_demo_people(response, caller=caller, principal=principal)
    solo = _workspace_solo()
    demo = _demo_caller(caller, principal=principal)
    response.snooze_choices = home_rules.snooze_choices(now, caller_zone(caller, tz))
    people_by_id = {p.id: p for p in response.people}
    for p in response.proposals:
        p.lane = home_rules.lane(
            p, caller_id=caller, caller_is_principal=principal, solo=solo, caller_is_demo=demo,
        )
        p.card_kind = home_rules.card_kind(p)
        p.actions = home_rules.card_actions(
            p, lane_=p.lane, caller_is_principal=principal, people_by_id=people_by_id,
            snoozes=response.snooze_choices,
            # A private card someone else sees is one that names them (an
            # ERPNext credit hold): they look only, as a demo person does;
            # acting on it stays the principal's (the alert routes refuse it).
            caller_is_demo=demo or (not principal and is_private_alert(p)),
            caller_id=caller,
        )
    mine = [p for p in response.proposals if p.lane == "needs_you"]
    team = [p for p in response.proposals if p.lane == "team"]
    monitoring = [p for p in response.proposals if p.lane == "monitoring"]
    waiting = _waiting_cards(caller) + extra_waiting
    response.needs_you_count = len(mine) + waiting
    # A demo person's Needs you is mostly cards nobody owns: nothing to sweep.
    response.dismiss_older = home_rules.dismiss_offer(
        [p for p in mine if not demo or p.routed_to_person_id == caller], now,
    )
    response.handled_rows = [
        HandledRow(item=item, also=also, folded_in=folded)
        for item, also, folded in home_rules.group_handled(response.handled_overnight)
    ]
    departments, people = response.departments, response.people
    at_risk = [
        d for d in home_rules.departments_needing_attention(departments)
        if d.at_risk_count > 0 or d.off_track_count > 0
    ]
    response.summary = home_rules.summary(
        needs_you=response.needs_you_count,
        handled=len(response.handled_rows),
        people_overdue=0 if solo else sum(1 for p in people if p.overdue),
        people_need_reply=0 if solo else sum(1 for p in people if p.status == "needs_reply"),
        dept_at_risk=0 if solo else len(at_risk),
        # Solo has no Departments tile, so its line counts goals instead.
        goals_at_risk=sum(d.at_risk_count + d.off_track_count for d in departments) if solo else 0,
        in_flight=len(response.in_flight),
        monitoring=len(monitoring),
    )
    response.tiles = home_rules.tiles(
        solo=solo,
        departments=departments,
        people=people,
        team=len(team),
        in_flight=response.in_flight,
        handled=len(response.handled_rows),
        monitoring=len(monitoring),
        clients=len(response.practice_clients),
        now=now,
    )
    response.quiet = home_rules.quiet(
        proposals=len(response.proposals), waiting_cards=waiting, departments=departments, people=people,
    )
    response.quiet_banner = home_rules.quiet_banner(
        quiet_day=response.quiet, departments=departments, first_week=response.first_week_card is not None,
    )


class AlertCard(BaseModel):
    """One proposal card on its own (GET /alerts/{id}/card), with the person
    it is routed to, for the name on it."""

    proposal: ProposalItem
    people: list[PersonBriefItem]


@router.get("/alerts/{alert_id}/card", response_model=AlertCard, tags=["today"])
async def get_alert_card(alert_id: int, request: Request, tz: TzQuery = None) -> AlertCard:
    """A card from the caller's Home on a page of its own (the UI's
    /cards/alert/<id>, which a host's frame opens to have it approved). Only
    for its own person: the principal, or whoever it is routed to. Anyone
    else, and a card that is no longer waiting, get 404, as for an id that
    does not exist."""
    from openexecutive.api.routes.chat import (
        _caller_is_principal_or_unclaimed,
        _resolve_caller_person_id,
    )
    from openexecutive.orchestrator.artifact_records import viewer_for_person

    caller = _resolve_caller_person_id(request)
    principal = _is_principal(caller)
    # Unfolded: a shared card Home leaves out for a live twin still opens on
    # its own page (a link or a host frame may hold its id).
    response = _build_today(include_private=principal, viewer=viewer_for_person(caller), fold_twins=False)
    # Only the cards their own Home keeps (`_cards_for_caller`).
    _cards_for_caller(response, caller, principal=principal or _runs_as_principal(request))
    proposal = next((p for p in response.proposals if p.alert_id == alert_id), None)
    # A demo person's Needs you holds the cards nobody owns (to look at only).
    if proposal is None or not (
        _caller_is_principal_or_unclaimed(request)
        or (caller is not None and proposal.routed_to_person_id == caller)
        or (proposal.routed_to_person_id is None and _demo_caller(caller, principal=principal))
    ):
        raise HTTPException(status_code=404, detail="This card isn't waiting for you.")
    _attach_home_rules(response, caller=caller, principal=principal, now=datetime.now(UTC), tz=tz)
    routed = proposal.routed_to_person_id
    card = AlertCard(proposal=proposal, people=[p for p in response.people if p.id == routed])
    shown = principal_by_role_for(caller, card)
    if shown is None:
        raise HTTPException(status_code=404, detail="This card isn't waiting for you.")
    return shown


# How far back Home's Done for you looks, and how many rows it sends.
_DONE_WINDOW = timedelta(hours=24)
_DONE_MAX = 8
# Activity rows that are not something done for the reader: a card raised
# (that is Needs you's), advice and decisions noted from their own chats,
# a project started, and the contacts tally.
_DONE_SKIP_KINDS = frozenset({
    "alert_raised", "advice_given", "decision_logged", "initiative_started", "contacts_kept",
})


def _reader_name(caller: int | None) -> str:
    """The reader's name as the activity rows name whom a message went to
    (``_build_channel_lookup``), folded for matching, or "" when there is
    no one to match."""
    if caller is None:
        return ""
    try:
        from openexecutive.people.store import get_person

        person = get_person(caller)
    except Exception:
        return ""
    return " ".join((person.full_name or "").split()).casefold() if person is not None else ""


def _kept_up_rows(caller: int | None, *, owner: bool, since: datetime) -> list[DoneRow]:
    """What ERPNext's answers closed in the last day (integrations.erpnext_keep_up
    and erpnext_card_keep_up): the principal's own alerts, with their reason
    and Reopen (``alert_id``), and the viewer's own cards. Code's words and
    the alert's own headline only."""
    from openexecutive.alerts import store as alert_store
    from openexecutive.integrations.erpnext_card_keep_up import REASON
    from openexecutive.integrations.erpnext_drafts import DECISION_CLASS, _payload
    from openexecutive.integrations.erpnext_keep_up import SOURCE, VERDICT
    from openexecutive.memory.decision_ledger import STATUS_CLOSED_EXTERNALLY, list_instances

    out: list[DoneRow] = []
    if owner and alert_store._resolve_db_path(None).exists():
        with alert_store._get_conn(None) as conn:
            found = conn.execute(
                "SELECT id, headline, review_note, last_reviewed_at FROM alerts WHERE source = ? "
                "AND status = 'resolved' AND review_verdict = ? AND last_reviewed_at >= ? "
                # The principal's own rows only: never a named or a reader
                # group's copy, which closed with it and would list it twice.
                "AND dedup_key LIKE 'private:erpnext:%' AND instr(dedup_key, ':named:') = 0 "
                "AND instr(dedup_key, ':readers:') = 0 "
                "ORDER BY last_reviewed_at DESC LIMIT 20",
                (SOURCE, VERDICT, since.isoformat()),
            ).fetchall()
        for row in found:
            out.append(DoneRow(
                key=f"kept_up:{row['id']}", kind="kept_up", title=str(row["headline"] or "An ERPNext alert"),
                detail=f"Closed: {row['review_note']}", at=str(row["last_reviewed_at"]), alert_id=int(row["id"]),
            ))
    from openexecutive.api.caller import signing_on

    # A teammate's card rows only under signed sign-ins, as their card list
    # (GET /erpnext/drafts).
    if caller is not None and (owner or signing_on()):
        for card in list_instances(DECISION_CLASS, limit=200):
            resolved = _parse_aware(getattr(card, "resolved_at", None))
            if (
                card.status != STATUS_CLOSED_EXTERNALLY or card.reversal_reason != REASON
                or card.approver_person_id != caller or resolved is None or resolved < since
            ):
                continue
            doctype = str(_payload(card).get("doctype") or "draft")
            out.append(DoneRow(
                key=f"kept_up_card:{card.id}", kind="kept_up_card",
                title=f"A {doctype} card you hadn't approved",
                detail="Closed: no longer needed in ERPNext", at=resolved.isoformat(),
            ))
    return out


def _done_for_you(request: Request, caller: int | None, now: datetime) -> list[DoneRow]:
    """What the Executive did or is doing for the viewer in the last day:
    the cards they approved (one row per card, its newest try) and what it
    did on its own. Running ones first, then newest. Never raises."""
    from openexecutive.alerts import approvals as alert_approvals
    from openexecutive.alerts.store import get_alert
    from openexecutive.api.routes.chat import _caller_is_principal_or_unclaimed

    since = now - _DONE_WINDOW
    rows: list[DoneRow] = []
    # On an install with no principal yet anyone may approve (unsigned, so
    # the approval has no person) and is the owner here: they see every
    # approval and the shared feed, as the approve route lets them act.
    try:
        owner = _caller_is_principal_or_unclaimed(request)
    except Exception:
        owner = False
    unclaimed = caller is None and owner
    if caller is not None or unclaimed:
        try:
            for a in alert_approvals.recent(since.isoformat(), approved_by_person_id=caller):
                alert = get_alert(a.alert_id)
                status: Literal["working", "done", "failed"] = (
                    "working" if a.status == alert_approvals.STATUS_RUNNING
                    else "failed" if a.status == alert_approvals.STATUS_FAILED else "done"
                )
                rows.append(DoneRow(
                    key=f"approval:{a.alert_id}",
                    kind="approval",
                    title=alert.headline if alert is not None else "A card you approved",
                    detail=a.outcome,
                    status=status,
                    at=a.finished_at or a.approved_at,
                    session_id=a.session_id,
                    alert_id=a.alert_id,
                    approval_id=a.id,
                ))
        except Exception:
            logger.warning("today: reading approvals for Done for you failed", exc_info=True)
    rows.extend(_promise_done_rows(caller, request, since))
    try:
        rows.extend(_kept_up_rows(caller, owner=owner, since=since))
    except Exception:
        logger.warning("today: reading what ERPNext's answers closed failed", exc_info=True)
    try:
        # The shared feed is what the Executive did for the company, so it
        # is "done for you" only to the principal; anyone else gets their
        # own approvals and what was sent as them.
        shared = (
            _build_activity(
                20, since, include_alert_raised=False, exclude_workflows=RHYTHM_WORKFLOWS,
            ).items
            if owner else []
        )
        activity = [*shared, *_sent_as_caller(request)]
    except Exception:
        logger.warning("today: reading activity for Done for you failed", exc_info=True)
        activity = []
    # A message it sent to the reader (a reminder, a Right now note) is
    # something they already got, not something it did for them.
    reader = _reader_name(caller)
    reader_emails = _reader_emails(caller)
    seen: set[str] = set()
    for item in activity:
        at = _parse_aware(item.at)
        if item.kind in _DONE_SKIP_KINDS or at is None or at < since:
            continue
        if reader and " ".join((item.target or "").split()).casefold() == reader:
            continue
        mailed = {a for a in item.mail_to.split(",") if a}
        if mailed and reader_emails and mailed <= reader_emails:
            continue
        key = f"{item.kind}:{item.at}:{item.summary}"
        if key in seen:
            continue
        seen.add(key)
        title = item.summary or item.kind
        if item.mail_to:
            # Done for you is the owner's own, so it says who and what.
            who = _mail_names(item.mail_to)
            title = f"Emailed {who}" + (" (after a yes)" if title.endswith("(after a yes)") else "")
            if item.mail_subject:
                title = f"{title}: {item.mail_subject}"
        rows.append(DoneRow(
            key=key, kind=item.kind, title=title[:240],
            detail=item.lead_line or item.detail or "", at=item.at, artifact_id=item.artifact_id,
        ))
    rows.sort(key=lambda r: _parse_aware(r.at) or datetime.min.replace(tzinfo=UTC), reverse=True)
    rows.sort(key=lambda r: 0 if r.status == "working" else 1)
    # An approved ERPNext draft says "the ERP" on a named install, as its card
    # does (prompts.connected_systems.in_product_reply).
    from openexecutive.prompts.connected_systems import in_product_reply

    for row in rows[:_DONE_MAX]:
        row.title = in_product_reply(row.title)
        if isinstance(row.detail, str):
            row.detail = in_product_reply(row.detail)
    return rows[:_DONE_MAX]


def _lead_line(row: Any, jobs: dict[int, Any], answers: dict[tuple[int, str], str]) -> str:
    """Done for you's second line for something Take the lead did: how it did it,
    what made it look (or the standing job it was for) and what came of it.
    "By email, as me · When new mail came in · Riley Park answered at
    9:40 AM". Never raises."""
    from openexecutive.orchestrator import take_the_lead

    try:
        how = take_the_lead.how_line(row.tool, to_person_id=row.to_person_id)
        parts = [f"{how}, as me" if how else "Take the lead"]
        job = jobs.get(row.job_id) if row.job_id is not None else None
        if job is not None:
            parts.append(f"For your standing job: {job.text}")
        elif row.prompted_by:
            parts.append(row.prompted_by)
        answered = answers.get((row.to_person_id, row.at), "") if row.to_person_id is not None else ""
        if answered:
            parts.append(answered)
        elif row.outcome:
            parts.append(row.outcome)
        return " · ".join(parts)
    except Exception:
        logger.warning("today: couldn't write Take the lead's line", exc_info=True)
        return ""


def _answers(sent: list[tuple[int, str]]) -> dict[tuple[int, str], str]:
    """"Riley answered at 9:40 AM" for each (person, sent at) whose message
    was replied to (``outbound_context`` recorded beside the send, then
    consumed). One query for the whole feed; a message with no answer is
    left out, and one that can't be named doesn't cost the others. Never
    raises."""
    from openexecutive.memory.episodic import _get_conn, _resolve_db_path
    from openexecutive.memory.workspace_settings import get_user_timezone
    from openexecutive.people.store import get_person

    out: dict[tuple[int, str], str] = {}
    window = timedelta(minutes=2)
    when = {(pid, at): _parse_aware(at) for pid, at in sent}
    times = [t for t in when.values() if t is not None]
    if not times:
        return out
    try:
        path = _resolve_db_path(None)
        if not path.exists():
            return out
        people = sorted({pid for pid, _ in when})
        with _get_conn(path) as conn:
            rows = conn.execute(
                "SELECT recipient_person_id, created_at, consumed_at FROM outbound_context "
                f"WHERE recipient_person_id IN ({','.join('?' * len(people))}) "
                "AND created_at >= ? AND created_at <= ? AND consumed_at IS NOT NULL "
                "ORDER BY created_at",
                (*people, (min(times) - window).isoformat(), (max(times) + window).isoformat()),
            ).fetchall()
        zone = get_user_timezone()
    except Exception:
        logger.warning("today: couldn't read who answered", exc_info=True)
        return out
    replies = [(r["recipient_person_id"], _parse_aware(r["created_at"]), _parse_aware(r["consumed_at"]))
               for r in rows]
    # The message Take the lead sent is recorded beside its log row, so each reply
    # belongs to the send nearest it (within the window), and to one only:
    # two messages to Riley a minute apart, one answered, give one line.
    matched: dict[tuple[int, str], datetime] = {}
    for p, made, consumed in replies:
        if made is None or consumed is None:
            continue
        near = [(abs(made - t), key) for key, t in when.items()
                if key[0] == p and t is not None and abs(made - t) <= window and key not in matched]
        if near:
            matched[min(near)[1]] = consumed
    names: dict[int, str] = {}
    for (pid, at), replied in matched.items():
        try:
            if pid not in names:
                person = get_person(pid)
                names[pid] = (person.full_name or "").split()[0] if person is not None and person.full_name else "They"
            out[(pid, at)] = f"{names[pid]} answered at {replied.astimezone(zone).strftime('%I:%M %p').lstrip('0')}"
        except Exception:
            logger.warning("today: couldn't name who answered", exc_info=True)
    return out


# Home's Watching next: the follow-ups and nudges it will send, then the
# standing jobs, at most this many lines.
_WATCHING_MAX = 6
_WATCHING_KINDS = frozenset({"ad_hoc", "proactive_nudge"})


def _next_look() -> str | None:
    """When Take the lead looks next (its daily look, or a wake already waiting),
    ISO; None when none is scheduled. Never raises."""
    from openexecutive.memory.episodic import _get_conn, _resolve_db_path
    from openexecutive.scheduler.runner import TAKE_THE_LEAD_WAKE_KIND

    try:
        path = _resolve_db_path(None)
        if not path.exists():
            return None
        with _get_conn(path) as conn:
            row = conn.execute(
                "SELECT run_at FROM scheduled_actions WHERE status = 'pending' AND kind IN (?, ?) "
                "ORDER BY run_at LIMIT 1",
                ("executive_reflection", TAKE_THE_LEAD_WAKE_KIND),
            ).fetchone()
        return str(row["run_at"]) if row is not None else None
    except Exception:
        return None


def _watching(request: Request, caller: int | None) -> list[WatchingItem]:
    """Watching next for this reader: the follow-ups and nudges it will
    send (the owner sees all of them, anyone else the ones they asked for),
    soonest first, then, for the owner while Take the lead is on, the standing
    jobs with when it looks next. Never raises."""
    from openexecutive.api.routes.chat import _caller_is_principal_or_unclaimed
    from openexecutive.api.routes.people import caller_is_principal
    from openexecutive.memory.episodic import list_pending_scheduled_actions
    from openexecutive.orchestrator import take_the_lead
    from openexecutive.people.store import list_people

    try:
        owner = _caller_is_principal_or_unclaimed(request)
        # Standing jobs are the owner's alone, as on the Take the lead tab.
        principal = caller_is_principal(request)
    except Exception:
        owner = principal = False
    if not owner and caller is None:
        return []
    items: list[WatchingItem] = []
    try:
        names = {p.id: p.full_name for p in list_people(include_archived=True) if p.id is not None}
        lookup = _build_channel_lookup()
        mine = None if owner else caller
        for action in list_pending_scheduled_actions(
            limit=_WATCHING_MAX, kinds=_WATCHING_KINDS, created_by_person_id=mine,
        ):
            if action.id is None:
                continue
            target = names.get(action.assigned_to_person_id) if action.assigned_to_person_id else None
            target = target or _resolve_channel_target(lookup, action.channel, action.channel_ref or "")
            verb = "I nudge" if action.kind == "proactive_nudge" else "I follow up with"
            items.append(WatchingItem(
                key=f"action:{action.id}",
                kind="follow_up",
                title=" ".join(action.intent_text.split())[:200],
                detail=f"{verb} {target}" if target else "I follow up",
                at=action.run_at,
            ))
    except Exception:
        logger.warning("today: reading follow-ups for Watching next failed", exc_info=True)
    items = items[:_WATCHING_MAX]
    if principal:
        try:
            if take_the_lead.executive_on():
                look = _next_look()
                for job in take_the_lead.list_jobs():
                    items.append(WatchingItem(
                        key=f"job:{job.id}",
                        kind="standing_job",
                        title=job.text,
                        detail="Standing job · I look again" if look else "Standing job",
                        at=look,
                    ))
        except Exception:
            logger.warning("today: reading standing jobs for Watching next failed", exc_info=True)
    return items[: _WATCHING_MAX + take_the_lead.JOBS_MAX]


def _mail_names(mail_to: str, *, team_only: bool = False) -> str:
    """"Riley Park", "Riley Park and sam@example.com", "Riley Park and 2
    others": who an email went to, by their People name where there is
    one (contacts included), else the address. ``team_only`` (the shared
    feed): teammates' names, and "" when anyone else got it. "" when there's
    no address. Never raises."""
    from openexecutive.people.store import find_person_by_email

    addresses = [a.strip() for a in (mail_to or "").split(",") if a.strip()]
    if not addresses:
        return ""
    names: list[str] = []
    for index, address in enumerate(addresses):
        try:
            person = find_person_by_email(address, include_contacts=not team_only)
        except Exception:
            person = None
        name = " ".join((person.full_name or "").split()) if person is not None and person.full_name else ""
        if team_only and not name:
            return ""
        if index < 2:
            names.append(name or address)
    if len(addresses) == 1:
        return names[0]
    if len(addresses) == 2:
        return f"{names[0]} and {names[1]}"
    return f"{names[0]} and {len(addresses) - 1} others"


def _reader_emails(caller: int | None) -> set[str]:
    """The viewer's addresses, lowercased: an email it sent them is
    something they already got. Empty when unknown. Never raises."""
    if caller is None:
        return set()
    from openexecutive.people.store import get_person

    try:
        person = get_person(caller)
    except Exception:
        return set()
    if person is None:
        return set()
    return {e.strip().lower() for e in [person.email or "", *person.email_aliases] if e and e.strip()}


def _right_now_rows(now: datetime | None = None) -> list[RightNowRow]:
    """The principal's Right now list as the API shows it. Never raises."""
    from openexecutive.briefing import right_now_list

    try:
        found = right_now_list.rows(now)
    except Exception:
        logger.exception("today: building the Right now list failed")
        return []
    return [
        RightNowRow(
            key=r.key, kind=r.kind,  # type: ignore[arg-type]
            who=r.who, subject=r.subject, at=r.at, note=r.note,
            source=_point_source(r.source),
        )
        for r in found
    ]


# How many watch suggestions Home's row names before "and N more".
_ELSEWHERE_NAMED = 2


def _watch_label(target: str) -> str:
    """A suggestion's short name: a URL's host, or the target itself."""
    from urllib.parse import urlsplit

    text = " ".join(str(target or "").split())
    try:
        host = urlsplit(text).hostname if "://" in text else None
    except ValueError:  # a malformed bracketed host
        host = None
    if host:
        return host.removeprefix("www.")
    return text if len(text) <= 40 else text[:39].rstrip() + "…"


def _named(labels: list[str]) -> str:
    """ "a, b and 3 more" from the first few labels."""
    seen: list[str] = []
    for label in labels:
        if label and label not in seen:
            seen.append(label)
    if not seen:
        return ""
    shown = seen[:_ELSEWHERE_NAMED]
    rest = len(seen) - len(shown)
    if rest > 0:
        return f"{', '.join(shown)} and {rest} more"
    return " and ".join(shown) if len(shown) == 2 else shown[0]


def _waiting_elsewhere() -> list[WaitingElsewhereItem]:
    """The principal's things waiting on other pages: the Watch list's
    suggestions waiting for a yes or no. Never raises."""
    from openexecutive.monitoring import store as monitoring_store

    items: list[WaitingElsewhereItem] = []
    try:
        # A suggestion routed to a department head is that head's to answer
        # (watch_policy._nudge_if_piled_up); the rest are the principal's.
        suggestions = [
            w for w in monitoring_store.list_pending_suggestions() if w.route_to_person_id is None
        ]
    except Exception:
        logger.exception("today: reading watch suggestions failed")
        suggestions = []
    if suggestions:
        n = len(suggestions)
        items.append(
            WaitingElsewhereItem(
                key="watch-suggestions",
                title=f"{n} {'thing' if n == 1 else 'things'} I'd like to watch",
                detail=_named([_watch_label(w.target) for w in suggestions]),
                count=n,
                href="/watchlist",
                action="Look",
                at=max((w.created_at or "" for w in suggestions), default=""),
            )
        )
    return items


class DismissRowRequest(BaseModel):
    """A Right now row to clear, by the ``key`` ``GET /today`` served it with."""

    key: str = Field(min_length=1, max_length=200)


class StopWatchingRequest(BaseModel):
    """A Watching next line to stop, by the ``key`` ``GET /today`` served."""

    key: str = Field(min_length=1, max_length=64)


@router.post("/today/watching/stop", tags=["today"])
async def stop_watching(body: StopWatchingRequest, request: Request) -> dict[str, bool]:
    """Stop one line of Watching next: cancel that follow-up, or stop that
    standing job. Nothing else changes. The owner may stop any line; anyone
    else only a follow-up they asked for. 404 when it isn't there (or isn't
    theirs), 409 when it already ran."""
    from openexecutive.api.routes.chat import (
        _caller_is_principal_or_unclaimed,
        _resolve_caller_person_id,
    )
    from openexecutive.api.routes.people import caller_is_principal
    from openexecutive.audit import log_event as audit_log
    from openexecutive.memory.episodic import cancel_scheduled_action, get_scheduled_action
    from openexecutive.orchestrator import take_the_lead

    kind, _, raw = body.key.partition(":")
    try:
        item_id = int(raw)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="That isn't there any more.") from exc
    caller = _resolve_caller_person_id(request)
    owner = _caller_is_principal_or_unclaimed(request)
    if kind == "job":
        # The owner's alone, the same check as DELETE /take-the-lead/jobs.
        job = take_the_lead.stop_job(item_id) if caller_is_principal(request) else None
        if job is None:
            raise HTTPException(status_code=404, detail="That isn't there any more.")
        if job.stopped_at is None:
            audit_log("take_the_lead_changed", "Standing job stopped from Home", actor="user",
                      details={"job_id": item_id})
        return {"stopped": True}
    if kind != "action":
        raise HTTPException(status_code=404, detail="That isn't there any more.")
    action = get_scheduled_action(item_id)
    if (
        action is None or action.kind not in _WATCHING_KINDS or action.channel == "__internal__"
        or (not owner and (caller is None or action.created_by_person_id != caller))
    ):
        raise HTTPException(status_code=404, detail="That isn't there any more.")
    result = cancel_scheduled_action(item_id)
    if result == "not_found":
        raise HTTPException(status_code=404, detail="That isn't there any more.")
    if result != "cancelled":
        # Stopped already (another tab) is a stop that worked; anything else
        # ran or is running.
        current = get_scheduled_action(item_id)
        if current is not None and current.status == "cancelled":
            return {"stopped": True}
        raise HTTPException(status_code=409, detail="It already went out.")
    audit_log(
        "scheduled_action_cancelled",
        f"Stopped from Watching next: {action.kind} #{item_id}",
        actor="user",
        details={"action_id": item_id, "kind": action.kind, "via": "watching_next"},
    )
    return {"stopped": True}


@router.post("/today/right-now/dismiss", tags=["today"])
async def dismiss_right_now_row(body: DismissRowRequest, request: Request) -> dict[str, bool]:
    """The principal dismissed a row of their Right now list: ``GET /today``
    leaves it out until something newer lands on it (a later email in the
    thread, a later ask). Anyone else has no list, so nothing to dismiss."""
    from openexecutive.api.routes.chat import _resolve_caller_person_id
    from openexecutive.briefing import right_now_list

    if not _is_principal(_resolve_caller_person_id(request)):
        return {"dismissed": False}
    return {"dismissed": right_now_list.dismiss(body.key)}


@router.post("/today/seen", tags=["today"])
async def mark_today_seen(request: Request) -> dict[str, str | None]:
    """The reader looked at Right now: the next view counts its points as new
    only when they appeared after this. Stored per narrative scope, the same
    scope ``GET /today`` serves this caller; an unrostered caller's shared
    scope keeps none."""
    from openexecutive.api.routes.chat import _resolve_caller_person_id
    from openexecutive.briefing import narrative_cache, right_now
    from openexecutive.people.store import get_person

    caller = _resolve_caller_person_id(request)
    if caller is None or get_person(caller) is None:
        # The shared `company` scope is read by every unrostered caller, so a
        # look there is nobody's in particular: not recorded.
        return {"seen_at": None}
    scope = narrative_cache.DEFAULT_SCOPE if _is_principal(caller) else f"person:{caller}"
    return {"seen_at": right_now.mark_seen(scope)}


class DismissPointRequest(BaseModel):
    """A Right now point to clear, as ``GET /today`` served it."""

    text: str = Field(min_length=1, max_length=2000)


@router.post("/today/dismiss", tags=["today"])
async def dismiss_today_point(
    body: DismissPointRequest, request: Request, background_tasks: BackgroundTasks,
) -> dict[str, bool]:
    """The reader dismissed a point of their Right now: ``GET /today`` leaves
    it out for the rest of the local day (by its subject, or a reworded point
    about the same email or card), and the principal's next header is told
    not to raise it again, so the header is rewritten after the response.
    Stored per narrative scope, like ``/today/seen``; an unrostered caller's
    shared scope keeps none."""
    from openexecutive.api.routes.chat import _resolve_caller_person_id
    from openexecutive.briefing import narrative_cache, right_now
    from openexecutive.people.store import get_person

    caller = _resolve_caller_person_id(request)
    if caller is None or get_person(caller) is None:
        return {"dismissed": False}
    principal = _is_principal(caller)
    scope = narrative_cache.DEFAULT_SCOPE if principal else f"person:{caller}"
    # Only a point of the header this reader is served, in its words: they go
    # into the next header's context. One reworded since the page loaded is
    # matched by its subject.
    served = narrative_cache.get(scope)
    points = right_now.split_narrative(served.narrative_text).points if served is not None else []
    key = right_now.point_key(body.text)
    point = next((p for p in points if p == body.text), None) or next(
        (p for p in points if key and right_now.point_key(p) == key), None,
    )
    if point is None or right_now.dismiss(scope, point) is None:
        return {"dismissed": False}
    if principal:
        background_tasks.add_task(refresh_principal_narrative)
    return {"dismissed": True}


def _morning_brief_today() -> MorningBriefItem | None:
    """Today's delivered morning brief, or None. Never raises."""
    from openexecutive.briefing import brief_state, narrative_cache
    from openexecutive.workflows.morning_brief import BRIEF_KIND

    try:
        last = brief_state.last_delivered(BRIEF_KIND)
        written = _parse_aware(last.generated_at) if last else None
        if last is None or written is None or not last.narrative_text.strip():
            return None
        if narrative_cache.local_today(written) != narrative_cache.local_today():
            return None
        return MorningBriefItem(at=last.generated_at, text=last.narrative_text)
    except Exception:
        logger.exception("today: morning brief read failed")
        return None


# Right now lists at most this many of the meetings still ahead today.
_CALENDAR_NEXT_MAX = 3


def _calendar_next(now: datetime) -> list[CalendarNextItem]:
    """The meetings still ahead today from the cached calendar read (never
    calls out): the one in progress and the next ones, then all-day events."""
    from openexecutive.briefing.live_signals import cached_calendar
    from openexecutive.memory.workspace_settings import get_user_timezone

    try:
        events = cached_calendar(now, get_user_timezone()) or []
        items: list[CalendarNextItem] = []
        timed = sorted(
            (e for e in events if not e.all_day and e.start is not None and e.end is not None),
            key=lambda e: e.start,
        )
        for e in timed:
            # Over (a zero-length one once it starts); one in progress stays.
            over = e.start < now if e.end == e.start else e.end <= now
            if over:
                continue
            items.append(CalendarNextItem(title=e.title, start=e.start.astimezone(UTC).isoformat()))
        # All-day events fill what room the meetings leave, so a day of
        # them never hides the next meeting.
        items += [CalendarNextItem(title=e.title, all_day=True) for e in events if e.all_day]
    except Exception:
        logger.exception("today: calendar read failed")
        return []
    return items[:_CALENDAR_NEXT_MAX]


def _first_week_card() -> FirstWeekCardModel | None:
    from dataclasses import asdict

    from openexecutive.briefing.first_week import first_week_card

    card = first_week_card()
    return FirstWeekCardModel.model_validate(asdict(card)) if card else None


# How far back Home lists what grounding left out of the briefs: today's
# morning brief and last night's digest.
_HELD_BACK_WINDOW = timedelta(hours=24)


def _held_back(now: datetime) -> list[HeldBackItem]:
    from openexecutive.briefing.grounding import recent_held_back

    since = (now - _HELD_BACK_WINDOW).isoformat()
    return [
        HeldBackItem(event_id=h.event_id, surface=h.surface, at=h.at, lines=h.lines)
        for h in recent_held_back(since=since)
    ]


@router.get("/today/held-back", response_model=list[HeldBackItem], tags=["today"])
def get_held_back(request: Request) -> list[HeldBackItem]:
    """The lines grounding left out of the principal's briefs in the last
    day, for Memory's What it does. The principal's alone: anyone else gets
    an empty list."""
    from openexecutive.api.routes.chat import _resolve_caller_person_id

    if not _is_principal(_resolve_caller_person_id(request)):
        return []
    return _held_back(datetime.now(UTC))


@router.get("/today/activity", response_model=ActivityResponse, tags=["today"])
def get_today_activity(
    request: Request,
    limit: int = Query(20, ge=1, le=100),
) -> ActivityResponse:
    """Recent self-initiated Executive activity for the briefing rail.

    Default limit 20, clamped to [1, 100]. Sources: fired scheduled_actions,
    decisions, advice. See `_build_activity` for the merge rules. The
    principal reads the whole feed; anyone else the part that is theirs or
    company-public (`_activity_audience`), possibly empty, never a refusal.
    On top, the caller's own replies and follow-ups Handle it for me sent as
    them (``actor`` "you"): theirs alone, never in the shared feed.
    """
    # FastAPI's Query(ge=, le=) does the clamping/422 for out-of-range.
    # Defensive secondary check in case the signature changes later.
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=400, detail="limit must be in [1, 100]")
    return _caller_activity(request, limit, _activity_audience(request))


def _caller_activity(
    request: Request, limit: int, audience: ActivityAudience | None, since: datetime | None = None,
) -> ActivityResponse:
    """The feed ``request``'s caller reads (GET /today/activity), at most
    ``limit`` rows, at/after ``since`` when given."""
    built = _build_activity(limit, since=since, audience=audience)
    mine = [*_sent_as_caller(request), *_contacts_kept_for_caller(request)]
    if since is not None:
        mine = [i for i in mine if (at := _parse_aware(i.at)) is not None and at >= since]
    if mine:
        merged = sorted([*built.items, *mine], key=lambda i: i.at, reverse=True)
        built = ActivityResponse(items=merged[:limit])
    return _activity_for_demo(request, built)


# A non-principal's heatmap counts their own GET /today/activity at its
# largest page (the route's `limit` cap): one bounded read per source, and
# exactly the rows their feed can show. The whole-company count never runs
# for them.
_CALLER_DAILY_LIMIT = 100


def _activity_audience(request: Request) -> ActivityAudience | None:
    """Whose feed GET /today/activity serves: None (the whole feed) for the
    principal; a teammate's for an active, non-demo People entry; the demo
    treatment (their own rows only) for a demo person and for anyone who
    can't be told apart from one: a signed-in email on no People entry, a
    service call, an inactive entry, or a roster that can't be read."""
    from openexecutive.api.routes.chat import _resolve_caller_person_id

    return _audience_for(_resolve_caller_person_id(request))


def _audience_for(caller: int | None) -> ActivityAudience | None:
    """`_activity_audience` for an already resolved caller (People id or
    None). Fails closed: anything unreadable is their own rows only."""
    from openexecutive.people.store import get_person

    if caller is None:
        return ActivityAudience(person_id=None, demo=True)
    if _is_principal(caller):
        return None
    try:
        person = get_person(caller)
    except Exception:
        logger.warning("activity: reading the caller failed — their own rows only", exc_info=True)
        return ActivityAudience(person_id=caller, demo=True)
    teammate = person is not None and person.active and not person.demo
    return ActivityAudience(person_id=caller, demo=not teammate)


def _viewer_audience(viewer: PersonBriefItem) -> ActivityAudience:
    """The feed a teammate's or demo person's header reasons over: the same
    one their activity rail shows (`_activity_audience`)."""
    return ActivityAudience(person_id=viewer.id, demo=_demo_caller(viewer.id, principal=False))


def _other_demo_names(caller: int) -> set[str] | None:
    """The full names of every demo person but ``caller``; None when the
    roster can't be read (the caller then shows nothing)."""
    from openexecutive.people.store import list_people

    try:
        return {p.full_name for p in list_people(include_archived=True, include_suspended=True) if p.demo and p.id != caller and p.full_name}
    except Exception:
        logger.warning("today: reading the demo people failed", exc_info=True)
        return None


def _names_any(row: Any, names: set[str]) -> bool:
    """Whether an activity row (an item or its dict) names any of ``names``."""
    get = row.get if isinstance(row, dict) else lambda k: getattr(row, k, None)
    text = " ".join(str(get(k) or "") for k in ("target", "summary", "detail"))
    return any(name in text for name in names)


def _activity_for_demo(request: Request, built: ActivityResponse) -> ActivityResponse:
    """The feed as a demo caller may read it: no row naming another demo
    person, and the principal by role only. Fails closed to an empty feed."""
    from openexecutive.api.routes.chat import _resolve_caller_person_id
    from openexecutive.people.demo import is_demo_person

    caller = _resolve_caller_person_id(request)
    if caller is None or _is_principal(caller) or not is_demo_person(caller):
        return built
    others = _other_demo_names(caller)
    if others is None:
        return ActivityResponse(items=[])
    items = [i for i in built.items if not _names_any(i, others)]
    scrubbed = principal_by_role_for(caller, ActivityResponse(items=items))
    return scrubbed if scrubbed is not None else ActivityResponse(items=[])


def _contacts_kept_for_caller(request: Request) -> list[ActivityItem]:
    """One line a day on what the Executive changed in the contacts, for the
    principal alone (contacts are theirs). Counts only. Best effort."""
    from openexecutive.api.routes.people import caller_is_principal
    from openexecutive.people import contact_changes

    try:
        if not caller_is_principal(request):
            return []
        days = contact_changes.counts_by_day()
    except Exception:
        logger.warning("activity: couldn't read the contact changes", exc_info=True)
        return []
    items: list[ActivityItem] = []
    for _day, added, updated, latest in days:
        parts = [f"{added} added"] if added else []
        if updated:
            parts.append(f"{updated} updated")
        items.append(ActivityItem(
            kind="contacts_kept",
            summary="Kept your contacts up to date",
            detail=", ".join(parts),
            actor="executive",
            target=None,
            department=None,
            at=latest,
        ))
    return items


def _sent_as_caller(request: Request) -> list[ActivityItem]:
    """What Handle it for me sent as the caller this week. Best effort."""
    from openexecutive.api.routes.chat import _resolve_caller_person_id
    from openexecutive.delegation import handle_it

    try:
        person_id = _resolve_caller_person_id(request)
        if person_id is None:
            return []
        found = handle_it.handled(person_id)
    except Exception:
        logger.warning("activity: couldn't read what was sent as the caller", exc_info=True)
        return []
    return [
        ActivityItem(
            kind="sent_as_you",
            summary=h.summary if h.source == "invite" and h.summary else (
                f"{'Followed up with' if h.source == 'follow_up' else 'Replied to'} "
                f"{h.to_name or h.to_email}: {h.subject}"
            ),
            actor="you",
            target=h.to_name or h.to_email,
            department=None,
            at=h.sent_at,
        )
        for h in found
    ]


@router.get(
    "/today/activity/daily",
    response_model=DailyActivityResponse,
    tags=["today"],
)
def get_today_activity_daily(
    request: Request,
    days: int = Query(90, ge=1, le=365),
) -> DailyActivityResponse:
    """Per-day activity counts for the Pulse heartbeat heatmap.

    Default 90 days, clamped to [1, 365]. Returns a dense list (every calendar
    day present, count 0 when nothing fired), oldest → newest. Same source set
    and exclusions as `GET /today/activity` — see `_build_daily_activity`.
    The principal's counts cover the whole feed; anyone else's count only the
    rows their own GET /today/activity shows (`_activity_audience`).
    """
    # Query(ge=, le=) clamps to 422; defensive check mirrors get_today_activity.
    if days < 1 or days > 365:
        raise HTTPException(status_code=400, detail="days must be in [1, 365]")
    audience = _activity_audience(request)
    if audience is None:
        return _build_daily_activity(days)
    start = datetime.now(UTC).date() - timedelta(days=days - 1)
    since = datetime(start.year, start.month, start.day, tzinfo=UTC)
    counts: dict[str, int] = {}
    # The same call GET /today/activity?limit=100 makes (no `since`: a
    # windowed read widens every source's pull fivefold), then the window.
    for item in _caller_activity(request, _CALLER_DAILY_LIMIT, audience).items:
        at = _parse_aware(item.at)
        if at is not None and at >= since:
            day = at.astimezone(UTC).date().isoformat()
            counts[day] = counts.get(day, 0) + 1
    return _build_daily_activity(days, counts)


class BriefDeliveryNotice(BaseModel):
    """The latest brief that didn't reach the owner, for the notice above the
    Briefing."""

    brief: str  # "morning brief" or "end-of-day digest"
    at: str  # when it ran (ISO)
    problem: str
    fix: str
    # Whether it was written, so it can still be read on the Artifacts page.
    readable: bool


def _brief_delivery_notice() -> BriefDeliveryNotice | None:
    from openexecutive.briefing.brief_state import (
        brief_name,
        current_problem,
        describe_problem,
        last_delivery_outcome,
    )
    from openexecutive.config import get_settings
    from openexecutive.scheduler.runner import mail_gateway_problem, principal_delivery_plan

    # With the scheduler off no brief is coming; the Setup status page says so.
    if not get_settings().scheduler_enabled:
        return None
    last = last_delivery_outcome()
    if last is None:
        return None
    principal, plan = principal_delivery_plan()
    blocked = mail_gateway_problem(principal)
    reason = current_problem(
        last, has_owner=principal is not None, can_deliver=bool(plan),
        gateway_down=blocked is not None,
    )
    if reason is None:
        return None
    problem, fix = describe_problem(
        reason, blocked if reason == "gateway_down" else last.detail
    )
    return BriefDeliveryNotice(
        brief=brief_name(last.kind),
        at=last.at.isoformat(),
        problem=problem,
        fix=fix,
        readable=last.reason != "not_written",
    )


@router.get(
    "/today/brief-delivery",
    response_model=BriefDeliveryNotice | None,
    tags=["today"],
)
async def get_brief_delivery(request: Request) -> BriefDeliveryNotice | None:
    """The latest morning brief or end-of-day digest that didn't reach the
    owner and still has a problem to fix, or null. Only the owner is told:
    anyone else gets null, since it is about the owner's channels."""
    from openexecutive.api.routes.chat import _caller_is_principal_or_unclaimed

    if not await asyncio.to_thread(_caller_is_principal_or_unclaimed, request):
        return None
    return await asyncio.to_thread(_brief_delivery_notice)


@router.get("/today/value", response_model=ValueSummary, tags=["today"])
async def get_today_value(
    request: Request,
    period: str = Query("month", pattern="^(month|week)$"),
    offset: int = Query(0, ge=0, le=24),
) -> ValueSummary:
    """What the Executive did for the owner this calendar month or week
    (``offset`` periods back), with the period before beside each count and
    the finished reports (``briefing.value_summary``). Every number is counted from the record,
    none is written by a model. The owner's alone: it counts their private
    rows, so anyone else gets 403."""
    from openexecutive.api.routes.people import caller_is_principal
    from openexecutive.briefing.value_summary import summarize

    if not await asyncio.to_thread(caller_is_principal, request):
        raise HTTPException(status_code=403, detail="Only the owner sees this summary")
    return await asyncio.to_thread(summarize, "week" if period == "week" else "month", offset)


# --------------------------------------------------------------------------- #
# Solo Briefing cards: today's top three and the latest weekly review
# --------------------------------------------------------------------------- #


class TopThreeItem(BaseModel):
    """One of today's three, as the solo morning brief lists it
    (``briefing.top_three``)."""

    key: str
    kind: str  # "commitment" | "goal" | "project"
    text: str
    why: str
    # A free block today in the user's zone ("10:00–11:00") when a calendar
    # was read on a business day; "" when no block is left for it; null when
    # no calendar was read (none connected, a failure, a weekend).
    slot: str | None = None


class TopThreeToday(BaseModel):
    items: list[TopThreeItem]


class WeeklyReviewSummary(BaseModel):
    """The latest completed weekly review, for the solo Briefing's card."""

    run_id: str
    completed_at: str  # ISO — when the run finished
    period: str  # "Week of Sep 21"; "" when the review has no title line
    # Next week's top three, as written (plain text, list markers removed).
    top_three: list[str]
    # Stands in when top_three is empty: the review's own note, or its
    # first lines.
    excerpt: str


def _solo_principal_view(request: Request) -> bool:
    """Whether this caller gets the solo Briefing's own cards: the workspace
    is solo and the caller is the principal by the rule for starting a
    principal-only run (``workflows._caller_is_the_principal``) — their own
    email on the roster, or no caller header; never "nobody is principal
    yet". Team mode reads no roster."""
    from openexecutive.api.routes.workflows import _caller_is_the_principal
    from openexecutive.memory.workspace_settings import effective_workspace_mode

    if effective_workspace_mode() != "solo":
        return False
    return _caller_is_the_principal(request)


@router.get(
    "/today/top-three",
    response_model=TopThreeToday | None,
    tags=["today"],
)
async def get_top_three(request: Request) -> TopThreeToday | None:
    """Solo only: today's top three for the principal — the same items, order
    and free slot the morning brief lists, from the same inputs
    (``open_loops.principal_due_soon`` → ``top_three.build_top_three``). Null
    in team mode and for anyone else. Kept off ``GET /today`` so the
    Briefing never waits on the calendar read (one call, 4 s cap; no
    calendar or a failure means no slots)."""
    if not await asyncio.to_thread(_solo_principal_view, request):
        return None
    from openexecutive.attunement.open_loops import principal_due_soon
    from openexecutive.briefing.top_three import build_top_three

    due_soon = await asyncio.to_thread(principal_due_soon)
    items, _calendar = await build_top_three(due_soon)
    return TopThreeToday(items=[TopThreeItem(**item) for item in items])


def _latest_weekly_review() -> WeeklyReviewSummary | None:
    from openexecutive.workflows.persistence import get_run, list_runs
    from openexecutive.workflows.weekly_review import WeeklyReviewWorkflow, summarize_review

    try:
        latest = list_runs(
            workflow_name=WeeklyReviewWorkflow.name, status="done", limit=1, visible_to=None
        )
        run = get_run(latest[0]["run_id"]) if latest else None
    except Exception:
        logger.warning("today: weekly review runs unreadable", exc_info=True)
        return None
    if run is None:
        return None
    return WeeklyReviewSummary(
        run_id=str(run["run_id"]),
        completed_at=str(run["updated_at"]),
        **summarize_review(str(run.get("artifact") or "")),
    )


@router.get(
    "/today/weekly-review",
    response_model=WeeklyReviewSummary | None,
    tags=["today"],
)
async def get_weekly_review(request: Request) -> WeeklyReviewSummary | None:
    """Solo only: the latest completed weekly review — its run id, when it
    finished, and next week's top three (or a short excerpt) — so a
    principal no channel reaches still sees it. Null with no completed run,
    in team mode and for anyone but the principal."""
    if not await asyncio.to_thread(_solo_principal_view, request):
        return None
    return await asyncio.to_thread(_latest_weekly_review)


@router.get(
    "/morning-brief",
    response_model=TodayResponse,
    tags=["today"],
    deprecated=True,
    summary="Deprecated alias for GET /today",
)
def get_morning_brief(request: Request, response: Response) -> TodayResponse:
    response.headers["Deprecation"] = "true"
    response.headers["Sunset"] = "Sat, 22 Aug 2026 00:00:00 GMT"
    response.headers["Link"] = '</today>; rel="successor-version"'
    from openexecutive.api.routes.chat import _resolve_caller_person_id
    from openexecutive.orchestrator.artifact_records import viewer_for_person

    caller = _resolve_caller_person_id(request)
    principal = _is_principal(caller)
    payload = _build_today(
        include_private=principal, viewer=viewer_for_person(caller), in_flight_for=_audience_for(caller),
    )
    payload.caller_person_id = caller
    _cards_for_caller(payload, caller, principal=principal or _runs_as_principal(request))
    _departments_for_members(payload, request, principal=principal)
    _empty_for_no_one(payload, request, caller, principal=principal)
    # Serve the viewer's cached narrative (cache-only — this deprecated alias
    # has no BackgroundTasks to schedule a regen). Before the home rules, as
    # GET /today does, so a demo person's header names the principal by role.
    _attach_narrative(
        payload, caller_person_id=payload.caller_person_id, background_tasks=None
    )
    _attach_home_rules(payload, caller=caller, principal=principal, now=datetime.now(UTC))
    return payload
