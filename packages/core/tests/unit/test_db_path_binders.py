"""Modules that bind a store's DB_PATH at import hold the suite's relative
default, not a file some test patched in first (tests/db_path_binders.py)."""

from __future__ import annotations

import importlib
import inspect
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

from tests.db_path_binders import binder_modules, binds_at_import

DEFAULT = Path("./episodic_memory.db")


def _bound_paths(module: ModuleType) -> Iterator[Path]:
    """The paths a module holds as ``*DB_PATH`` names or as ``*db_path``
    defaults of its own functions and methods."""
    own = [v for v in vars(module).values() if getattr(v, "__module__", None) == module.__name__]
    methods = [m for c in own if inspect.isclass(c) for m in vars(c).values()]
    for key, value in vars(module).items():
        if key.endswith("DB_PATH") and isinstance(value, Path):
            yield value
    for func in filter(inspect.isfunction, [*own, *methods]):
        for name, param in inspect.signature(func).parameters.items():
            if name.endswith("db_path") and isinstance(param.default, Path):
                yield param.default


def test_the_scan_finds_the_known_binders() -> None:
    names = binder_modules()
    for known in (
        "openexecutive.agents.overrides",
        "openexecutive.evals.persistence",
        "openexecutive.memory.session_store",
        "openexecutive.alerts.dispatcher",
    ):
        assert known in names


@pytest.mark.parametrize(
    "source",
    [
        "from openexecutive.memory.episodic import DB_PATH",
        "from openexecutive.memory.episodic import DB_PATH as _DB",
        "from .episodic import DB_PATH",
        "from . import DB_PATH",
        "if True:\n    from openexecutive.memory.episodic import DB_PATH",
        "try:\n    from .episodic import DB_PATH\nexcept ImportError:\n    pass",
        "_PATH = episodic.DB_PATH",
        "def f(db_path=episodic.DB_PATH): ...",
        "async def f(*, db_path=episodic.DB_PATH): ...",
        "class S:\n    def __init__(self, db_path=episodic.DB_PATH): ...",
        "f = lambda p=episodic.DB_PATH: p",
    ],
)
def test_the_scan_sees_every_form_that_binds_at_import(source: str) -> None:
    assert binds_at_import(source)


@pytest.mark.parametrize(
    "source",
    [
        "def f():\n    from openexecutive.memory.episodic import DB_PATH\n    return DB_PATH",
        "def f():\n    return episodic.DB_PATH",
        "class S:\n    def f(self):\n        return episodic.DB_PATH",
        "f = lambda: episodic.DB_PATH",
        "def f(path=lambda: episodic.DB_PATH): ...",
        "DB_PATH = Path('./episodic_memory.db')",
        "from elsewhere import DB_PATH",
    ],
)
def test_the_scan_leaves_out_what_reads_it_when_called(source: str) -> None:
    assert not binds_at_import(source)


def test_every_binder_holds_the_relative_default() -> None:
    for name in binder_modules():
        bound = list(_bound_paths(importlib.import_module(name)))
        assert bound, f"{name} binds no DB_PATH"
        assert all(value == DEFAULT for value in bound), f"{name} binds {bound}, not {DEFAULT}"
