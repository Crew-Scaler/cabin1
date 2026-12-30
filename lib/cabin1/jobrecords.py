"""Job records and cancelling (unit C4).

Beside a job record ``ID.json``, ``ID.lock`` is locked while its worker lives,
so a ``running`` record without that lock is ``lost``, ``ID.cancel`` asks the
worker to end the job, ``ID.lost`` tells it that the sandbox does not answer and
is about to be stopped, and ``ID.cut`` says that output passed its limit
(``joboutput``). ``recovery`` looks at jobs and cancels them, and the worker
calls ``recovery``, so this is below both.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import cast

from cabin1 import contract, locks, state

POLL_S = 0.2
# Added to the time limit of a stop when waiting for a cancelled job.
_CANCEL_SPARE_S = 10


def side_file(path: Path, suffix: str) -> Path:
    """Return the lock or cancel file beside a job record."""
    return path.with_suffix(suffix)


def job(project: str, job_id: str, warnings: list[str]) -> contract.JobRecord | None:
    """Return a job; one whose worker is gone without a result is ``lost``."""
    path = contract.paths().job(project, job_id)
    record = state.read_record(path, warnings)
    if record is None or record["state"] != contract.JobState.RUNNING.value:
        return cast("contract.JobRecord | None", record)
    lock = side_file(path, ".lock")
    if lock.exists() and locks.is_locked(lock):
        return cast(contract.JobRecord, record)
    # The worker may have written its result just before it let go of the lock.
    record = state.read_record(path, warnings)
    if record is not None and record["state"] == contract.JobState.RUNNING.value:
        record = {
            **record,
            "state": contract.JobState.LOST.value,
            "message": "The worker ended without recording a result.",
            "truncated": record["truncated"] or side_file(path, ".cut").exists(),
        }
    return cast("contract.JobRecord | None", record)


def jobs(project: str, warnings: list[str]) -> list[contract.JobRecord]:
    """Return all jobs of a project, oldest first."""
    folder = contract.paths().project(project) / "jobs"
    found = [
        job(project, path.stem, warnings)
        for path in folder.glob("*.json")
        if contract.valid_id(path.stem)
    ]
    return sorted(
        (record for record in found if record is not None),
        key=lambda record: (record["created_at"], record["id"]),
    )


def cancel(project: str, warnings: list[str] | None = None) -> list[str]:
    """End the running work of a project for ``stop``; return the job IDs."""
    return _end(project, warnings, ".cancel")


def give_up(project: str, warnings: list[str] | None = None) -> list[str]:
    """End as ``lost`` what runs in a sandbox that does not answer."""
    return _end(project, warnings, ".lost")


def _end(project: str, warnings: list[str] | None, mark: str) -> list[str]:
    """Tell the workers with a side file and wait for them; return the job IDs."""
    notes: list[str] = [] if warnings is None else warnings
    limits = state.load_limits()
    running = contract.JobState.RUNNING.value
    asked = [r["id"] for r in jobs(project, notes) if r["state"] == running]
    files = {
        item: side_file(contract.paths().job(project, item), mark) for item in asked
    }
    for path in files.values():
        path.touch(mode=0o600)
    end = contract.Deadline.after(
        limits.stop_timeout_s + limits.sbx_kill_after_s + _CANCEL_SPARE_S
    )
    left = set(asked)
    while left and not end.expired():
        for item in sorted(left):
            record = job(project, item, notes)
            if record is None or record["state"] != running:
                files[item].unlink(missing_ok=True)
                left.remove(item)
        if left:
            contract.clock().sleep(POLL_S)
    if warnings is None:
        sys.stderr.write("".join(f"{note}\n" for note in notes))
    return asked
