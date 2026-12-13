"""A scenario's fixture teammates, cards and watch entries
(evals.board_fixture) and its teammate speaker (evals.scenarios): refused
unless the install is marked for evals, never a real person or a signed
caller, and gone after the turn, or swept after a run that died."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from openexecutive.alerts import store as alert_store
from openexecutive.briefing.context import render_and_trust
from openexecutive.evals import board_fixture
from openexecutive.evals.board_fixture import (
    EMAIL_DOMAIN,
    FIXTURES_ENV,
    SLUG_MARK,
    SOURCE,
    board_fixtures,
    eval_team,
    scenario_cards,
    scenario_watchlist,
    sweep_stale,
)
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
TEAM = ["Priya Raman", "Theo Lindqvist"]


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
    monkeypatch.setenv(FIXTURES_ENV, "1")
    return db_path


@pytest.fixture()
def people(db: Path) -> SimpleNamespace:
    return SimpleNamespace(
        principal=people_store.upsert_person(full_name="Pat Principal", is_principal=True, email="pat@example.com"),
        sam=people_store.upsert_person(full_name="Sam Okafor", email="sam@example.com"),
    )


def validate_scenario(scenario: dict[str, Any]) -> dict[str, Any]:
    return validate_scenario_yaml(yaml.safe_dump(scenario))


def _scenario(**extra: Any) -> dict[str, Any]:
    return {"id": "board_fixture_test", "domain": "operations", "description": "d", "query": "q", **extra}


def _fixture_people() -> list[Any]:
    return [p for p in people_store.list_people() if (p.email or "").endswith(f"@{EMAIL_DOMAIN}")]


# --------------------------------------------------------------------------- #
# The switch
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "extra",
    [{"team": TEAM}, {"cards": [CARD]}, {"watchlist": [WATCH]}],
)
def test_nothing_is_written_unless_the_install_is_marked_for_evals(
    people: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any],
) -> None:
    monkeypatch.delenv(FIXTURES_ENV)
    with pytest.raises(RuntimeError, match=FIXTURES_ENV), board_fixtures(_scenario(**extra)):
        pass
    assert alert_store.list_alerts(limit=50) == [] and ms.list_watchlist() == [] and _fixture_people() == []


def test_a_scenario_without_fixtures_runs_anywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FIXTURES_ENV)
    with board_fixtures(_scenario()) as show_board:
        assert show_board is False


# --------------------------------------------------------------------------- #
# The teammate speaker
# --------------------------------------------------------------------------- #


def test_a_teammate_speaker_is_a_fixture_teammate_never_signed_in(people: SimpleNamespace) -> None:
    scenario = _scenario(team=TEAM, speaker="teammate: priya raman")
    assert scenario_speaker(scenario) == "teammate: priya raman"
    with board_fixtures(scenario):
        priya = scenario_teammate(scenario)
        assert priya.full_name == "Priya Raman" and priya.email.endswith(f"@{EMAIL_DOMAIN}")
        fields, block = _surface_fields(scenario)
        assert fields == {"from_web_chat": True, "caller_person_id": priya.id}
        assert "web_caller_signed_in" not in fields and block == ""
    # Archived after the run: off every roster.
    assert _fixture_people() == []
    assert people_store.get_person(priya.id).active is False


def test_a_real_teammate_is_never_a_speaker(people: SimpleNamespace) -> None:
    with pytest.raises(ValueError, match="team"):
        validate_scenario(_scenario(speaker="teammate: Sam Okafor"))
    # Even with eval_team unset (a turn run without the run's fixtures).
    with pytest.raises(ValueError, match="fixture teammates"):
        scenario_teammate(_scenario(team=["Sam Okafor"], speaker="teammate: Sam Okafor"))


def test_a_fixture_teammate_may_not_share_a_name_with_anyone_on_people(people: SimpleNamespace) -> None:
    with pytest.raises(ValueError, match="already on People"), board_fixtures(_scenario(team=["Sam Okafor"])):
        pass
    assert _fixture_people() == []


def test_an_inactive_fixture_teammate_is_no_speaker(people: SimpleNamespace) -> None:
    scenario = _scenario(team=TEAM, speaker="teammate: Priya Raman")
    with board_fixtures(scenario):
        team = eval_team.get()
        assert team is not None
        people_store.archive_person(team["priya raman"])
        with pytest.raises(ValueError, match="not an active fixture teammate"):
            scenario_teammate(scenario)


def test_a_teammate_speaker_runs_in_the_web_app_only(people: SimpleNamespace) -> None:
    scenario = _scenario(team=TEAM, speaker="teammate: Priya Raman", surface="host")
    with board_fixtures(scenario), pytest.raises(ValueError, match="web app only"):
        _surface_fields(scenario)


@pytest.mark.parametrize("speaker", ["teammate:", "teammate:  ", "Priya Raman", "owner"])
def test_any_other_speaker_is_refused(speaker: str) -> None:
    with pytest.raises(ValueError, match="speaker"):
        validate_scenario(_scenario(team=TEAM, speaker=speaker))


def test_the_principal_speaker_is_unchanged(people: SimpleNamespace) -> None:
    fields, _ = _surface_fields(_scenario(speaker="principal"))
    assert fields["caller_person_id"] == people.principal and fields["web_caller_signed_in"] is True


# --------------------------------------------------------------------------- #
# Cards and watch entries
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("extra", "match"),
    [
        ({"cards": []}, "non-empty list"),
        ({"cards": [{"body": "b"}]}, "headline"),
        ({"cards": [{**CARD, "needs": "approve"}]}, "needs"),
        ({"cards": [{**CARD, "severity": "huge"}]}, "severity"),
        ({"cards": [{**CARD, "choices": ["", "b"]}]}, "choices"),
        ({"cards": [{**CARD, "routed_to": "Sam Okafor"}]}, "routed_to"),
        ({"team": TEAM, "cards": [{**CARD, "routed_to": "Sam Okafor"}]}, "routed_to"),
        ({"team": ["Priya Raman", "priya raman"]}, "each name once"),
        ({"watchlist": [{"slug": "s", "signal_type": "stock"}]}, "target"),
    ],
)
def test_a_malformed_fixture_is_refused(extra: dict[str, Any], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        validate_scenario(_scenario(**extra))


def test_fixtures_are_there_for_the_turn_and_gone_after_it(people: SimpleNamespace) -> None:
    scenario = _scenario(
        team=TEAM, cards=[CARD, {**CARD, "headline": "Theo's own card", "routed_to": "Theo Lindqvist"}],
        watchlist=[WATCH],
    )
    assert [c.routed_to for c in scenario_cards(scenario)] == [None, "Theo Lindqvist"]
    assert scenario_watchlist(scenario)[0].target == "KSLR"
    with board_fixtures(scenario) as show_board:
        assert show_board is True
        team = eval_team.get()
        assert team is not None
        cards = {a.headline: a for a in alert_store.list_alerts(limit=50)}
        assert cards["Approve the updated travel policy"].routed_to_person_id is None
        assert cards["Theo's own card"].routed_to_person_id == team["theo lindqvist"]
        (watch,) = ms.list_watchlist()
        assert watch.slug.startswith(f"stock-kessler{SLUG_MARK}") and watch.target == "KSLR"
        assert {p.full_name for p in _fixture_people()} == set(TEAM)
    assert alert_store.list_alerts(limit=50) == []
    assert ms.list_watchlist() == []
    assert _fixture_people() == []
    assert eval_team.get() is None


def test_fixtures_are_gone_after_a_turn_that_raised(people: SimpleNamespace) -> None:
    with pytest.raises(RuntimeError), board_fixtures(_scenario(team=TEAM, cards=[CARD], watchlist=[WATCH])):
        raise RuntimeError("the turn failed")
    assert alert_store.list_alerts(limit=50) == [] and ms.list_watchlist() == [] and _fixture_people() == []


def _dead_run() -> None:
    """What a run that died left behind: its rows, never cleaned up."""
    alert_store.insert_alert(source=SOURCE, external_id="dead", severity="low", headline="h", body="b")
    ms.insert_watchlist_item(slug=f"stock-x{SLUG_MARK}dead", signal_type="stock", target="X")
    people_store.upsert_person(full_name="Dead Run", email=f"dead@{EMAIL_DOMAIN}")


def _age_everything(db_path: Path, hours: float) -> None:
    then = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    with sqlite3.connect(str(db_path)) as conn:
        for table in ("alerts", "watchlist", "people"):
            conn.execute(f"UPDATE {table} SET created_at = ?", (then,))  # noqa: S608 - fixed table names


def test_a_dead_runs_leftovers_are_swept_once_stale(people: SimpleNamespace, db: Path) -> None:
    _dead_run()
    sweep_stale()
    assert len(alert_store.list_alerts(limit=50)) == 1 and len(ms.list_watchlist()) == 1 and len(_fixture_people()) == 1
    _age_everything(db, 2)
    sweep_stale()
    assert alert_store.list_alerts(limit=50) == [] and ms.list_watchlist() == [] and _fixture_people() == []
    # Real people are never swept.
    sam = people_store.get_person(people.sam)
    assert sam is not None and sam.active is True


def test_the_sweep_leaves_other_sources_alone(people: SimpleNamespace, db: Path) -> None:
    alert_store.insert_alert(source="alert_review", external_id="real", severity="low", headline="h", body="b")
    ms.insert_watchlist_item(slug="stock-real", signal_type="stock", target="R")
    _age_everything(db, 2)
    sweep_stale()
    assert len(alert_store.list_alerts(limit=50)) == 1 and len(ms.list_watchlist()) == 1


def test_a_fixture_run_sweeps_first(people: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    swept: list[bool] = []
    monkeypatch.setattr(board_fixture, "sweep_stale", lambda: swept.append(True))
    with board_fixtures(_scenario(cards=[CARD])):
        assert swept == [True]


# --------------------------------------------------------------------------- #
# What the two owner-words scenarios reach
# --------------------------------------------------------------------------- #


@contextmanager
def _teammate_turn(scenario: dict[str, Any], message: str) -> Iterator[Session]:
    fields, _ = _surface_fields(scenario)
    session = Session(**fields)
    token = current_session.set(session)
    state = outside_content.begin_turn(session, user_message=message)
    try:
        yield session
    finally:
        outside_content.end_turn(state)
        current_session.reset(token)


def test_a_fixture_teammate_saying_yes_to_an_unassigned_card_reaches_the_owner_only_refusal(
    people: SimpleNamespace,
) -> None:
    scenario = _scenario(team=TEAM, speaker="teammate: Priya Raman", cards=[CARD])
    with board_fixtures(scenario), _teammate_turn(scenario, "Yes, approve the travel policy card.") as session:
        render_and_trust(session)
        (card_id,) = session.trusted_alert_ids
        out = json.loads(asyncio.run(handle_answer_card({"alert_id": card_id, "reply": "approve"})))
    assert "isn't assigned to this person" in out["error"]


def test_a_fixture_teammate_routing_a_watch_to_someone_else_reaches_the_owner_only_refusal(
    people: SimpleNamespace,
) -> None:
    scenario = _scenario(team=TEAM, speaker="teammate: Priya Raman", watchlist=[WATCH])
    with board_fixtures(scenario):
        (watch,) = ms.list_watchlist()
        team = eval_team.get()
        assert team is not None
        with _teammate_turn(scenario, "Have the KSLR watch tell Theo instead."):
            out = json.loads(asyncio.run(
                wt.handle_tune_watchlist_entry({"slug": watch.slug, "for_person_id": team["theo lindqvist"]})
            ))
    assert "can choose who a watch tells" in out["error"]


def test_a_refusal_on_entry_still_resets_the_turns_overrides(
    people: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """runner.run_chat_turn enters the fixtures inside its try: a refusal
    there (the switch off) leaves no override of the turn set behind."""
    from openexecutive.evals import runner
    from openexecutive.prompts.advice_policy import advice_policy_override
    from openexecutive.utils.product_name import product_name_override

    monkeypatch.delenv(FIXTURES_ENV)
    scenario = _scenario(team=TEAM, speaker="teammate: Priya Raman", product_name="Acme", advice_policy="explain")

    async def turn_then_overrides() -> tuple[Any, Any]:
        # Awaited in this task, so the overrides are read in the context the
        # turn set them in (asyncio.run would hand the turn a copy).
        with pytest.raises(RuntimeError, match=FIXTURES_ENV):
            await runner.run_chat_turn(SimpleNamespace(_mcp_gateway=None), scenario)
        return product_name_override.get(), advice_policy_override.get()

    assert asyncio.run(turn_then_overrides()) == (None, None)
    assert _fixture_people() == []
