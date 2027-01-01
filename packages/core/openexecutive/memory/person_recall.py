"""What the Executive remembers about one person, from its own stores.

``ask_about_person`` answers from here when the peer-memory service has
nothing (it is off, or knows nothing yet). Two answers, by who is asking:

* :func:`own_memory`: for the person themselves, how they like replies
  written (their style rules, ``attunement.style``). Never their notes:
  those are read only through ``recall_history`` (``orchestrator.history_tools``),
  which checks the conversation and keeps the turn private first.
* :func:`work_style`: for a teammate, when the person shares their work
  style: their role, their departments and how they like replies written.
  Never their notes.

Both are plain text for the model, capped, and empty when nothing is known.
Neither raises.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

MAX_CHARS = 2_000


def _style_lines(person_id: int) -> list[str]:
    try:
        from openexecutive.attunement.style import get_profile

        return [f"- {r.text}" for r in get_profile(person_id).rules if str(r.text).strip()]
    except Exception:
        logger.warning("person_recall: couldn't read style rules", exc_info=True)
        return []


def _cap(text: str) -> str:
    return text if len(text) <= MAX_CHARS else text[: MAX_CHARS - 1].rstrip() + "…"


def own_memory(person_id: int) -> str:
    """What is remembered for ``person_id`` themselves: how they like
    replies written. Never their notes. Empty when nothing."""
    try:
        style = _style_lines(person_id)
        return _cap("How you like replies:\n" + "\n".join(style)) if style else ""
    except Exception:
        logger.warning("person_recall: own memory failed", exc_info=True)
        return ""


def work_style(person_id: int) -> str:
    """How ``person_id`` works, for a teammate: role, departments and how
    they like replies. Never their notes. Empty when nothing."""
    try:
        from openexecutive.people.store import get_person

        person = get_person(person_id)
        if person is None or getattr(person, "kind", None) != "team" or not getattr(person, "active", False):
            return ""
        parts: list[str] = []
        role = str(getattr(person, "role", "") or "").strip()
        if role:
            parts.append(f"Role: {role}")
        depts = [str(s) for s in (getattr(person, "department_slugs", None) or []) if str(s).strip()]
        if depts:
            parts.append("Departments: " + ", ".join(depts))
        style = _style_lines(person_id)
        if style:
            parts.append("How they like replies:\n" + "\n".join(style))
        return _cap("\n".join(parts))
    except Exception:
        logger.warning("person_recall: work style failed", exc_info=True)
        return ""
