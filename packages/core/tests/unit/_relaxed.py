"""Run a block as the Approvals gate's most relaxed: Hands-off, or inside a
step the owner approved on a card (orchestrator.levels.relaxed)."""
from __future__ import annotations

import contextlib
from collections.abc import Iterator

import pytest

RELAXED = ("hands_off", "approved_card")


@contextlib.contextmanager
def relaxed(kind: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from openexecutive.orchestrator import levels, outside_mode

    if kind == "hands_off":
        monkeypatch.setattr(levels, "turn_level", lambda session=None: outside_mode.TRUST)
        yield
    else:
        with levels.approved():
            yield
