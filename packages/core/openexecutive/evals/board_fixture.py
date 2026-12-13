"""Cards and watch entries a chat scenario's turn finds on the install.

A scenario may give ``cards``: open cards on the board its turn is shown, as
the chat route shows it (``briefing.context.render_and_trust``, which also
records the ids the turn may answer), each routed to a teammate on People by
full name or to nobody (``routed_to``, absent for nobody). And
``watchlist``: entries on the watch list its turn may look up and tune.

Both are written to the install's DB for the scenario's turn only and deleted
when it ends, whatever happened, under ids made for that run, so scenarios
running side by side never see each other's. Nothing else is written.
"""
from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

# What a fixture card may ask (``alerts.models``): approve, answer, pick one,
# or only read.
_NEEDS = ("ok", "answer", "choice", "fyi")
_SEVERITIES = ("low", "medium", "high", "urgent")
_SOURCE = "eval_fixture"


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


def _text(entry: dict[str, Any], key: str, where: str, *, required: bool = True) -> str:
    value = entry.get(key)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"`{where}`: each entry needs `{key}`, a non-empty string")
    return value.strip()


def scenario_cards(scenario: dict[str, Any]) -> list[CardFixture]:
    """The scenario's ``cards``, checked; [] without them. A malformed entry
    raises ValueError."""
    raw = scenario.get("cards")
    if raw is None:
        return []
    if not isinstance(raw, list) or not raw or not all(isinstance(c, dict) for c in raw):
        raise ValueError("`cards`: a non-empty list of mappings")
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
        out.append(CardFixture(
            headline=_text(entry, "headline", "cards"),
            body=_text(entry, "body", "cards"),
            needs=needs,
            severity=severity,
            routed_to=_text(entry, "routed_to", "cards", required=False) or None,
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


def _person_id(name: str) -> int:
    from openexecutive.people.store import list_people

    matches = [p for p in list_people() if p.full_name.strip().casefold() == name.casefold() and p.kind == "team"]
    if len(matches) != 1 or matches[0].id is None:
        raise ValueError(f"`cards`: {len(matches)} team members on People are named {name!r}, not one")
    return int(matches[0].id)


@contextlib.contextmanager
def board_fixtures(scenario: dict[str, Any]) -> Iterator[bool]:
    """Write the scenario's cards and watch entries for its turn, and delete
    them when it ends. Yields whether it gave cards (so the turn is shown
    its board)."""
    from openexecutive.alerts import store as alert_store
    from openexecutive.monitoring import store as watch_store

    cards = scenario_cards(scenario)
    watches = scenario_watchlist(scenario)
    run = uuid.uuid4().hex[:12]
    card_ids: list[int] = []
    watch_ids: list[int] = []
    try:
        for n, card in enumerate(cards):
            key = f"{_SOURCE}:{scenario.get('id', 'scenario')}:{run}:{n}"
            card_id = alert_store.insert_alert(
                source=_SOURCE,
                external_id=key,
                dedup_key=key,
                severity=card.severity,
                headline=card.headline,
                body=card.body,
                needs=card.needs,
                question=card.question,
                choices=list(card.choices) or None,
                routed_to_person_id=_person_id(card.routed_to) if card.routed_to else None,
            )
            if card_id is None:
                raise RuntimeError(f"`cards`: card {n} was not written")
            card_ids.append(card_id)
        for watch in watches:
            # The run's own suffix keeps side-by-side runs apart; the
            # scenario's query names the entry by its target, as a person would.
            watch_ids.append(watch_store.insert_watchlist_item(
                slug=f"{watch.slug}-{run}",
                signal_type=watch.signal_type,
                target=watch.target,
                notes=watch.notes,
            ))
        yield bool(card_ids)
    finally:
        for card_id in card_ids:
            alert_store.delete_alert(card_id)
        for watch_id in watch_ids:
            watch_store.delete_watchlist_item(watch_id)
