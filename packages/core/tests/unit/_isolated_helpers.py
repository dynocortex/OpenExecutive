"""Functions for test_isolated.py to run in the child process.

Standard library only: the child imports this module by name, and tests run
from ``packages/core``, so ``tests.unit._isolated_helpers`` resolves there.
"""
from __future__ import annotations

import os
import sys


def flood_stderr_and_die(megabytes: int) -> None:
    """Write ``megabytes`` MB to stderr, then exit without answering."""
    block = "x" * (1024 * 1024)
    for _ in range(megabytes):
        sys.stderr.write(block)
    sys.stderr.flush()
    os._exit(5)


def echo(value: str) -> str:
    return value


def allocate(megabytes: int) -> int:
    """Hold ``megabytes`` MB at once; its size if that was allowed."""
    held = bytearray(megabytes * 1024 * 1024)
    return len(held)


def spin(seconds: float) -> float:
    """Burn CPU for ``seconds`` of wall time."""
    import time

    end = time.monotonic() + seconds
    n = 0.0
    while time.monotonic() < end:
        n += 1.0
    return n


def core_limit() -> list[int]:
    """The child's core-file limit, (soft, hard)."""
    import resource

    return list(resource.getrlimit(resource.RLIMIT_CORE))
