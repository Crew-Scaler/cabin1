"""``cabin1 setup``, sbx download, release install, image pins (unit C5)."""

# pylint: disable=unused-argument  # stub until unit C5
from __future__ import annotations

from typing import Any

from cabin1 import contract


def install_record(warnings: list[str]) -> dict[str, Any] | None:
    """Return the record of the installed sbx and cabin1 release."""
    raise contract.NotBuilt("C5")


COMMANDS = (
    contract.Command(
        name="setup",
        handler=contract.Stub("C5"),
        lock=contract.Lock.NONE,
        steps=("sbx", "defaults", "image", "release"),
        options=(),
        example=(),
        needs_sbx=False,  # it installs a missing sbx
    ),
)
