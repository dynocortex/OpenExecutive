"""A meeting brief's summary: three or four sentences a model writes above
the one-pager (``briefing.meeting_press``), held to the brief's figures.

**The call** (``request``): the default model (``DEFAULT_MODEL``), no tools,
at most ``MAX_TOKENS`` out, the constant system prompt
``prompts.meeting_brief.SUMMARY_SYSTEM`` (explain, don't advise: no
recommendation on credit, payment, prices or terms, no label for anyone, no
guessed cause, an outlook never a forecast, who decides on credit named). The
user turn holds only:

- the meeting's day and time (``party_brief.meeting_when``) and the party's
  kind (customer or supplier);
- who decides on credit, from People, when the answer has a credit section;
- the ERP's answer itself, as JSON, in one untrusted ``erpnext`` block
  (``content_trust.wrap_untrusted``).

Never the meeting's title or place, its attendees, the person's mail or
their memory: the press never passes them here.

It goes through the provider registry, so the cost caps hold
(``audit.cost_caps``): one turn of its own, spent for the person, under the
press's turn id ``meeting-brief:<id>``, which the usage report's
``meeting_brief`` kind counts (``audit.usage.log_model_usage``).

**The check** (``orchestrator.answer_check.hold_to_results``): the planted
cut and check 1 by code alone, over the brief's one ERP result, after the
read's marker has closed. A figure the code can't place is removed.

**Rendering**: ``party_brief.summary_text``, so a name the model repeats
never becomes a link, an image or HTML in the web chat.

Any failure (the call, its timeout, a cap, a cut-off answer, the check)
leaves the summary out, and the one-pager stands alone. The process log
carries error types only.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from openexecutive.briefing import party_brief

logger = logging.getLogger(__name__)

MAX_TOKENS = 300
CALL_TIMEOUT_S = 20.0
# The ``cache_event`` rows' actor.
ACTOR = "meeting_brief"
_KIND = {"Customer": "customer", "Supplier": "supplier"}


def model() -> str:
    from openexecutive.config import get_settings

    return get_settings().default_model


def _given(start: str, end: str, decides_people: str) -> list[str]:
    """What the user turn gives besides the ERP's answer: what a figure or
    name in the summary may also come from."""
    when = party_brief.meeting_when(start, end)
    return [t for t in (when, decides_people) if t]


def request(result: dict[str, Any], *, start: str, end: str, decides_people: str = "") -> dict[str, Any]:
    """The call's arguments for a ``party_brief`` answer that passed
    ``party_brief.brief``: the model, ``max_tokens``, the constant system
    prompt and one user turn. No tools."""
    from openexecutive.orchestrator.content_trust import wrap_untrusted
    from openexecutive.prompts.meeting_brief import SUMMARY_SYSTEM

    kind = _KIND[result["party_type"]]
    when = party_brief.meeting_when(start, end)
    lines = [f"The meeting: {when}." if when else "The meeting's time isn't known.", f"The party is a {kind}."]
    if "credit" in result:
        lines.append(f"Who decides on credit: {decides_people or 'your credit controller'}.")
    facts = json.dumps(result, ensure_ascii=False, sort_keys=True)
    lines.append("The brief's facts from the ERP:\n" + wrap_untrusted(facts, source="erpnext"))
    return {
        "model": model(),
        "max_tokens": MAX_TOKENS,
        "system": SUMMARY_SYSTEM,
        "messages": [{"role": "user", "content": "\n\n".join(lines)}],
    }


def check_turn(result: dict[str, Any], arguments: dict[str, Any]) -> Any:
    """An answer check turn holding ``result`` as the brief's one ERP result,
    as the gateway notes a read (``answer_check.note_erpnext_result``): for a
    caller with no gateway call behind it (the eval runner)."""
    from openexecutive.orchestrator import answer_check
    from openexecutive.orchestrator.erpnext_caller import PARTY_BRIEF_TOOL

    turn = answer_check.AnswerCheckTurn(brief=True)
    raw = json.dumps(result, ensure_ascii=False)
    turn.note_erpnext_text(raw)
    turn.note_result(PARTY_BRIEF_TOOL, arguments, raw)
    return turn


async def _ask(call: dict[str, Any]) -> str | None:
    """The one model call: its text, or None when it was cut off at its
    token limit or said nothing. Raises when the call fails."""
    from openexecutive.audit.usage import log_model_usage
    from openexecutive.providers import get_provider

    response = await get_provider(call["model"]).messages_create(**call)
    log_model_usage(response, model=call["model"], actor=ACTOR)
    if getattr(response, "stop_reason", None) == "max_tokens":
        logger.info("meeting_summary: the summary was cut off at its limit; it is left out")
        return None
    text = "".join(
        getattr(b, "text", "") for b in getattr(response, "content", None) or [] if getattr(b, "type", "") == "text"
    ).strip()
    return text or None


async def written(
    result: dict[str, Any], turn: Any, *, start: str, end: str, decides_people: str = "",
) -> tuple[str | None, str | None]:
    """``(what the model wrote, what the check kept)`` for ``result``, the
    check held to ``turn`` (an ``AnswerCheckTurn`` holding the brief's one
    ERP result). Either is None when there is none. Raises when the call
    fails or runs out of time; the check never raises."""
    from openexecutive.orchestrator import answer_check

    raw = await asyncio.wait_for(
        _ask(request(result, start=start, end=end, decides_people=decides_people)), CALL_TIMEOUT_S,
    )
    if raw is None:
        return None, None
    turn.note_given(*_given(start, end, decides_people))
    return raw, await answer_check.hold_to_results(raw, turn)


async def summary(
    result: dict[str, Any],
    turn: Any,
    *,
    start: str,
    end: str,
    decides_people: str,
    person_id: int,
    session_id: str,
    turn_id: str,
) -> str | None:
    """The summary for the brief's first message, rendered inert
    (``party_brief.summary_text``), or None, and the one-pager stands
    alone. Call it after the read's marker has closed. Never raises."""
    from openexecutive.audit import cost_caps
    from openexecutive.audit.context import set_turn

    try:
        with (
            set_turn(session_id=session_id, turn_id=turn_id),
            cost_caps.bind_turn(fresh=True),
            cost_caps.bind_spender(person_id),
        ):
            _raw, held = await written(result, turn, start=start, end=end, decides_people=decides_people)
    except Exception as exc:
        reason = "capped" if cost_caps.capped(exc) is not None else type(exc).__name__
        logger.warning("meeting_summary: no summary (%s); the one-pager stands alone", reason)
        return None
    if held is None:
        return None
    # The model's own words, shaped by names from outside the company, become
    # the Executive's first message, which later turns don't check again: they
    # pass the same content check as the ERP's answer, and only a clean
    # verdict keeps them. The one-pager stands either way.
    from openexecutive.orchestrator import content_scan

    try:
        verdict = await content_scan.scan(held)
    except Exception:
        verdict = content_scan.UNCHECKED
    if verdict.flagged or verdict.unchecked:
        logger.info(
            "meeting_summary: no summary (%s); the one-pager stands alone",
            "flagged" if verdict.flagged else "unchecked",
        )
        return None
    return party_brief.summary_text(held) or None


__all__ = ["ACTOR", "MAX_TOKENS", "check_turn", "request", "summary", "written"]
