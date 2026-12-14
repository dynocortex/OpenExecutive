"""The in-product guide names the account owner as the screens do, never
"the principal": the Ask panel answers product questions from it, and the
ERP's help pages are copied from it."""
from __future__ import annotations

import json
import re
from pathlib import Path

PREBUILT = Path(__file__).resolve().parents[2] / "openexecutive" / "guide" / "prebuilt"
_WORD = re.compile(r"\bprincipal", re.IGNORECASE)


def test_no_guide_section_says_principal() -> None:
    sections = sorted(PREBUILT.glob("*.json"))
    assert sections
    found = [
        f"{path.name}[{key}]: …{match.string[max(0, match.start() - 40):match.end() + 30]}…"
        for path in sections
        for key, value in json.loads(path.read_text(encoding="utf-8")).items()
        if isinstance(value, str)
        for match in _WORD.finditer(value)
    ]
    assert not found, "say the account owner (or you):\n" + "\n".join(found)
