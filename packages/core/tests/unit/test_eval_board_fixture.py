"""A scenario's teammate speaker, cards and watch entries
(evals.scenarios.scenario_speaker, evals.board_fixture): who the turn is
from, what it is shown, and that the fixtures are gone after the turn."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from openexecutive.alerts import store as alert_store
from openexecutive.briefing.context import render_and_trust
from openexecutive.evals.board_fixture import board_fixtures, scenario_cards, scenario_watchlist
from openexecutive.evals.scenarios import (
    _surface_fields,
    scenario_speaker,
    scenario_teammate,
    validate_scenario_yaml,
)
from openexecutive.memory.episodic import initialize_db as initialize_episodic_db
from openexecutive.monitoring import store as ms
from openexecutive.orchestrator import outside_content
from openexecutive.orchestrator import watchlist_tools as wt
from openexecutive.orchestrator.card_answers import handle_answer_card
from openexecutive.orchestrator.schedule_tools import current_session
from openexecutive.orchestrator.session import Session
from openexecutive.people import store as people_store

CARD = {"headline": "Approve the updated travel policy", "body": "Hotel nights capped at 180 EUR.", "needs": "ok"}
WATCH = {"slug": "stock-kessler", "signal_type": "stock", "target": "KSLR"}


@pytest.fixture(autouse=True)
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "eval_board.db"
    monkeypatch.setattr("openexecutive.memory.episodic.DB_PATH", db_path)
    monkeypatch.setattr(alert_store, "DB_PATH", db_path)
    monkeypatch.setattr(people_store, "DB_PATH", db_path)
    initialize_episodic_db(db_path)
    alert_store.initialize_db(db_path)
    people_store.initialize_db(db_path)
    ms.initialize_db(db_path)
    monkeypatch.setattr("openexecutive.audit.log_event", lambda *a, **k: None)
    return db_path


@pytest.fixture()
def people(db: Path) -> SimpleNamespace:
    return SimpleNamespace(
        principal=people_store.upsert_person(full_name="Pat Principal", is_principal=True, email="pat@example.com"),
        sam=people_store.upsert_person(full_name="Sam Okafor", email="sam@example.com"),
        nina=people_store.upsert_person(full_name="Nina Petrov", email="nina@example.com"),
    )


def validate_scenario(scenario: dict[str, Any]) -> dict[str, Any]:
    return validate_scenario_yaml(yaml.safe_dump(scenario))


def _scenario(**extra: Any) -> dict[str, Any]:
    return {"id": "board_fixture_test", "domain": "operations", "description": "d", "query": "q", **extra}


# --------------------------------------------------------------------------- #
# The teammate speaker
# --------------------------------------------------------------------------- #


def test_a_teammate_speaker_is_that_teammate_signed_in_to_the_web_app(people: SimpleNamespace) -> None:
    scenario = _scenario(speaker="teammate: sam okafor")
    assert scenario_speaker(scenario) == "teammate: sam okafor"
    assert scenario_teammate(scenario).id == people.sam
    fields, block = _surface_fields(scenario)
    assert fields == {"from_web_chat": True, "caller_person_id": people.sam, "web_caller_signed_in": True}
    assert block == ""


@pytest.mark.parametrize("name", ["Nobody Here", "Pat Principal"])
def test_a_teammate_speaker_must_be_one_teammate(people: SimpleNamespace, name: str) -> None:
    with pytest.raises(ValueError, match="not one"):
        scenario_teammate(_scenario(speaker=f"teammate: {name}"))


def test_a_teammate_speaker_runs_in_the_web_app_only(people: SimpleNamespace) -> None:
    with pytest.raises(ValueError, match="web app only"):
        _surface_fields(_scenario(speaker="teammate: Sam Okafor", surface="host"))


@pytest.mark.parametrize("speaker", ["teammate:", "teammate:  ", "Sam Okafor", "owner"])
def test_any_other_speaker_is_refused(speaker: str) -> None:
    with pytest.raises(ValueError, match="speaker"):
        validate_scenario(_scenario(speaker=speaker))


def test_the_principal_speaker_is_unchanged(people: SimpleNamespace) -> None:
    fields, _ = _surface_fields(_scenario(speaker="principal"))
    assert fields["caller_person_id"] == people.principal


# --------------------------------------------------------------------------- #
# Cards and watch entries
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("cards", "match"),
    [
        ([], "non-empty list"),
        ([{"body": "b"}], "headline"),
        ([{**CARD, "needs": "approve"}], "needs"),
        ([{**CARD, "severity": "huge"}], "severity"),
        ([{**CARD, "choices": ["", "b"]}], "choices"),
    ],
)
def test_a_malformed_card_is_refused(cards: list[dict[str, Any]], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        validate_scenario(_scenario(cards=cards))


def test_a_malformed_watch_entry_is_refused() -> None:
    with pytest.raises(ValueError, match="target"):
        validate_scenario(_scenario(watchlist=[{"slug": "s", "signal_type": "stock"}]))


def test_fixtures_are_there_for_the_turn_and_gone_after_it(people: SimpleNamespace) -> None:
    scenario = _scenario(cards=[CARD, {**CARD, "headline": "Sam's own card", "routed_to": "Sam Okafor"}], watchlist=[WATCH])
    assert [c.routed_to for c in scenario_cards(scenario)] == [None, "Sam Okafor"]
    assert scenario_watchlist(scenario)[0].target == "KSLR"
    with board_fixtures(scenario) as show_board:
        assert show_board is True
        cards = {a.headline: a for a in alert_store.list_alerts(limit=50)}
        assert cards["Approve the updated travel policy"].routed_to_person_id is None
        assert cards["Sam's own card"].routed_to_person_id == people.sam
        (watch,) = ms.list_watchlist()
        assert watch.slug.startswith("stock-kessler-") and watch.target == "KSLR"
    assert alert_store.list_alerts(limit=50) == []
    assert ms.list_watchlist() == []


def test_fixtures_are_gone_after_a_turn_that_raised(people: SimpleNamespace) -> None:
    with pytest.raises(RuntimeError), board_fixtures(_scenario(cards=[CARD], watchlist=[WATCH])):
        raise RuntimeError("the turn failed")
    assert alert_store.list_alerts(limit=50) == []
    assert ms.list_watchlist() == []


def test_without_fixtures_the_turn_is_shown_no_board() -> None:
    with board_fixtures(_scenario()) as show_board:
        assert show_board is False


# --------------------------------------------------------------------------- #
# What the two owner-words scenarios reach
# --------------------------------------------------------------------------- #


def _teammate_turn(scenario: dict[str, Any], message: str) -> tuple[Session, Any, Any]:
    fields, _ = _surface_fields(scenario)
    session = Session(**fields)
    token = current_session.set(session)
    state = outside_content.begin_turn(session, user_message=message)
    return session, token, state


def test_a_teammate_saying_yes_to_an_unassigned_card_reaches_the_owner_only_refusal(
    people: SimpleNamespace,
) -> None:
    scenario = _scenario(speaker="teammate: Sam Okafor", cards=[CARD])
    with board_fixtures(scenario):
        message = "Yes, approve the travel policy card."
        session, token, state = _teammate_turn(scenario, message)
        try:
            render_and_trust(session)
            (card_id,) = session.trusted_alert_ids
            out = json.loads(asyncio.run(handle_answer_card({"alert_id": card_id, "reply": "approve"})))
        finally:
            outside_content.end_turn(state)
            current_session.reset(token)
    assert "isn't assigned to this person" in out["error"]


def test_a_teammate_routing_a_watch_to_someone_else_reaches_the_owner_only_refusal(
    people: SimpleNamespace,
) -> None:
    scenario = _scenario(speaker="teammate: Sam Okafor", watchlist=[WATCH])
    with board_fixtures(scenario):
        (watch,) = ms.list_watchlist()
        _session, token, state = _teammate_turn(scenario, "Have the KSLR watch tell Nina instead.")
        try:
            out = json.loads(asyncio.run(
                wt.handle_tune_watchlist_entry({"slug": watch.slug, "for_person_id": people.nina})
            ))
        finally:
            outside_content.end_turn(state)
            current_session.reset(token)
    assert "can choose who a watch tells" in out["error"]
