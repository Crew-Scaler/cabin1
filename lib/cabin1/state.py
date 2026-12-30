"""State files, previous copies, format versions, audit log, limits (unit C1).

Every state file is JSON with "format". Write a temporary file in the same
folder, flush it, rename it over the old one, and keep one previous copy.
"""

# pylint: disable=unused-argument  # stub until unit C1
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from cabin1 import contract


def read_record(path: Path, warnings: list[str]) -> dict[str, Any] | None:
    """Return a state file, or None if it never existed.

    A damaged file is renamed and reported in ``warnings``, and the previous
    copy is returned. Raises ``CabinError`` if no copy is readable, and for a
    file of a newer format (exit code 3), which is left unchanged.
    """
    raise contract.NotBuilt("C1")


def write_record(path: Path, record: Mapping[str, Any]) -> None:
    """Replace a state file safely. Creates folders for the owner only."""
    raise contract.NotBuilt("C1")


def delete_record(path: Path) -> None:
    """Remove a state file and its previous copy. A missing file is fine."""
    raise contract.NotBuilt("C1")


def load_limits() -> contract.Limits:
    """Return the shipped limits, tightened by the owner configuration."""
    raise contract.NotBuilt("C1")


def load_project(project: str, warnings: list[str]) -> contract.ProjectRecord | None:
    """Return the record of a project, or None for an unknown project."""
    raise contract.NotBuilt("C1")


def save_project(record: contract.ProjectRecord) -> None:
    """Write the record of a project."""
    raise contract.NotBuilt("C1")


def delete_project(project: str) -> None:
    """Forget a project that was removed."""
    raise contract.NotBuilt("C1")


def list_projects() -> list[str]:
    """Return the names of the recorded projects, sorted."""
    raise contract.NotBuilt("C1")


def audit(
    command: str,
    project: str | None,
    exit_code: int,
    changed: contract.Changed,
    detail: Mapping[str, Any] | None = None,
) -> None:
    """Append one line. Each command that changes something calls this."""
    raise contract.NotBuilt("C1")


def read_audit(project: str | None, warnings: list[str]) -> list[contract.AuditEntry]:
    """Return the entries, oldest first. A cut-off last line is reported."""
    raise contract.NotBuilt("C1")
