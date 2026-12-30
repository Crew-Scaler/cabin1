"""Replacing packages as one set, and the offline build (unit D6, design 8, 11).

The interfaces that ``install`` (unit D5) calls. Unit D6 builds them and takes
this file over. Paths are relative to the project folder, which is the working
directory of ``sbx exec``. The caller holds the project exclusively.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from cabin1 import contract, operations


# pylint: disable-next=too-many-arguments,too-many-positional-arguments  # one set
def replace(
    ctx: contract.Context,
    operation: operations.Operation,
    project: str,
    stage: str,
    folders: Sequence[str],
    files: Sequence[str],
) -> None:
    """Put the staged packages in place as one set.

    ``stage`` is a folder in the project sandbox, outside the project folder and
    on the same file system (``../.cabin1-install-ID``). It holds the new
    ``folders`` (``.venv`` and each ``node_modules``) and ``files`` (a changed
    lockfile) at the paths they are to have. Old package folders that have no
    successor are removed too. ``operation`` is the record of the caller.
    """
    raise contract.NotBuilt("D6")


def recover(ctx: contract.Context, record: contract.OperationRecord) -> list[str]:
    """Settle an interrupted ``replace`` and delete its stage.

    A set recorded as final is kept; otherwise the old one comes back, lockfile
    included. Returns what was done. The caller's ``recover`` calls this.
    """
    raise contract.NotBuilt("D6")


def build_local(ctx: contract.Context, project: str, manager: str) -> dict[str, Any]:
    """Build and install the project's own packages offline.

    A failure is reported in the result and in a warning, not raised.
    """
    raise contract.NotBuilt("D6")
