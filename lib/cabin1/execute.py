"""``cabin1 exec``, markers and pending stops (unit C7)."""

# pylint: disable=unused-argument  # stub until unit C7
# Declarations of different units look alike on purpose.
# pylint: disable=duplicate-code
from __future__ import annotations

from collections.abc import Sequence
from typing import BinaryIO

from cabin1 import contract, sbx


def run_command(
    ctx: contract.Context,
    project: str,
    argv: Sequence[str],
    timeout_s: int,
    stdin: BinaryIO | None = None,
) -> sbx.Completed:
    """Run a command under ``timeout`` with a marker; a timeout leads to a stop.

    The caller holds the project.
    """
    raise contract.NotBuilt("C7")


def record_pending_stop(project: str, reason: str) -> None:
    """Record that the sandbox has to be stopped."""
    raise contract.NotBuilt("C7")


def pending_stop(project: str) -> contract.PendingStop | None:
    """Return the pending stop, also one that a left-over marker shows."""
    raise contract.NotBuilt("C7")


def clear_pending_stops(project: str) -> None:
    """Clear pending stops and markers after the sandbox has been stopped."""
    raise contract.NotBuilt("C7")


def settle_pending_stop(ctx: contract.Context, project: str, wait_s: float) -> bool:
    """Carry out a pending stop once nothing else runs. True if it stopped."""
    raise contract.NotBuilt("C7")


COMMANDS = (
    contract.Command(
        name="exec",
        handler=contract.Stub("C7"),
        lock=contract.Lock.SHARED,
        steps=("marker", "exec"),
        options=(
            contract.Option("--project", contract.Kind.PROJECT, required=True),
            contract.Option("--timeout", contract.Kind.INT, minimum=1),
        ),
        example=("--project", "t-1", "--", "true"),
        argv=True,
        needs_project=True,
        uses_sandbox=True,
    ),
)
