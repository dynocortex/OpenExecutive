"""Unit tests for the per-person brief insight cache + hash."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from openexecutive.people import insights, insights_cache


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "insights.db"
    monkeypatch.setattr(insights_cache, "DB_PATH", path)
    insights_cache.initialize_db(path)
    return path


def _signals(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "role": "Bookkeeper",
        "is_principal": False,
        "status": "needs_reply",
        "awaiting_count": 0,
        "soonest_sla_at": None,
        "awaiting_reply_count": 2,
        "oldest_awaiting_reply_at": "2026-05-26T09:00:00+00:00",
        "overdue": True,
        "on_leave_until": None,
        "reachable_now": True,
        "next_window_at": None,
        "authority_scope": ["spend_lt_10k", "hiring_signoff"],
        "department_slugs": ["finance"],
        "last_contact_at": "2026-05-25T12:34:56+00:00",
    }
    base.update(over)
    return base


# --------------------------------------------------------------------------- #
# Cache CRUD
# --------------------------------------------------------------------------- #

def test_get_returns_none_when_absent(db: Path) -> None:
    assert insights_cache.get(42, db_path=db) is None


def test_put_then_get_roundtrip(db: Path) -> None:
    insights_cache.put(
        insights_cache.PersonInsight(
            person_id=7, input_hash="abc", insight_text="Owes a reply since Tuesday",
            generated_at=insights_cache.utc_now_iso(),
        ),
        db_path=db,
    )
    got = insights_cache.get(7, db_path=db)
    assert got is not None
    assert got.insight_text == "Owes a reply since Tuesday"
    assert got.input_hash == "abc"


def test_put_upserts_on_conflict(db: Path) -> None:
    for text, h in (("old", "h1"), ("new", "h2")):
        insights_cache.put(
            insights_cache.PersonInsight(
                person_id=7, input_hash=h, insight_text=text,
                generated_at=insights_cache.utc_now_iso(),
            ),
            db_path=db,
        )
    got = insights_cache.get(7, db_path=db)
    assert got is not None
    assert got.insight_text == "new"
    assert got.input_hash == "h2"


def test_is_fresh_matches_hash(db: Path) -> None:
    insights_cache.put(
        insights_cache.PersonInsight(
            person_id=7, input_hash="hash-A", insight_text="x",
            generated_at=insights_cache.utc_now_iso(),
        ),
        db_path=db,
    )
    assert insights_cache.is_fresh(7, "hash-A", db_path=db) is True
    assert insights_cache.is_fresh(7, "hash-B", db_path=db) is False
    assert insights_cache.is_fresh(999, "hash-A", db_path=db) is False


# --------------------------------------------------------------------------- #
# Input hash
# --------------------------------------------------------------------------- #

def test_hash_stable_for_same_signals() -> None:
    assert insights.build_insight_input_hash(_signals()) == insights.build_insight_input_hash(_signals())


def test_hash_ignores_sub_hour_timestamp_jitter() -> None:
    """Second-level jitter within the same hour must NOT change the hash —
    otherwise the note would regenerate on nearly every request."""
    a = _signals(last_contact_at="2026-05-25T12:00:01+00:00")
    b = _signals(last_contact_at="2026-05-25T12:59:59+00:00")
    assert insights.build_insight_input_hash(a) == insights.build_insight_input_hash(b)


def test_hash_changes_when_status_changes() -> None:
    assert insights.build_insight_input_hash(_signals(status="needs_reply")) != \
        insights.build_insight_input_hash(_signals(status="clear"))


def test_hash_changes_when_work_style_sharing_flips() -> None:
    """Turning sharing off must not leave yesterday's note on Today."""
    assert insights.build_insight_input_hash(_signals(shares_work_style=True)) != \
        insights.build_insight_input_hash(_signals(shares_work_style=False))
    assert insights.build_insight_input_hash(_signals()) == \
        insights.build_insight_input_hash(_signals(shares_work_style=False))


