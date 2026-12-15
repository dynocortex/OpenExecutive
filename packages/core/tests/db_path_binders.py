"""The app modules that bind a store's ``DB_PATH`` when they are imported.

Each of these does ``from <store> import DB_PATH`` at module level, often as
a default argument (``db_path: Path = DB_PATH``), so it keeps the value
``DB_PATH`` had when the module was first imported. In the app that is
always the install's database. In the suite it is ``./episodic_memory.db``
(``conftest`` drops ``EPISODIC_DB_PATH``), resolved against each test's own
folder, unless the first import happens inside a test that patched the
store's ``DB_PATH`` to its own temporary file. Then the module keeps that
test's file for the rest of the process. pytest deletes the file once the
test passes, and a later test fails with "unable to open database file", or
reads another test's rows (dynocortex/OpenExecutive#506).

``conftest`` imports them all before any test runs, so each binds the
relative default. They are found by reading the source, so a new one is
covered without editing a list here.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent / "openexecutive"


def binder_modules() -> list[str]:
    """Every ``openexecutive`` module that imports another module's
    ``DB_PATH`` at its top level, by dotted name."""
    found: list[str] = []
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if (
                isinstance(node, ast.ImportFrom)
                and (node.module or "").startswith("openexecutive")
                and any(alias.name == "DB_PATH" for alias in node.names)
            ):
                rel = path.relative_to(PACKAGE_ROOT.parent).with_suffix("")
                found.append(".".join(rel.parts))
                break
    return found


def import_binders() -> list[str]:
    """Import every binder module now; returns their names."""
    names = binder_modules()
    for name in names:
        importlib.import_module(name)
    return names
