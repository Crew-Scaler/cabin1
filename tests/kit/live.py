"""Marks a test as live: it runs only if the runner was asked for its ID.

    @kit.live.live("T-13", "L")
    def test_files_survive_a_stop(self):
        with kit.live.Lab(self, "t-13") as lab:
            lab.create("t-13")

Kinds: L live in cabin1 test sandboxes, O action of the owner, H affects the
whole host (test plan).

``Lab`` is one live test: cabin1 runs with its state, data and release folders
below ``.cabin1-local/test-state/`` and with the real sbx. ``Host`` is how the
test itself uses sbx. It refuses every call that would change anything but a
sandbox of this test, or, in an owner-present session, the few host settings of
``workflow/gates.md``. Its cleanup does not need cabin1.
"""

from __future__ import annotations

import contextlib
import functools
import json
import shutil
import signal
import subprocess  # nosec B404  # the real sbx, in live tests only
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Iterator
from pathlib import Path
from types import FrameType, TracebackType
from typing import Any, NoReturn

from kit import REPO
from kit.env import SYSTEM_PATH, Env, Result

from cabin1 import contract

SELECTED: set[str] = set()

# The only sandboxes that a live test creates, changes or removes.
PREFIX = "cabin1-t-"
# How long a command waits for the project or for a free place: other lanes may
# use all places for a while.
WAIT_S = 180
FORWARDING = "ssh.agentForwardingEnabled"
# The one global allow rule of an owner-present session (workflow/gates.md).
GLOBAL_RULE = "example.com:443"
# Prints the command line of every process in a sandbox.
_PROCESSES = (
    'for f in /proc/[0-9]*/cmdline; do tr "\\0" " " < "$f" 2>/dev/null; echo; done'
)
_READS = (
    ("ls",),
    ("inspect",),
    ("version",),
    ("policy", "ls"),
    ("policy", "log"),
    ("settings", "get"),
    ("mcp", "ls"),
    ("secret", "ls"),
    ("daemon", "status"),
)
_HOST_CHANGES = (
    ("settings", "set", FORWARDING, "true"),
    ("settings", "set", FORWARDING, "false"),
    ("daemon", "restart"),
    ("daemon", "stop"),
    ("policy", "allow", "network", GLOBAL_RULE),
    ("policy", "rm", "network", "--resource", GLOBAL_RULE, "--force"),
)


def live(
    test_id: str, kind: str = "L"
) -> Callable[[Callable[[Any], None]], Callable[[Any], None]]:
    """Run this test method only with ``tests/run.py --live test_id``."""
    if kind not in ("L", "O", "H"):
        raise ValueError(f"unknown kind {kind}")

    def wrap(test: Callable[[Any], None]) -> Callable[[Any], None]:
        @functools.wraps(test)
        def run(case: unittest.TestCase) -> None:
            if test_id not in SELECTED:
                case.skipTest(f"live test {test_id}: run with --live {test_id}")
            test(case)

        setattr(run, "cabin1_live", (test_id, kind))
        return run

    return wrap


def say(text: str) -> None:
    """Tell the person at the terminal."""
    sys.stderr.write(f"\n{text}\n")
    sys.stderr.flush()


