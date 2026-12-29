"""An alert that came in while paused never reaches the principal by
message later, not through the "Right now" ping either. Home itself still
shows it: its card, and the header's point about it."""
from __future__ import annotations

from typing import Any

import pytest

from openexecutive.alerts import dispatcher
from openexecutive.alerts import store as alert_store
from openexecutive.briefing import header_context, narrative_cache
from openexecutive.scheduler import pause, runner

from .test_home_header_company import ids  # noqa: F401 — the roster and stores


@pytest.mark.parametrize("next_to_an_older_item", [False, True])
@pytest.mark.parametrize("filed_while_paused", [True, False])
async def test_the_right_now_ping_never_names_an_alert_that_came_in_while_paused(
    ids: dict[str, int], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    filed_while_paused: bool, next_to_an_older_item: bool,
) -> None:
    import openexecutive.briefing.narrative as narrative
    from openexecutive.api.routes import today
    from openexecutive.people import notifications
    from openexecutive.people.store import find_principal_person

    sent: list[str] = []

    async def deliver(person: Any, text: str, **_kw: Any) -> runner.PrincipalDelivery:
        sent.append(text)
        return runner.PrincipalDelivery(True, "1", "delivered", "telegram")

    async def synth(**kw: Any) -> str:
        # The model names the alert whenever it is in the header's input.
        for line in kw["rendered_context"].splitlines():
            m = header_context._LINE_TAG_RE.match(line)
            if m and "Pallet count wrong" in line:
                return f"- **Pallet count** — the count is wrong and needs you. {m.group(0).strip()}"
        return ""

    monkeypatch.setattr(runner, "deliver_to_person", deliver)
    monkeypatch.setattr(notifications, "hold_for", lambda *a, **k: None)
    monkeypatch.setattr(narrative, "synthesize_briefing_narrative", synth)
    with alert_store._get_conn() as conn:
        conn.execute("DELETE FROM alerts")
    narrative_cache.put(narrative_cache.BriefingNarrative(
        scope=narrative_cache.DEFAULT_SCOPE, input_hash="old",
        narrative_text="Quiet.", generated_at=narrative_cache.utc_now_iso(),
    ))
    if next_to_an_older_item:
        alert_store.insert_alert(
            source="triage", external_id="older", severity="high",
            headline="Approve the Q3 budget", body="Needs a decision.",
        )
    monkeypatch.setattr(pause, "is_paused", lambda: filed_while_paused)
    aid = alert_store.insert_alert(
        source="triage", external_id="p1", severity="urgent",
        headline="Pallet count wrong", body="b", suggested_action="Fix it",
    )
    assert aid is not None
    monkeypatch.setattr(pause, "is_paused", lambda: False)  # Resume
    row = alert_store.get_alert(aid)
    assert row is not None and dispatcher.came_in_while_paused(row) is filed_while_paused

    principal = find_principal_person()
    assert principal is not None and principal.id is not None
    await today._regen_briefing_narrative(principal.id, narrative_cache.DEFAULT_SCOPE)

    # Home says what is there, never "quiet" above the card.
    header = narrative_cache.get(narrative_cache.DEFAULT_SCOPE)
    assert header is not None and "Pallet count" in header.narrative_text
    if filed_while_paused:
        assert sent == []
    else:
        assert sent and "Pallet count" in sent[0]  # the same path pings otherwise


@pytest.mark.parametrize("filed_while_paused", [True, False])
async def test_the_ping_never_names_an_outside_signal_that_came_in_while_paused(
    ids: dict[str, int], monkeypatch: pytest.MonkeyPatch, filed_while_paused: bool,  # noqa: F811
) -> None:
    """A watchlist signal is an "Outside signal today" line, which Home can't
    open from a point; on "Everything" the ping still leaves it out."""
    from types import SimpleNamespace

    import openexecutive.briefing.narrative as narrative
    from openexecutive.api.routes import today
    from openexecutive.people import notifications
    from openexecutive.people.store import find_principal_person

    sent: list[str] = []

    async def deliver(person: Any, text: str, **_kw: Any) -> runner.PrincipalDelivery:
        sent.append(text)
        return runner.PrincipalDelivery(True, "1", "delivered", "telegram")

    async def synth(**kw: Any) -> str:
        for line in kw["rendered_context"].splitlines():
            m = header_context._LINE_TAG_RE.match(line)
            if m and "Outside signal today" in line and "Pallet count wrong" in line:
                return f"- **Pallet count** — the count is wrong. {m.group(0).strip()}"
        return ""

    monkeypatch.setattr(runner, "deliver_to_person", deliver)
    monkeypatch.setattr(notifications, "hold_for", lambda *a, **k: None)
    monkeypatch.setattr(
        notifications, "get_notification_settings", lambda *a, **k: SimpleNamespace(right_now="everything"),
    )
    monkeypatch.setattr(narrative, "synthesize_briefing_narrative", synth)
    narrative_cache.put(narrative_cache.BriefingNarrative(
        scope=narrative_cache.DEFAULT_SCOPE, input_hash="old",
        narrative_text="Quiet.", generated_at=narrative_cache.utc_now_iso(),
    ))
    monkeypatch.setattr(pause, "is_paused", lambda: filed_while_paused)
    aid = alert_store.insert_alert(
        source="rss", external_id="s1", severity="medium",
        headline="Pallet count wrong", body="b",
    )
    assert aid is not None
    monkeypatch.setattr(pause, "is_paused", lambda: False)  # Resume

    principal = find_principal_person()
    assert principal is not None and principal.id is not None
    await today._regen_briefing_narrative(principal.id, narrative_cache.DEFAULT_SCOPE)

    header = narrative_cache.get(narrative_cache.DEFAULT_SCOPE)
    assert header is not None and "Pallet count" in header.narrative_text
    if filed_while_paused:
        assert sent == []
    else:
        assert sent and "Pallet count" in sent[0]
