"""Worker processes, deadlines, exposure checks, keeping the host awake (C4).

The worker is started with ``subprocess.Popen`` and ``sys.executable``, in its
own process session, with no pipe to the caller and the environment of its
parent; its ``sbx`` calls go through ``sbx.Sbx``. It holds the lock of its work,
calls ``ctx.step`` for the steps of its command, and runs ``run`` jobs itself and
other kinds through ``TASKS``.
"""

# pylint: disable=unused-argument  # stub until unit C4
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from cabin1 import contract


# pylint: disable-next=too-many-arguments  # the fields of a job record
def start(
    ctx: contract.Context,
    project: str,
    kind: contract.JobKind,
    *,
    timeout_s: int,
    argv: Sequence[str] = (),
    task: str | None = None,
    data: Mapping[str, Any] | None = None,
) -> contract.JobRecord:
    """Start a worker and return once the job is recorded as running."""
    raise contract.NotBuilt("C4")


def job(project: str, job_id: str, warnings: list[str]) -> contract.JobRecord | None:
    """Return a job; one whose worker is gone without a result is ``lost``."""
    raise contract.NotBuilt("C4")


def jobs(project: str, warnings: list[str]) -> list[contract.JobRecord]:
    """Return all jobs of a project, oldest first."""
    raise contract.NotBuilt("C4")


def wait(project: str, job_id: str, wait_s: float) -> contract.JobRecord:
    """Wait until the job ends or ``wait_s`` seconds pass."""
    raise contract.NotBuilt("C4")


def output(project: str, job_id: str, limit: int) -> tuple[str, str, bool]:
    """Return stdout, stderr and whether something was cut."""
    raise contract.NotBuilt("C4")


def cancel(project: str) -> list[str]:
    """End the running work of a project for ``stop``; return the job IDs."""
    raise contract.NotBuilt("C4")


def main(argv: Sequence[str]) -> int:
    """Run as the worker process."""
    raise contract.NotBuilt("C4")
