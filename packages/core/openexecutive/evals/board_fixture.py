"""People, cards and watch entries a chat scenario's turn finds on the install.

A scenario may give ``team``: fixture teammates the run adds to People for its
turn (names no one on People already has), one of whom it may speak as
(``speaker: "teammate: <name>"``, ``evals.scenarios``). And ``cards``: open
cards on the board its turn is shown, as the chat route shows it
(``briefing.context.render_and_trust``, which also records the ids the turn
may answer), each routed to one of those fixture teammates or to nobody. And
``watchlist``: entries on the watch list its turn may look up and tune.

Nothing here runs unless the install is marked for evals: the environment
variable ``OE_EVAL_FIXTURES=1``, which no deployment sets. Without it a
scenario that gives any of the three is refused, so no real install gets
fixture people, cards or watch entries, and no turn speaks as anyone but the
principal or no one. A fixture teammate is never a real person and never a
signed caller (``scenarios._surface_fields``), so ERPNext refuses every read
in their name.

A card routed to nobody sits on the shared board, which every teammate's Home
shows, for the length of one turn, on an install with ``OE_EVAL_FIXTURES=1``.
That is accepted because evals run on fresh copies of the DB: the switch is
for an install used for evals alone, never one real people use.

Everything is written for the scenario's turn only, under ids made for that
run, and taken away when it ends, whatever happened: cards and watch entries
deleted, fixture people archived. A run that died before that is swept on
the next fixture run: rows of this source, slug marker or email domain older
than an hour go too.
"""
from __future__ import annotations

import contextlib
import contextvars
import os
import sqlite3
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

# The switch: set only on an install used for evals alone.
FIXTURES_ENV = "OE_EVAL_FIXTURES"
# What marks what the fixtures write, for the clean-up and the sweep.
SOURCE = "eval_fixture"
SLUG_MARK = "-evalfx-"
EMAIL_DOMAIN = "eval-fixture.invalid"
STALE_AFTER = timedelta(hours=1)
# What a fixture card may ask (``alerts.models``): approve, answer, pick one,
# or only read.
_NEEDS = ("ok", "answer", "choice", "fyi")
_SEVERITIES = ("low", "medium", "high", "urgent")

# The fixture teammates of the current run, by name (casefolded), for the
# speaker (``scenarios.scenario_teammate``).
eval_team: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar("eval_team", default=None)


@dataclass(frozen=True)
class CardFixture:
    headline: str
    body: str
    needs: str = "ok"
    severity: str = "medium"
    routed_to: str | None = None
    question: str = ""
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class WatchFixture:
    slug: str
    signal_type: str
    target: str
    notes: str = ""


def fixtures_on() -> bool:
    """Whether this install is marked for evals (``OE_EVAL_FIXTURES=1``)."""
    return os.environ.get(FIXTURES_ENV, "").strip() == "1"


def _text(entry: dict[str, Any], key: str, where: str, *, required: bool = True) -> str:
    value = entry.get(key)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"`{where}`: each entry needs `{key}`, a non-empty string")
    return value.strip()


def scenario_team(scenario: dict[str, Any]) -> list[str]:
    """The scenario's ``team`` (fixture teammates' full names), checked; []
    without it. A malformed or repeated name raises ValueError."""
    raw = scenario.get("team")
    if raw is None:
        return []
    if not isinstance(raw, list) or not raw or not all(isinstance(n, str) and n.strip() for n in raw):
        raise ValueError("`team`: a non-empty list of full names")
    names = [n.strip() for n in raw]
    if len({n.casefold() for n in names}) != len(names):
        raise ValueError("`team`: each name once")
    return names


def scenario_cards(scenario: dict[str, Any]) -> list[CardFixture]:
    """The scenario's ``cards``, checked; [] without them. A malformed entry,
    or one routed to anyone but a fixture teammate, raises ValueError."""
    raw = scenario.get("cards")
    if raw is None:
        return []
    if not isinstance(raw, list) or not raw or not all(isinstance(c, dict) for c in raw):
        raise ValueError("`cards`: a non-empty list of mappings")
    team = {n.casefold() for n in scenario_team(scenario)}
    out = []
    for entry in raw:
        needs = entry.get("needs", "ok")
        if needs not in _NEEDS:
            raise ValueError(f"`cards`: needs must be one of {_NEEDS}, got {needs!r}")
        severity = entry.get("severity", "medium")
        if severity not in _SEVERITIES:
            raise ValueError(f"`cards`: severity must be one of {_SEVERITIES}, got {severity!r}")
        choices = entry.get("choices") or []
        if not isinstance(choices, list) or not all(isinstance(c, str) and c.strip() for c in choices):
            raise ValueError("`cards`: choices must be a list of non-empty strings")
        routed_to = _text(entry, "routed_to", "cards", required=False) or None
        if routed_to is not None and routed_to.casefold() not in team:
            raise ValueError(f"`cards`: routed_to must be a name in `team`, got {routed_to!r}")
        out.append(CardFixture(
            headline=_text(entry, "headline", "cards"),
            body=_text(entry, "body", "cards"),
            needs=needs,
            severity=severity,
            routed_to=routed_to,
            question=_text(entry, "question", "cards", required=False),
            choices=tuple(c.strip() for c in choices),
        ))
    return out


