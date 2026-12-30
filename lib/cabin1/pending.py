"""Pending stops and the markers that show one (unit C7, design section 11).

A stop that cannot be done now is a record, or the marker that a killed ``exec``
or ``cp`` left behind. ``recovery`` carries them out as well as ``execute``, so
they are below both.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

from cabin1 import contract, locks, operations, state


def _show(warnings: Sequence[str]) -> None:
    """Print warnings of a function that has no result to put them in."""
    sys.stderr.write("".join(f"{contract.clean_text(text)}\n" for text in warnings))


def _stop_record(project: str, reason: str) -> contract.PendingStop:
    warnings: list[str] = []
    try:
        record = state.load_project(project, warnings)
    except contract.CabinError as error:
        # The stop matters more than the ID; the damage stays reported.
        warnings.append(error.message)
        record = None
    _show(warnings)
    return contract.PendingStop(
        format=contract.FORMAT,
        project=project,
        sandbox_id=record["sandbox_id"] if record else None,
        reason=reason,
        created_at=contract.timestamp(),
    )


def _left_markers(project: str) -> list[Path]:
    """Return the markers whose ``exec`` or ``cp`` is gone."""
    folder = contract.paths().project(project) / "markers"
    try:
        items = list(folder.iterdir())
    except FileNotFoundError:
        return []
    # A marker is removed before its lock is released: one that is unlocked and
    # still there was left behind.
    return [
        item
        for item in items
        if contract.valid_id(item.name) and not locks.is_locked(item) and item.exists()
    ]


def record_pending_stop(project: str, reason: str) -> None:
    """Record that the sandbox has to be stopped."""
    path = contract.paths().pending_stop(project)
    state.write_record(path, _stop_record(project, reason))


def pending_stop(project: str) -> contract.PendingStop | None:
    """Return the pending stop, also one that a left-over marker shows."""
    warnings: list[str] = []
    try:
        record = state.read_record(contract.paths().pending_stop(project), warnings)
    except state.Damaged as error:
        warnings.append(error.message)
        return _stop_record(project, "The record of a pending stop is damaged.")
    finally:
        _show(warnings)
    if record is not None:
        return cast(contract.PendingStop, record)
    if _left_markers(project):
        return _stop_record(project, "An exec or cp ended without cleaning up.")
    return None


def clear_pending_stops(project: str) -> None:
    """Clear pending stops and markers after the sandbox has been stopped."""
    for marker in _left_markers(project):
        marker.unlink(missing_ok=True)
    state.delete_record(contract.paths().pending_stop(project))


def settle_pending_stop(ctx: contract.Context, project: str, wait_s: float) -> bool:
    """Carry out a pending stop once nothing else runs. True if it stopped.

    Call it without holding the project. It never waits for a job, because the
    stop must not end one; it returns False instead. Other work is waited for,
    then this raises exit code 5. A sandbox that does not stop raises 8.
    """
    job = contract.paths().job_lock(project)
    if pending_stop(project) is None or locks.is_locked(job):
        return False
    holder: contract.Active = {
        "id": contract.new_id(),
        "command": ctx.command.label,
        "deadline": None,
    }
    with locks.project_lock(project, contract.Lock.EXCLUSIVE, wait_s, holder):
        if pending_stop(project) is None:  # another process was faster
            return False
        name = contract.sandbox_name(project)
        ctx.changing()
        if not operations.stop_sandbox(ctx, name):
            raise contract.stuck(name)
        ctx.did_change()
        clear_pending_stops(project)
    return True