def global_allows(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the network allow rules that belong to no sandbox."""
    return [
        rule
        for rule in rules
        if rule["decision"] == "allow"
        and not str(rule["resource_type"]).startswith("filesystem:")
        and not rule.get("sandbox_id")
        and not str(rule.get("scope")).startswith("sandbox:")
    ]


class TimeLimit(AssertionError):
    """A live test took longer than its limit."""


def _out_of_time(_number: int, _frame: FrameType | None) -> NoReturn:
    raise TimeLimit("the test reached its time limit")


def _ended(number: int, _frame: FrameType | None) -> NoReturn:
    """End the test as Ctrl-C does, so that its cleanup still runs."""
    raise KeyboardInterrupt(f"signal {number}")


class LiveEnv(Env):
    """A cabin1 with its folders in the test state and the real sbx."""

    def __init__(self) -> None:
        super().__init__(live=True)
        self.extra: dict[str, str] = {}

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def environ(
        self,
        stop_at: str = "",
        pause_at: str = "",
        pause_dir: str = "",
        no_sbx: bool = False,
        path: str = "",
    ) -> dict[str, str]:
        """Return the environment of a cabin1 process.

        A daemon that such a process starts keeps ``TMPDIR``, so it must not be
        a folder that the test removes.
        """
        found = super().environ(stop_at, pause_at, pause_dir, no_sbx, path)
        return {**found, **self.extra, "TMPDIR": tempfile.gettempdir()}


class Host:
    """The real sbx, as a live test itself may use it."""

    def __init__(self) -> None:
        folders = f"{Path.home() / '.local' / 'bin'}:{SYSTEM_PATH}"
        found = shutil.which("sbx", path=folders)
        if found is None:
            raise AssertionError("sbx is not installed; a live test needs it")
        self.program = found
        self.owned: set[str] = set()
        self.owner_present = False
        self.held: list[subprocess.Popen[bytes]] = []

    def _permitted(self, argv: tuple[str, ...]) -> bool:
        if {"--all", "--all-sandboxes", "--cloud"} & set(argv):
            return False
        if any(argv[: len(read)] == read for read in _READS):
            return True
        if argv in _HOST_CHANGES:
            return self.owner_present
        # Everything else has to name a sandbox of this test.
        target = None
        if argv[0] in ("exec", "stop", "rm", "ports", "port"):
            target = argv[1]
        elif argv[0] == "create" and "--name" in argv:
            target = argv[argv.index("--name") + 1]
        elif argv[:4] == ("policy", "rm", "network", "--sandbox"):
            target = argv[4]
        return target in self.owned

    def _line(self, argv: tuple[str, ...]) -> list[str]:
        if not self._permitted(argv):
            raise AssertionError(f"a live test must not run sbx {' '.join(argv)}")
        if argv[0] == "exec":
            return [self.program, "exec", "--no-input", *argv[1:]]
        if argv[0] == "daemon":
            return [self.program, *argv]
        return [self.program, *argv, "--no-input"]

    def sbx(
        self, *argv: str, timeout: float = 120, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        """Run sbx. Output goes to files: a daemon may keep pipes open."""
        line = self._line(argv)
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            try:
                code = subprocess.run(  # nosec B603  # sbx, checked arguments
                    line,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=err,
                    timeout=timeout,
                    check=False,
                ).returncode
            except subprocess.TimeoutExpired:
                code = 124
            out.seek(0)
            err.seek(0)
            done = subprocess.CompletedProcess(
                line,
                code,
                out.read().decode("utf-8", "replace"),
                err.read().decode("utf-8", "replace"),
            )
        if check and code:
            raise AssertionError(
                f"sbx {' '.join(argv)} ended with {code}: {done.stderr[-2000:]}"
            )
        return done

    # --- What only reads ------------------------------------------------------

    def sandboxes(self) -> dict[str, dict[str, Any]]:
        """Return the sandboxes by name."""
        entries = json.loads(self.sbx("ls", "--json").stdout) or []
        return {entry["name"]: entry for entry in entries}

    def status(self, name: str) -> str:
        """Return the status of a sandbox, or ``missing``."""
        entry = self.sandboxes().get(name)
        return str(entry["status"]) if entry else "missing"

    def inspect(self, name: str) -> dict[str, Any]:
        """Return ``sbx inspect --json``."""
        found: dict[str, Any] = json.loads(self.sbx("inspect", name, "--json").stdout)
        return found

    def rules(self, name: str | None = None) -> list[dict[str, Any]]:
        """Return the policy rules, of all or of one sandbox."""
        argv = ("policy", "ls") if name is None else ("policy", "ls", name)
        found = json.loads(self.sbx(*argv, "--json").stdout)["rules"]
        return list(found or [])

    def own_rules(self, name: str) -> list[tuple[str, str, str]]:
        """Return the rules that belong to one sandbox, without their IDs."""
        return sorted(
            (rule["decision"], rule["resource_type"], " ".join(rule["resources"]))
            for rule in self.rules(name)
            if rule.get("sandbox_id") == name or rule.get("scope") == f"sandbox:{name}"
        )

    def policy_log(self, name: str) -> dict[str, list[dict[str, Any]]]:
        """Return the allowed and blocked requests of a sandbox."""
        found = json.loads(self.sbx("policy", "log", name, "--json").stdout)
        return {kind: found.get(kind) or [] for kind in ("allowed", "blocked")}

    def forwarding(self) -> str:
        """Return the SSH agent forwarding setting."""
        return self.sbx("settings", "get", FORWARDING).stdout.strip()

    # --- The sandboxes of the test --------------------------------------------

    def claim(self, project: str) -> str:
        """Note a sandbox of this test, which must not exist yet."""
        name = contract.sandbox_name(project)
        if not name.startswith(PREFIX):
            raise AssertionError(f"{name} is not a sandbox name of a test")
        if name in self.sandboxes():
            raise AssertionError(
                f"{name} exists already and this test did not create it; remove it "
                f"by hand: sbx rm {name} --force"
            )
        self.owned.add(name)
        return name

    def create(self, name: str) -> None:
        """Create a hardened sandbox without cabin1."""
        self.sbx(
            *("create", "shell", "--name", name, "-t", contract.image_pin().ref),
            *("--pull", "missing", "--deny-network", "**"),
            *("--cpus", "2", "--memory", "4g"),
            *("--skills", "off", "--static-mcp", "none"),
            timeout=600,
        )

    def hold(self, name: str, seconds: int) -> subprocess.Popen[bytes]:
        """Keep a session of a sandbox open, so that it stays running."""
        line = self._line(("exec", name, "sleep", str(seconds)))
        # pylint: disable-next=consider-using-with  # ended by release
        session = subprocess.Popen(  # nosec B603  # sbx, checked arguments
            line,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.held.append(session)
        end = time.monotonic() + 120
        while self.status(name) != "running":
            if session.poll() is not None or time.monotonic() > end:
                raise AssertionError(f"no session could be held in {name}")
            time.sleep(1)
        return session

    def release(self) -> None:
        """End the held sessions."""
        for session in self.held:
            if session.poll() is None:
                session.kill()
                session.wait(timeout=30)
        self.held.clear()

    def remove_owned(self) -> None:
        """Remove the sandboxes of this test and their helper sandboxes."""
        if not self.owned:
            return
        left: list[str] = []
        for _ in range(3):
            there = self.sandboxes()
            for name in there:
                if name.startswith(tuple(f"{own}." for own in self.owned)):
                    self.owned.add(name)
            left = sorted(self.owned & set(there))
            if not left:
                return
            for name in left:
                self.sbx("rm", name, "--force", timeout=200, check=False)
        left = sorted(self.owned & set(self.sandboxes()))
        if left:
            raise AssertionError(
                f"not removed: {', '.join(left)}; a stuck sandbox needs the owner "
                "(sbx daemon restart)"
            )

    # --- Owner-present sessions -----------------------------------------------

    def foreign_running(self) -> list[str]:
        """Return the running sandboxes that are not test sandboxes."""
        return sorted(
            name
            for name, entry in self.sandboxes().items()
            if not name.startswith(PREFIX) and entry["status"] != "stopped"
        )

    def set_forwarding(self, value: str) -> None:
        """Change SSH agent forwarding; only in an owner-present session."""
        self.sbx("settings", "set", FORWARDING, value)
        if self.forwarding() != value:
            raise AssertionError(f"{FORWARDING} is not {value}")

    def restart_daemon(self) -> None:
        """Restart the daemon; never while a sandbox of the owner runs."""
        running = self.foreign_running()
        if running:
            raise AssertionError(
                f"the daemon was not restarted, because {', '.join(running)} runs; "
                "restart it yourself when nothing runs: sbx daemon restart"
            )
        self.sbx("daemon", "restart", timeout=180)
        self.ensure_daemon()

    def ensure_daemon(self) -> None:
        """Wait until sbx answers again."""
        end = time.monotonic() + 120
        while self.sbx("ls", "--json", check=False).returncode:
            if time.monotonic() > end:
                raise AssertionError("sbx does not answer; run: sbx daemon restart")
            time.sleep(2)


# pylint: disable-next=too-many-public-methods  # what a live test does
class Lab:
    """One live test: a cabin1 of its own, its sandboxes, and its time limit."""

    def __init__(
        self, case: unittest.TestCase, *projects: str, minutes: float = 7.5
    ) -> None:
        self.case = case
        self.projects = projects
        self.seconds = int(minutes * 60)
        self.host = Host()
        self.envs: list[LiveEnv] = []
        self._handlers: dict[int, Any] = {}

    def __enter__(self) -> Lab:
        handlers = (
            (signal.SIGALRM, _out_of_time),
            (signal.SIGTERM, _ended),
            (signal.SIGHUP, _ended),
        )
        for number, handler in handlers:
            self._handlers[number] = signal.signal(number, handler)
        self.restart_clock()
        try:
            self.new_env()
            for project in self.projects:
                self.host.claim(project)
        except BaseException:
            self._end()
            raise
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self._end()

    def _end(self) -> None:
        signal.alarm(0)
        try:
            # First cabin1 and its workers, so that nothing starts a sandbox again.
            for env in self.envs:
                env.close()
        finally:
            try:
                self.host.release()
                self.host.remove_owned()
            finally:
                for number, handler in self._handlers.items():
                    signal.signal(number, handler)

    def restart_clock(self) -> None:
        """Give the test its whole time limit again."""
        signal.alarm(self.seconds)

    def new_env(self) -> LiveEnv:
        """Return a cabin1 with an empty state folder; it becomes ``env``."""
        self.envs.append(LiveEnv())
        return self.envs[-1]

    @property
    def env(self) -> LiveEnv:
        """The cabin1 that commands are run with."""
        return self.envs[-1]

    @property
    def paths(self) -> contract.StatePaths:
        """The layout of its state folder."""
        return contract.StatePaths(self.env.state)

    # --- cabin1 ---------------------------------------------------------------

    def check(self, result: Result, expect: int | None) -> Result:
        """Require one JSON object and, if given, the exit code."""
        said = f"stdout: {result.stdout[:3000]}\nstderr: {result.stderr[-3000:]}"
        lines = result.stdout.splitlines()
        self.case.assertEqual(len(lines), 1, f"not one JSON object\n{said}")
        self.case.assertIsInstance(json.loads(lines[0]), dict, said)
        if expect is not None:
            self.case.assertEqual(result.code, expect, said)
        return result

    def cabin(self, *argv: str, expect: int | None = 0, timeout: float = 600) -> Result:
        """Run one cabin1 command to its end."""
        return self.check(self.env.run(*argv, timeout=timeout), expect)

    def create(self, project: str, expect: int = 0) -> dict[str, Any]:
        """Run ``create``."""
        argv = ("create", "--project", project, "--wait", str(WAIT_S), "--json")
        return self.cabin(*argv, expect=expect, timeout=900).data

    def kill_at(self, step: str, *argv: str) -> None:
        """Run cabin1 and end it with ``kill -9`` at a step."""
        self.env.clear_trace()
        result = self.env.run(*argv, stop_at=step, timeout=900)
        killed = self.env.killed
        reached = killed.read_text("utf-8") if killed.exists() else ""
        self.case.assertEqual(
            reached, step, f"the step was not reached: {result.code} {result.stdout}"
        )

    def execute(
        self,
        project: str,
        *command: str,
        expect: int | None = 0,
        limit: int | None = None,
    ) -> Result:
        """Run ``exec``."""
        options = [] if limit is None else ["--timeout", str(limit)]
        argv = ["exec", "--project", project, "--wait", str(WAIT_S), *options]
        return self.cabin(*argv, "--", *command, expect=expect)

    def shell(self, project: str, script: str) -> str:
        """Run a shell script with ``exec``; return what it wrote to stdout."""
        return str(self.execute(project, "sh", "-c", script).data["stdout"])

    def processes(self, project: str) -> list[str]:
        """Return the command lines of the processes in the sandbox."""
        return [line.strip() for line in self.shell(project, _PROCESSES).splitlines()]

    def start_job(self, project: str, script: str, timeout_s: int = 600) -> str:
        """Start a shell script with ``run``; return the job ID."""
        argv = ("run", "--project", project, "--wait", str(WAIT_S))
        options = ("--timeout", str(timeout_s), "--", "sh", "-c", script)
        return str(self.cabin(*argv, *options).data["job"]["id"])

    def job(self, project: str, job_id: str) -> dict[str, Any]:
        """Return what ``cabin1 job`` says about a job."""
        argv = ("job", "--project", project, "--id", job_id, "--json")
        found: dict[str, Any] = self.cabin(*argv).data["job"]
        return found

    # --- Host records, read without running a command --------------------------

    def record(self, project: str, job_id: str) -> dict[str, Any]:
        """Return the job record."""
        text = self.paths.job(project, job_id).read_text("utf-8")
        found: dict[str, Any] = json.loads(text)
        return found

    def job_output(self, project: str, job_id: str) -> str:
        """Return what the job has written to stdout so far."""
        path = self.paths.job_output(project, job_id, "stdout")
        return path.read_text("utf-8", "replace") if path.exists() else ""

    def ended(self, project: str, job_id: str, seconds: float) -> dict[str, Any]:
        """Wait until the record of a job says that it ended."""
        self.until(
            lambda: self.record(project, job_id)["state"] != "running",
            seconds,
            "the job ends",
        )
        return self.record(project, job_id)

    def until(
        self, done: Callable[[], object], seconds: float, what: str, every: float = 1.0
    ) -> None:
        """Wait for something; fail after ``seconds``."""
        end = time.monotonic() + seconds
        while not done():
            if time.monotonic() > end:
                self.case.fail(f"not within {seconds:.0f} seconds: {what}")
            time.sleep(every)

    def stopped(self, project: str, seconds: float) -> None:
        """Wait until sbx lists the sandbox as stopped."""
        name = contract.sandbox_name(project)
        self.until(
            lambda: self.host.status(name) == "stopped",
            seconds,
            f"{name} is stopped",
            2,
        )

    # --- Checks of the host ----------------------------------------------------

    def python(self, code: str) -> str:
        """Run Python as cabin1 runs, with the same redirected folders."""
        lib = str(REPO / "lib")
        done = subprocess.run(  # nosec B603  # code written by the tests
            [sys.executable, "-c", f"import sys\nsys.path.insert(0, {lib!r})\n{code}"],
            env=self.env.environ(),
            cwd=self.env.root,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.case.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def require_setup_safe(self) -> None:
        """Fail unless ``setup`` can change no setting of the host.

        The global policy must be deny-all without allow rules, SSH agent
        forwarding off, sbx on the PATH of cabin1, and every folder that
        ``setup`` writes below the test state.
        """
        rules = self.host.rules()
        self.case.assertTrue(
            any(
                rule.get("scope") == "global"
                and rule["decision"] == "deny"
                and "default-deny-all"
                in (rule.get("id"), rule.get("name"), rule.get("policy_name"))
                for rule in rules
            ),
            "the global policy is not deny-all; setup was not run",
        )
        self.case.assertEqual(global_allows(rules), [], "global allow rules exist")
        self.case.assertEqual(
            self.host.forwarding(),
            "false",
            "SSH agent forwarding is not off; setup was not run",
        )
        self.case.assertIsNotNone(
            shutil.which("sbx", path=self.env.environ()["PATH"]),
            "cabin1 would not find sbx and would download it",
        )
        found = json.loads(
            self.python(
                "import json\n"
                "from cabin1 import contract, setup\n"
                "print(json.dumps([str(p) for p in (contract.state_root(),"
                " setup.user_folder(), setup.data_dir(), setup.bin_dir())]))"
            )
        )
        for folder in found:
            self.case.assertTrue(
                Path(folder).resolve().is_relative_to(self.env.root.resolve()),
                f"setup would write outside the test state: {folder}",
            )

    # --- Owner-present sessions ------------------------------------------------

    def owner_session(self, changes: str, undo: str) -> None:
        """Start a test that affects the whole host, if the owner agrees."""
        running = self.host.foreign_running()
        self.case.assertEqual(
            running, [], "sandboxes of the owner are running; the test did not start"
        )
        self.case.assertEqual(self.host.forwarding(), "false")
        self.case.assertEqual(global_allows(self.host.rules()), [])
        signal.alarm(0)
        say(f"This test changes the host: {changes}\nIt is undone by: {undo}")
        sys.stderr.write("Type yes to go on: ")
        sys.stderr.flush()
        if input().strip() != "yes":
            self.case.skipTest("the owner did not agree")
        self.host.owner_present = True
        self.restart_clock()

    @contextlib.contextmanager
    def forwarding_on(self, restart: bool) -> Iterator[None]:
        """Turn SSH agent forwarding on, and off again however the block ends."""
        try:
            self.host.set_forwarding("true")
            if restart:
                self.host.restart_daemon()
            yield
        finally:
            signal.alarm(0)
            self.host.release()
            self.host.set_forwarding("false")
            if restart:
                self.host.restart_daemon()
            say("SSH agent forwarding is off again.")
            self.restart_clock()

    @contextlib.contextmanager
    def global_allow(self) -> Iterator[None]:
        """Add the global allow rule, and remove it however the block ends."""
        before = sorted(
            rule["id"] for rule in self.host.rules() if rule.get("scope") == "global"
        )
        try:
            self.host.sbx("policy", "allow", "network", GLOBAL_RULE)
            yield
        finally:
            signal.alarm(0)
            self.host.sbx(
                "policy",
                "rm",
                "network",
                "--resource",
                GLOBAL_RULE,
                "--force",
                check=False,
            )
            after = sorted(
                rule["id"]
                for rule in self.host.rules()
                if rule.get("scope") == "global"
            )
            if after != before:
                raise AssertionError(
                    "the global rules are not as before; check `sbx policy ls` and "
                    f"remove the allow rule for {GLOBAL_RULE}"
                )
            say(f"The global allow rule for {GLOBAL_RULE} is removed.")
            self.restart_clock()
