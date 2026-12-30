"""``cabin1 stop`` and ``repair``, idle stop, damaged records (unit C9).

Other modules add repairs by declaring ``REPAIRS``.
"""

# pylint: disable=unused-argument  # stub until unit C9
from __future__ import annotations

from cabin1 import contract


def prepare(ctx: contract.Context, project: str, wait_s: float) -> list[str]:
    """Fix the "Repaired" problems of section 6 and due stops of a project.

    Commands that use the sandbox call this first; it reports what it did.
    """
    raise contract.NotBuilt("C9")


def stop_sandbox(ctx: contract.Context, name: str) -> bool:
    """Stop a sandbox and record a stuck one. False if it is stuck."""
    raise contract.NotBuilt("C9")


def rebuild_project(
    ctx: contract.Context, project: str
) -> contract.ProjectRecord | None:
    """Rebuild a damaged record from host records; None if nothing proves it."""
    raise contract.NotBuilt("C9")


COMMANDS = (
    contract.Command(
        name="stop",
        handler=contract.Stub("C9"),
        lock=contract.Lock.NONE,
        steps=("cancel", "stop", "clear"),
        options=(contract.Option("--project", contract.Kind.PROJECT, required=True),),
        example=("--project", "t-1"),
        needs_project=True,
    ),
    contract.Command(
        name="repair",
        handler=contract.Stub("C9"),
        lock=contract.Lock.AS_NEEDED,
        steps=("settle", "repair"),
        options=(contract.Option("--project", contract.Kind.PROJECT),),
        example=("--project", "t-1"),
        needs_project=True,
    ),
)