def test_today_reads_sharing_and_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from openexecutive.api.routes import today
    from openexecutive.memory import history

    person = SimpleNamespace(id=4)
    monkeypatch.setattr(history, "can_share_work_style", lambda p: True)
    monkeypatch.setattr(history, "shares_work_style", lambda pid: pid == 4)
    assert today._shares_work_style_now(person) is True
    monkeypatch.setattr(history, "can_share_work_style", lambda p: False)
    assert today._shares_work_style_now(person) is False

    def boom(_p: Any) -> bool:
        raise RuntimeError("roster unreadable")

    monkeypatch.setattr(history, "can_share_work_style", boom)
    assert today._shares_work_style_now(person) is False


@pytest.mark.parametrize(("now_on", "kept"), [(False, True), (True, False)])
async def test_regen_keeps_a_note_only_under_the_switch_it_was_hashed_with(
    db: Path, monkeypatch: pytest.MonkeyPatch, now_on: bool, kept: bool,
) -> None:
    from types import SimpleNamespace

    from openexecutive.api.routes import today

    person = SimpleNamespace(id=9)

    async def fake_generate(_person: Any, _signals: dict[str, Any]) -> str:
        return "Owes two replies."

    monkeypatch.setattr(insights, "generate_person_insight", fake_generate)
    monkeypatch.setattr(today, "_shares_work_style_now", lambda _p: now_on)
    await today._regen_stale_insights([(person, _signals(shares_work_style=False), "h-off")])  # type: ignore[list-item]
    cached = insights_cache.get(9, db_path=db)
    assert (cached is not None and cached.input_hash == "h-off") is kept


def test_hash_changes_across_the_hour_boundary() -> None:
    a = _signals(last_contact_at="2026-05-25T12:59:00+00:00")
    b = _signals(last_contact_at="2026-05-25T13:00:00+00:00")
    assert insights.build_insight_input_hash(a) != insights.build_insight_input_hash(b)


def test_hash_authority_scope_order_invariant() -> None:
    a = _signals(authority_scope=["spend_lt_10k", "hiring_signoff"])
    b = _signals(authority_scope=["hiring_signoff", "spend_lt_10k"])
    assert insights.build_insight_input_hash(a) == insights.build_insight_input_hash(b)


# --------------------------------------------------------------------------- #
# Peer memory in the note
# --------------------------------------------------------------------------- #


def _snippet(monkeypatch: pytest.MonkeyPatch, *, may_share: bool, shares: bool) -> tuple[str, list[str]]:
    import asyncio
    from types import SimpleNamespace

    from openexecutive.memory import history

    asked: list[str] = []

    async def _chat(_pid: int, question: str, **_kw: Any) -> str:
        asked.append(question)
        return "Likes updates as bullet points"

    monkeypatch.setattr("openexecutive.config.get_settings", lambda: SimpleNamespace(honcho_enabled=True))
    monkeypatch.setattr("openexecutive.memory.honcho_client.directional_chat", _chat)
    monkeypatch.setattr(history, "can_share_work_style", lambda _p: may_share)
    monkeypatch.setattr(history, "shares_work_style", lambda _pid, **_k: shares)
    person = SimpleNamespace(id=5, kind="team", archived=False, active=True)
    return asyncio.run(insights._honcho_snippet(person)), asked  # type: ignore[arg-type]


def test_note_asks_peer_memory_only_for_someone_who_shares(monkeypatch: pytest.MonkeyPatch) -> None:
    """Someone who hasn't shared their work style (or may not) gets a note
    from status signals alone: peer memory isn't asked about them."""
    for may_share, shares in ((True, False), (False, True)):
        text, asked = _snippet(monkeypatch, may_share=may_share, shares=shares)
        assert text == "" and asked == []


def test_note_frames_the_question_to_how_they_work(monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.orchestrator.people_tools import WORK_STYLE_FRAME

    text, asked = _snippet(monkeypatch, may_share=True, shares=True)
    assert text == "Likes updates as bullet points"
    assert asked == [WORK_STYLE_FRAME.format(question=insights._HONCHO_QUESTION)]


def test_hash_changes_with_the_rules_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """Notes cached under an earlier rule no longer match, so none is served again."""
    now = insights.build_insight_input_hash(_signals())
    monkeypatch.setattr(insights, "_INSIGHT_RULES_VERSION", insights._INSIGHT_RULES_VERSION - 1)
    assert insights.build_insight_input_hash(_signals()) != now
