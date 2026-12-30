"""Path and link checks for copies, exports and candidates (unit C7)."""

# pylint: disable=unused-argument  # stub until unit C7
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from cabin1 import contract


@dataclass(frozen=True)
class Entry:
    """One entry of a tree or archive."""

    path: str
    kind: str  # file, dir, symlink, hardlink or other
    target: str = ""  # of a link


@dataclass(frozen=True)
class Problem:
    """Why an entry is refused."""

    path: str
    reason: str


def safe_relative(text: str) -> PurePosixPath:
    """Return a relative path without ``..``, or raise exit code 2."""
    raise contract.NotBuilt("C7")


def problems(entries: Iterable[Entry]) -> list[Problem]:
    """Check ``.git`` paths, case collisions, ``..`` and links (design 12)."""
    raise contract.NotBuilt("C7")


def check_local(path: Path, root: Path | None = None) -> Path:
    """Check a host path, below ``root`` if given; refuse unsafe links."""
    raise contract.NotBuilt("C7")
