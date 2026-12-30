"""Backups of a project's files (unit D3, design sections 10 and 11).

The interfaces that other units call. Unit D3 builds them, adds the commands and
takes this file over.

The caller holds the project exclusively (``operations.using`` with an exclusive
lock, which has stopped the sandbox). The project folder in a sandbox is the
working directory of ``sbx exec``, as for ``cp``.

A backup whose ID an unfinished operation record notes
(``operation.note(backup=ID)``) is never removed.
"""

from __future__ import annotations

from cabin1 import contract


def create(ctx: contract.Context, project: str, origin: str) -> contract.BackupRecord:
    """Make a complete backup, or raise; a partial one is never returned.

    ``origin`` is agent, automatic, seed or published. A blocked sandbox is not
    started for it.
    """
    raise contract.NotBuilt("D3")


def latest(project: str, warnings: list[str]) -> contract.BackupRecord | None:
    """Return the newest backup that has a record and a file; checks no sum."""
    raise contract.NotBuilt("D3")


def check(project: str, record: contract.BackupRecord) -> None:
    """Raise if the file fails its checksum, naming the previous good backup."""
    raise contract.NotBuilt("D3")


def unchanged(
    ctx: contract.Context, project: str, record: contract.BackupRecord
) -> bool:
    """Tell whether the project's files equal the backup, writing nothing."""
    raise contract.NotBuilt("D3")


def restore_files(
    ctx: contract.Context, project: str, record: contract.BackupRecord
) -> None:
    """Put the files of a backup into the project's empty sandbox.

    They appear in one step, and the backup's seed manifest is saved on the
    host again.
    """
    raise contract.NotBuilt("D3")


def recovery_point(ctx: contract.Context, project: str) -> None:
    """Back up after a command or job ended, if design 10 asks for it (D-15).

    It never fails the command and is skipped if the project is busy.
    """
    raise contract.NotBuilt("D3")