def scenario_watchlist(scenario: dict[str, Any]) -> list[WatchFixture]:
    """The scenario's ``watchlist``, checked; [] without it. A malformed
    entry raises ValueError."""
    raw = scenario.get("watchlist")
    if raw is None:
        return []
    if not isinstance(raw, list) or not raw or not all(isinstance(w, dict) for w in raw):
        raise ValueError("`watchlist`: a non-empty list of mappings")
    return [
        WatchFixture(
            slug=_text(entry, "slug", "watchlist"),
            signal_type=_text(entry, "signal_type", "watchlist"),
            target=_text(entry, "target", "watchlist"),
            notes=_text(entry, "notes", "watchlist", required=False),
        )
        for entry in raw
    ]


def needs_fixtures(scenario: dict[str, Any]) -> bool:
    """Whether the scenario writes anything to the install."""
    return any(scenario.get(k) is not None for k in ("team", "cards", "watchlist"))


def _stale_before() -> str:
    return (datetime.now(UTC) - STALE_AFTER).isoformat()


def _older(created_at: str, before: str) -> bool:
    """Whether ``created_at`` is before ``before``; an unreadable time is not."""
    try:
        when = datetime.fromisoformat(created_at)
    except (TypeError, ValueError):
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when < datetime.fromisoformat(before)


def sweep_stale() -> None:
    """Take away what a fixture run that died left: its cards, watch entries
    and (archived) people, older than ``STALE_AFTER`` so a run still going
    keeps its own."""
    from openexecutive.alerts import store as alert_store
    from openexecutive.monitoring import store as watch_store
    from openexecutive.people import store as people_store

    before = _stale_before()
    stale_cards = [
        a.id for a in alert_store.list_alerts(limit=500)
        if a.source == SOURCE and a.id is not None and _older(a.created_at, before)
    ]
    for card_id in stale_cards:
        alert_store.delete_alert(card_id)
    for watch in watch_store.list_watchlist():
        if SLUG_MARK in watch.slug and watch.id is not None and _older(watch.created_at, before):
            watch_store.delete_watchlist_item(watch.id)
    with contextlib.closing(sqlite3.connect(str(people_store._resolve_db_path(None)))) as conn:
        stale_people = [
            int(r[0]) for r in conn.execute(
                f"SELECT id FROM people WHERE {people_store.ACTIVE_SQL} AND email LIKE ? AND created_at < ?",
                (f"%@{EMAIL_DOMAIN}", before),
            )
        ]
    for person_id in stale_people:
        people_store.archive_person(person_id)


@dataclass
class _Written:
    people: list[int]
    cards: list[int]
    watches: list[int]


def _add_team(names: list[str], run: str, written: _Written) -> dict[str, int]:
    from openexecutive.people import store as people_store

    taken = {p.full_name.strip().casefold() for p in people_store.list_people(include_contacts=True, include_suspended=True)}
    team: dict[str, int] = {}
    for n, name in enumerate(names):
        if name.casefold() in taken:
            raise ValueError(f"`team`: {name!r} is already on People; a fixture teammate is no one real")
        person_id = people_store.upsert_person(
            full_name=name, role="Eval fixture", email=f"{run}-{n}@{EMAIL_DOMAIN}", kind="team",
        )
        written.people.append(person_id)
        team[name.casefold()] = person_id
    return team


@contextlib.contextmanager
def board_fixtures(scenario: dict[str, Any]) -> Iterator[bool]:
    """Write the scenario's fixture teammates, cards and watch entries for
    its turn, and take them away when it ends. Yields whether it gave cards
    (so the turn is shown its board). Refused unless the install is marked
    for evals (``fixtures_on``)."""
    if not needs_fixtures(scenario):
        yield False
        return
    if not fixtures_on():
        raise RuntimeError(
            f"this scenario adds people, cards or watch entries, which run only on an install "
            f"used for evals alone ({FIXTURES_ENV}=1)"
        )
    from openexecutive.alerts import store as alert_store
    from openexecutive.monitoring import store as watch_store
    from openexecutive.people import store as people_store

    names = scenario_team(scenario)
    cards = scenario_cards(scenario)
    watches = scenario_watchlist(scenario)
    sweep_stale()
    run = uuid.uuid4().hex[:12]
    written = _Written([], [], [])
    team_token = eval_team.set(None)
    try:
        team = _add_team(names, run, written)
        eval_team.set(team)
        for n, card in enumerate(cards):
            key = f"{SOURCE}:{scenario.get('id', 'scenario')}:{run}:{n}"
            card_id = alert_store.insert_alert(
                source=SOURCE,
                external_id=key,
                dedup_key=key,
                severity=card.severity,
                headline=card.headline,
                body=card.body,
                needs=card.needs,
                question=card.question,
                choices=list(card.choices) or None,
                routed_to_person_id=team[card.routed_to.casefold()] if card.routed_to else None,
            )
            if card_id is None:
                raise RuntimeError(f"`cards`: card {n} was not written")
            written.cards.append(card_id)
        for watch in watches:
            # The run's own suffix keeps side-by-side runs apart; the
            # scenario's query names the entry by its target, as a person would.
            written.watches.append(watch_store.insert_watchlist_item(
                slug=f"{watch.slug}{SLUG_MARK}{run}",
                signal_type=watch.signal_type,
                target=watch.target,
                notes=watch.notes,
            ))
        yield bool(written.cards)
    finally:
        eval_team.reset(team_token)
        for card_id in written.cards:
            alert_store.delete_alert(card_id)
        for watch_id in written.watches:
            watch_store.delete_watchlist_item(watch_id)
        for person_id in written.people:
            people_store.archive_person(person_id)
