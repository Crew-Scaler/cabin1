"""``cabin1 status``, a read-only view (unit C10, design section 14).

The result has ``live`` (``ok`` or ``unknown``) and ``projects``. Other modules
add to a project's report by declaring ``REPORTS``.
"""

# pylint: disable=unused-argument  # stub until unit C10
from __future__ import annotations

from typing import Any

from cabin1 import contract


def project_report(ctx: contract.Context, project: str) -> dict[str, Any]:
    """Return what is known about one project without changing anything."""
    raise contract.NotBuilt("C10")


COMMANDS = (
    contract.Command(
        name="status",
        handler=contract.Stub("C10"),
        lock=contract.Lock.NONE,
        steps=("read",),
        options=(contract.Option("--project", contract.Kind.PROJECT),),
        example=("--project", "t-1"),
        needs_sbx=False,
        needs_project=True,
    ),
)
