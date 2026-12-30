"""Project locks and places for running sandboxes (unit C2).

Locks use ``flock``, so they cannot go stale. A lock descriptor is never passed
on to a child process. No command turns a shared lock into an exclusive one.
"""

# pylint: disable=unused-argument  # stub until unit C2
# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from contextlib import AbstractContextManager
from pathlib import Path

from cabin1 import contract


def project_lock(
    project: str, mode: contract.Lock, wait_s: float, holder: contract.Active
) -> AbstractContextManager[None]:
    """Hold the project lock, shared, as the one job, or alone.

    ``holder`` is what others see as ``active``. After ``wait_s`` seconds raises
    ``CabinError`` with exit code 5 and ``active``.
    """
    raise contract.NotBuilt("C2")


def holders(project: str) -> list[contract.Active]:
    """Return what is using the project now. Never waits."""
    raise contract.NotBuilt("C2")


def file_lock(path: Path, wait_s: float = 0.0) -> AbstractContextManager[bool]:
    """Lock a file alone; the value is False if it stayed locked elsewhere.

    For operation records, markers and host-wide locks in ``paths().locks``.
    """
    raise contract.NotBuilt("C2")


def is_locked(path: Path) -> bool:
    """Tell whether another process holds the lock of an existing file."""
    raise contract.NotBuilt("C2")


def places(
    names: Sequence[str],
    limit: int,
    running: Callable[[], Collection[str]],
    wait_s: float,
) -> AbstractContextManager[None]:
    """Reserve a place for each of these sandboxes, all or none.

    ``running`` returns the names of running sandboxes, stuck ones included; a
    name that runs already needs no new place. Raises exit code 5 after
    ``wait_s`` seconds.
    """
    raise contract.NotBuilt("C2")
