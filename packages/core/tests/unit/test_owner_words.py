"""Every refusal a route shows names the account owner as the screens do,
never "the principal" (api/owner_words.py). Code, logs and audit rows keep
the word; this reads only the text a route can hand back."""
from __future__ import annotations

import ast
import re
from pathlib import Path

from openexecutive.api.owner_words import ACCOUNT_OWNER

ROUTES = Path(__file__).resolve().parents[2] / "openexecutive" / "api" / "routes"
_WORD = re.compile(r"\bprincipal\b", re.IGNORECASE)
_NOT_SHOWN_CALLS = {"debug", "info", "warning", "error", "exception", "audit_log", "log_event"}
# Not refusals: the setup hint names the CLI command `openexecutive principal`,
# the chat prompt's line about the reader goes to the model, not a screen, and
# workspace's change summary is built for its audit row.
_ALLOWED = {
    ("chat.py", "openexecutive principal "),
    ("chat.py", " — the principal / company owner"),
    ("workspace.py", "principal's role updated"),
}


def _shown(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    skip: set[int] = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and body:
            first = body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                skip.add(id(first.value))
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name in _NOT_SHOWN_CALLS or (name or "").startswith("_audit"):
                skip.update(id(n) for n in ast.walk(node))
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip
        and " " in node.value.strip()
    ]


def test_no_route_refusal_says_the_principal() -> None:
    found = [
        f"{path.name}:{line}: {text!r}"
        for path in sorted(ROUTES.glob("*.py"))
        for line, text in _shown(path)
        if _WORD.search(text) and not any(path.name == name and part in text for name, part in _ALLOWED)
    ]
    assert not found, "say the account owner (api.owner_words.ACCOUNT_OWNER):\n" + "\n".join(found)


def test_the_screens_word() -> None:
    assert ACCOUNT_OWNER == "the account owner"
    from openexecutive.api.routes import people

    assert people._PRINCIPAL_EXISTS == "Someone else is the account owner. There is only one."
