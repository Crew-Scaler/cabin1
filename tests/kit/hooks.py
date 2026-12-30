"""The test hooks inside a cabin1 process under test. Not part of the product.

State folder and clock are redirected, each step is written to the trace, and a
process kills itself with SIGKILL or waits at the step that the test names.
"""

from __future__ import annotations

import os
import signal
import subprocess  # nosec B404  # only wraps Popen
import sys
import time
from pathlib import Path
from typing import Any

from kit import guard
from kit.clock import OffsetClock

from cabin1 import contract, worker

# Stands in for caffeinate: it takes any arguments and ends at once, so that no
# test keeps the host awake or leaves a process behind.
_CAFFEINATE = "/usr/bin/true"


def _at_step(command: str, name: str) -> None:
    trace = os.environ["CABIN1_TEST_TRACE"]
    with open(trace, "a", encoding="utf-8") as handle:
        handle.write(f"{os.getpid()}\t{command}\t{name}\n")
    if os.environ.get("CABIN1_TEST_STOP") == name:
        Path(os.environ["CABIN1_TEST_KILLED"]).write_text(name, "utf-8")
        os.kill(os.getpid(), signal.SIGKILL)
    if os.environ.get("CABIN1_TEST_PAUSE") == name:
        folder = Path(os.environ["CABIN1_TEST_PAUSE_DIR"])
        (folder / "paused").touch()
        end = time.monotonic() + 120
        while not (folder / "release").exists() and time.monotonic() < end:
            time.sleep(0.02)


def _record(pid: int) -> None:
    with open(os.environ["CABIN1_TEST_PIDS"], "a", encoding="utf-8") as pids:
        pids.write(f"{pid}\n")


def _track_children() -> None:
    """Record Python children, a worker, as soon as they are started.

    A child would register itself too late if its parent ends at once.
    """
    started = subprocess.Popen.__init__

    def init(process: Any, args: Any, *rest: Any, **options: Any) -> None:
        started(process, args, *rest, **options)
        first = args if isinstance(args, (str, bytes, os.PathLike)) else args[0]
        if os.fsdecode(first) == sys.executable:
            _record(process.pid)

    setattr(subprocess.Popen, "__init__", init)


def install() -> None:
    """Apply the hooks that the environment asks for."""
    state = Path(os.environ["CABIN1_TEST_STATE"])
    if os.environ.get("CABIN1_TEST_LIVE"):
        guard.allow_live_sbx()
    _record(os.getpid())
    _track_children()
    contract.state_root = lambda: state
    contract.CLOCK = OffsetClock(Path(os.environ["CABIN1_TEST_CLOCK"]))
    worker.CAFFEINATE = _CAFFEINATE
    declared = contract.Context.step

    def step(ctx: contract.Context, name: str) -> None:
        declared(ctx, name)  # refuses a step that is not declared
        _at_step(ctx.command.name, name)

    setattr(contract.Context, "step", step)
