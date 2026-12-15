"""Modules that bind a store's DB_PATH at import hold the suite's relative
default, not a file some test patched in first (tests/db_path_binders.py)."""

from __future__ import annotations

import importlib
from pathlib import Path

from tests.db_path_binders import binder_modules

DEFAULT = Path("./episodic_memory.db")


def test_the_scan_finds_the_known_binders() -> None:
    names = binder_modules()
    for known in (
        "openexecutive.agents.overrides",
        "openexecutive.evals.persistence",
        "openexecutive.memory.session_store",
        "openexecutive.alerts.dispatcher",
    ):
        assert known in names


def test_every_binder_holds_the_relative_default() -> None:
    for name in binder_modules():
        module = importlib.import_module(name)
        bound = [value for key, value in vars(module).items() if key.endswith("DB_PATH") and isinstance(value, Path)]
        assert bound, f"{name} binds no DB_PATH"
        assert all(value == DEFAULT for value in bound), f"{name} binds {bound}, not {DEFAULT}"
