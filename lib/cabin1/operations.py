"""Operation records and interrupted work (unit C2, design section 11).

A command registers its own recovery by giving ``recover`` in its ``Command``;
``settle`` looks it up by the command name in the record.
"""

# pylint: disable=unused-argument  # stub until unit C2
# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Any, Protocol

from cabin1 import contract


class Operation(Protocol):
    """A live operation record, locked while the work goes on."""

    id: str

    def step(self, name: str) -> None:
        """Record the step on disk, then call ``ctx.step``."""

    def note(self, **data: Any) -> None:
        """Add to ``data`` of the record, before the noted thing is created."""


def operation(
    ctx: contract.Context, project: str, sandbox: str, sandbox_id: str | None
) -> AbstractContextManager[Operation]:
    """Write and lock a record for the command of ``ctx``.

    The record is deleted when the block ends normally. It stays, as
    interrupted work, if the block raises or the process dies.
    """
    raise contract.NotBuilt("C2")


def unfinished(
    project: str | None, warnings: list[str]
) -> list[contract.OperationRecord]:
    """Return all unfinished records, live or interrupted. Changes nothing."""
    raise contract.NotBuilt("C2")


def is_live(record: contract.OperationRecord) -> bool:
    """Tell whether a process still holds the lock of the record."""
    raise contract.NotBuilt("C2")


def using(
    ctx: contract.Context, project: str, mode: contract.Lock, wait_s: float
) -> AbstractContextManager[None]:
    """Use a project: settle interrupted work, lock, and look again.

    The entry point for every command that uses the sandbox (steps 1 to 4 of
    "Interrupted operations").
    """
    raise contract.NotBuilt("C2")


def settle(ctx: contract.Context, project: str, wait_s: float) -> list[str]:
    """Recover the interrupted work of a project and say what was done."""
    raise contract.NotBuilt("C2")
