"""Choosing versions and comparing lockfiles (unit D6, design section 8, D-18).

The interfaces that ``install`` (unit D5) calls. Unit D6 builds them and takes
this file over. ``manager`` is uv, npm or pip.
"""

from __future__ import annotations

from cabin1 import contract


def resolve(
    ctx: contract.Context,
    sandbox: str,
    manager: str,
    *,
    upgrade: str | None,
    timeout_s: int,
) -> None:
    """Choose versions and write the lockfile in the install sandbox.

    The dependency files are already there, at their project paths below the
    working directory. The release-age cooldown applies (D-4), and uv's date is
    removed again. ``upgrade`` names one package to move to a newer version.
    """
    raise contract.NotBuilt("D6")


def changes(manager: str, old: bytes | None, new: bytes) -> dict[str, list[str]]:
    """Return the versions under ``added``, ``changed`` and ``removed``."""
    raise contract.NotBuilt("D6")
