"""The app modules that bind a store's ``DB_PATH`` when they are imported.

Each of these reads a store's ``DB_PATH`` in code that runs at import: a
``from <store> import DB_PATH`` (absolute or relative, also under an ``if``
or ``try``), or ``<store>.DB_PATH`` in an assignment or a default argument.
So it keeps the value ``DB_PATH`` had when the module was first imported. In the app that is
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
from collections.abc import Iterator
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent / "openexecutive"


def _import_time_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """``node`` and every node under it that runs when the module is
    imported. A function's decorators and default arguments do; its body
    runs later."""
    children: list[ast.AST]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        children = [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
        children += getattr(node, "decorator_list", [])
    else:
        yield node
        children = list(ast.iter_child_nodes(node))
    for child in children:
        yield from _import_time_nodes(child)


def binds_at_import(source: str) -> bool:
    """Whether a module with this source reads another module's ``DB_PATH``
    when it is imported."""
    for node in _import_time_nodes(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            ours = node.level > 0 or (node.module or "").split(".")[0] == "openexecutive"
            if ours and any(alias.name == "DB_PATH" for alias in node.names):
                return True
        elif isinstance(node, ast.Attribute) and node.attr == "DB_PATH" and isinstance(node.ctx, ast.Load):
            return True
    return False


def binder_modules() -> list[str]:
    """Every ``openexecutive`` module that binds another module's ``DB_PATH``
    at import, by dotted name."""
    found: list[str] = []
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        if binds_at_import(path.read_text(encoding="utf-8")):
            parts = path.relative_to(PACKAGE_ROOT.parent).with_suffix("").parts
            found.append(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
    return found


def import_binders() -> list[str]:
    """Import every binder module now; returns their names."""
    names = binder_modules()
    for name in names:
        importlib.import_module(name)
    return names
