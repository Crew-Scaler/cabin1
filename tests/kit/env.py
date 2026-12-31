"""One isolated host for a test: state folder, replaced sbx, clock.

cabin1 runs as a real process with a small environment. Its state folder is
below ``.cabin1-local/test-state/``; ``kit/hook/sitecustomize.py`` redirects it
and marks the steps, so the product has no test switches.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess  # nosec B404  # runs cabin1 under test
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kit import REPO, processes
from kit.clock import FakeClock
from kit.fakesbx import FakeSbx

from cabin1 import contract


def capture(*argv: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run a program that is under test and capture its output."""
    return subprocess.run(  # nosec B603  # arguments come from the tests
        argv,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


BIN = REPO / "bin" / "cabin1"
TEST_STATE = REPO / ".cabin1-local" / "test-state"
HOOK = Path(__file__).resolve().parent / "hook"
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
# Values that differ between two equal runs.
_VOLATILE_KEYS = {
    "id",
    "sandbox_id",
    "created_at",
    "started_at",
    "started_awake",
    "ended_at",
    "deadline_at",
    "worker_pid",
    "ts",
    "last_install",
    "last_submit",
    "stuck",
}
_VOLATILE = (
    (re.compile(r"\d{14}-[0-9a-f]{8}"), "<id>"),
    (re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"), "<uuid>"),
    (re.compile(r"\d{4}-\d\d-\d\dT[\d:.]+Z"), "<time>"),
    (re.compile(r"\.(install|test)-[a-z0-9]{1,16}"), r".\1-<random>"),
)


def _steady(text: str) -> str:
    for pattern, replacement in _VOLATILE:
        text = pattern.sub(replacement, text)
    return text


def _without_volatile(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: _without_volatile(v) for k, v in value.items() if k not in _VOLATILE_KEYS
        }
    if isinstance(value, list):
        return [_without_volatile(v) for v in value]
    return value


def _lost_job_files(state: Path) -> set[Path]:
    """Return the files of the jobs whose state is ``lost``.

    A ``run`` that was killed leaves its job beside the one of the repeat.
    """
    found: set[Path] = set()
    for record in state.glob("projects/*/jobs/*.json"):
        if json.loads(record.read_text("utf-8")).get("state") == "lost":
            found.update(record.parent.glob(f"{record.stem}.*"))
    return found


def _without_started(path: Path, text: str) -> str:
    """Remove the line that sbx writes into a job's stderr when it starts.

    Whether it has to start the sandbox depends on what ran before.
    """
    if path.suffix != ".stderr" or path.parent.name != "jobs":
        return text
    sandbox = re.escape(contract.sandbox_name(path.parent.parent.name))
    return re.sub(rf"\A  \u2713 sandbox {sandbox} \u2014 started\n", "", text)


@dataclass
class Result:
    """The end of one cabin1 process."""

    code: int
    stdout: str
    stderr: str

    @property
    def data(self) -> dict[str, Any]:
        """The JSON object."""
        found: dict[str, Any] = json.loads(self.stdout)
        return found


# pylint: disable-next=too-many-instance-attributes  # the parts of one host
class Env:
    """An isolated state folder, replaced sbx and clock.

    ``close`` fails if a forbidden sbx call was made or a state file descriptor
    reached sbx, unless ``expect_violations`` is set. With ``live`` the real sbx
    is used; only live tests do that.
    """

    def __init__(
        self,
        program: Path = BIN,
        registry: contract.Registry | None = None,
        expect_violations: bool = False,
        live: bool = False,
    ) -> None:
        self.program = program
        self.registry = registry
        self.expect_violations = expect_violations
        self.live = live
        TEST_STATE.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(dir=TEST_STATE))
        self.state = self.root / "state"
        self.home = self.root / "home"
        self.tmp = self.root / "tmp"
        for folder in (self.state, self.home, self.tmp):
            folder.mkdir()
        self.fake = FakeSbx(self.root / "sbx-data", self.root / "bin")
        self.clock = FakeClock(self.root / "clock.json")
        self.trace = self.root / "trace"
        self.killed = self.root / "killed"
        self.pids = self.root / "pids"
        self.processes: list[processes.Running] = []
        # Lets the presence check pass in cabin1 processes (not in live tests).
        self.owner_present = False
        self._pauses = 0

    def environ(
        self,
        stop_at: str = "",
        pause_at: str = "",
        pause_dir: str = "",
        no_sbx: bool = False,
        path: str = "",
    ) -> dict[str, str]:
        """Return the environment of a cabin1 process."""
        first = path or ("" if no_sbx else str(self.fake.program.parent))
        found = f"{first}:{SYSTEM_PATH}" if first else SYSTEM_PATH
        if self.live:
            found = f"{Path.home() / '.local' / 'bin'}:{SYSTEM_PATH}"
        return {
            "PATH": found,
            "HOME": str(Path.home() if self.live else self.home),
            "TMPDIR": str(self.tmp),
            "LANG": "en_US.UTF-8",
            "PYTHONPATH": str(HOOK),
            "PYTHONDONTWRITEBYTECODE": "1",
            "CABIN1_TEST_STATE": str(self.state),
            "CABIN1_TEST_CLOCK": str(self.clock.path),
            "CABIN1_TEST_TRACE": str(self.trace),
            "CABIN1_TEST_KILLED": str(self.killed),
            "CABIN1_TEST_PIDS": str(self.pids),
            "CABIN1_TEST_STOP": stop_at,
            "CABIN1_TEST_PAUSE": pause_at,
            "CABIN1_TEST_PAUSE_DIR": pause_dir,
            "CABIN1_TEST_LIVE": "1" if self.live else "",
            "CABIN1_TEST_OWNER": "present" if self.owner_present else "",
        }

    def command_line(self, argv: tuple[str, ...]) -> list[str]:
        """Return the process arguments for a cabin1 command."""
        return [sys.executable, str(self.program), *argv]

    def run(
        self,
        *argv: str,
        stop_at: str = "",
        no_sbx: bool = False,
        path: str = "",
        timeout: float = 60.0,
    ) -> Result:
        """Run one command to its end."""
        done = subprocess.run(  # nosec B603  # cabin1 under test
            self.command_line(argv),
            env=self.environ(stop_at=stop_at, no_sbx=no_sbx, path=path),
            cwd=self.root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return Result(done.returncode, done.stdout, done.stderr)

    def start(self, *argv: str, pause_at: str = "") -> processes.Running:
        """Start a command; with ``pause_at`` it waits at that step."""
        self._pauses += 1
        folder = self.root / f"pause-{self._pauses}"
        folder.mkdir()
        running = processes.Running(
            self.command_line(argv),
            self.environ(pause_at=pause_at, pause_dir=str(folder)),
            self.root,
            folder,
        )
        self.processes.append(running)
        return running

    def _running(self) -> list[int]:
        """Return the cabin1 processes of this environment that still run."""
        if not self.pids.exists():
            return []
        found = []
        for line in self.pids.read_text("utf-8").split():
            try:
                os.kill(int(line), 0)
            except ProcessLookupError:
                continue
            found.append(int(line))
        return found

    def settle(self, timeout: float = 60.0) -> None:
        """Wait until processes that a command left behind, a worker, ended."""
        end = time.monotonic() + timeout
        while self._running():
            if time.monotonic() > end:
                raise AssertionError("a process of cabin1 is still running")
            time.sleep(0.02)

    def steps_reached(self) -> list[str]:
        """Return the steps that the processes reached, in order."""
        if not self.trace.exists():
            return []
        lines = self.trace.read_text("utf-8").splitlines()
        return [line.split("\t")[2] for line in lines]

    def clear_trace(self) -> None:
        """Forget the steps and kills so far."""
        self.trace.unlink(missing_ok=True)
        self.killed.unlink(missing_ok=True)

    def fingerprint(self) -> dict[str, Any]:
        """Describe state folder, sandboxes and rules without IDs and times."""
        files: dict[str, str] = {}
        lost = _lost_job_files(self.state)
        for path in sorted(self.state.rglob("*")):
            name = path.relative_to(self.state).as_posix()
            if path.name in ("lock", "job.lock", "audit.jsonl") or path.name.endswith(
                (".prev", ".lock")
            ):
                continue
            if path.is_dir() or path in lost:
                continue
            text = path.read_bytes().decode("utf-8", "replace")
            text = _without_started(path, text)
            # A candidate names the mirror by its whole path.
            text = text.replace(str(self.root), "<root>")
            if path.suffix == ".json":
                value = _without_volatile(json.loads(text))
                text = json.dumps(value, sort_keys=True)
            key = _steady(name)
            while key in files:
                key += "+"
            files[key] = hashlib.sha256(_steady(text).encode()).hexdigest()
        return {
            "files": files,
            "sandboxes": sorted(
                (_steady(name), box["status"])
                for name, box in self.fake.sandboxes().items()
            ),
            "rules": sorted(
                (
                    _steady(rule["scope"]),
                    rule["decision"],
                    rule["resource_type"],
                    " ".join(rule["resources"]),
                )
                for rule in self.fake.rules()
            ),
        }

    def close(self) -> None:
        """End what is still running, check the sbx calls, remove everything."""
        for running in self.processes:
            running.kill()
        for left in self._running():
            # Started by this test: a worker that did not end.
            with contextlib.suppress(ProcessLookupError):
                os.kill(left, signal.SIGKILL)
        try:
            if not self.expect_violations:
                self.fake.assert_clean()
                self.fake.assert_no_inherited(self.state)
        finally:
            shutil.rmtree(self.root, ignore_errors=True)
