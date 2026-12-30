"""``cabin1 cp`` and streaming files to and from a sandbox (unit C7).

Files travel as a tar stream through ``sbx exec -i``, belong to the sandbox
user, and get their final name only when complete.
"""

# pylint: disable=unused-argument  # stub until unit C7
from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from cabin1 import contract


def send_files(
    ctx: contract.Context,
    sandbox: str,
    root: Path,
    names: Sequence[str],
    destination: PurePosixPath,
) -> None:
    """Copy the named files below ``root`` into a folder of the sandbox."""
    raise contract.NotBuilt("C7")


def receive_files(
    ctx: contract.Context, sandbox: str, source: PurePosixPath, destination: Path
) -> list[str]:
    """Copy out with the path and link checks; return the file names."""
    raise contract.NotBuilt("C7")


def _one_direction(args: Mapping[str, Any]) -> str | None:
    if (args["in"] is None) == (args["out"] is None):
        return "Give either --in or --out."
    return None


COMMANDS = (
    contract.Command(
        name="cp",
        handler=contract.Stub("C7"),
        lock=contract.Lock.SHARED,
        steps=("marker", "copy", "rename"),
        options=(
            contract.Option("--project", contract.Kind.PROJECT, required=True),
            contract.Option("--in"),
            contract.Option("--out"),
            contract.Option("--to", required=True),
        ),
        example=("--project", "t-1", "--in", "{tmp}/in.txt", "--to", "in.txt"),
        needs_project=True,
        uses_sandbox=True,
        check=_one_direction,
    ),
)
