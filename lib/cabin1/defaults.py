"""Checks of the hardened defaults (unit C3, design section 6).

Other modules add checks by declaring ``CHECKS``. A check blocks unless it is
listed as repaired or warning.
"""

# pylint: disable=unused-argument  # stub until unit C3
from __future__ import annotations

from cabin1 import contract


def global_findings(ctx: contract.Context) -> list[contract.Finding]:
    """Check global policy, settings, secrets and MCP servers. Changes nothing."""
    raise contract.NotBuilt("C3")


def sandbox_findings(
    ctx: contract.Context, name: str, *, install: bool = False
) -> list[contract.Finding]:
    """Check one sandbox: rules, mounts, ports, MCP, resources, image."""
    raise contract.NotBuilt("C3")


def exposed(
    ctx: contract.Context, name: str, *, install: bool = False
) -> list[contract.Finding]:
    """Return why running work in the sandbox has to stop at once."""
    raise contract.NotBuilt("C3")


def require_ready(ctx: contract.Context, project: str | None) -> None:
    """Raise exit code 8 if a blocked check fails for this use."""
    raise contract.NotBuilt("C3")
