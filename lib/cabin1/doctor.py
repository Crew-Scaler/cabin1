"""``cabin1 doctor`` (unit C5): checks, changes no settings."""

# pylint: disable=unused-argument  # stub until unit C5
from __future__ import annotations

from cabin1 import contract


def findings(ctx: contract.Context) -> list[contract.Finding]:
    """Run every check. ``ok`` is false only for blocked ones."""
    raise contract.NotBuilt("C5")


COMMANDS = (
    contract.Command(
        name="doctor",
        handler=contract.Stub("C5"),
        lock=contract.Lock.NONE,
        steps=("check",),
        options=(),
        example=(),
    ),
)
